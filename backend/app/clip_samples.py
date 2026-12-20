"""Reuse exactly matched, full-range 384px video samples for local highlight previews."""
from bisect import bisect_left
from fractions import Fraction
from math import ceil, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
import shutil
import subprocess
import zlib

import numpy as np

from .highlight_media import decode_options, run_media, sampling_info, write_media
from .processing_control import checkpoint

_LIMIT = 96 * 1024**2
_RESERVE = 128 * 1024**2
_FRAME_HEADER = b"FRAME\n"
_MAX_PIXELS_BYTES = 384 * 384 * 3 // 2


def _sample_index(pts, tb, index):
    # The 3 Hz fps filter takes the last picture strictly before the bin centre.
    return max(0, bisect_left(pts, Fraction(2 * index + 1, 6) / tb) - 1)


def _candidate_ticks(index, event, first_second=0, stop_second=None):
    """Source pictures that could supply this local 3 Hz clip's poster and tiles."""
    try:
        ts = float(event.get("timestamp_seconds", 0))
        duration = float(event.get("duration_seconds", 12))
        if not (isfinite(ts) and ts >= 0 and 10 <= duration <= 25 and duration.is_integer()):
            return ()
        encounter = event.get("type") in {"pvp_kill", "death", "revive", "close_call", "combat"}
    except (AttributeError, TypeError, ValueError, OverflowError):
        return ()
    start = max(0.0, ts if encounter else ts - 3)
    tb = index.time_base
    if not start.is_integer() or start > index.pts[-1] * tb:
        return ()
    first = max(first_second, int(start))
    end = int(start + duration)
    if stop_second is not None:
        end = min(end, stop_second)
    if first >= end:
        return ()
    ticks = {index.pts[_sample_index(index.pts, tb, i)] for i in range(3 * first, 3 * end)}
    poster_second = int(start) + 4
    if first <= poster_second < end:
        at = bisect_left(index.pts, Fraction(poster_second) / tb)
        if at < len(index.pts):
            ticks.add(index.pts[at])
    return ticks


def _selection(ticks):
    # Balanced decisions keep the filter shallow on a minute with hundreds of samples.
    if len(ticks) == 1:
        return f"eq(pts,{ticks[0]})"
    mid = len(ticks) // 2
    return f"if(lt(pts,{ticks[mid]}),{_selection(ticks[:mid])},{_selection(ticks[mid:])})"


def compact_review_graph(window, mandatory, start, stop, first_tile, end_tile, rate, ticks):
    """Keep a single small preview scaler and avoid full-size HUD buffering on unique bins."""
    tb = window.time_base
    pts = window.pts
    chosen = [pts[max(0, bisect_left(pts, Fraction(2*i+1, 2) / tb)-1)] for i in range(start, stop)]
    retained = sorted(set(mandatory.selected_pts).union(ticks))
    if not retained or retained[-1] > 2**53 - 1:
        return None  # FFmpeg's select expression represents PTS as doubles.
    # Every GPU surface is downloaded before selection. Early release of a
    # decoder surface can change the pixels on some integrated video drivers.
    graph = "[0:v:0]hwdownload,format=nv12,split[h][p];"
    clock = f"settb={tb.numerator}/{tb.denominator}"
    output_clock = []
    if len(set(chosen)) == len(chosen) and set(chosen).issubset(mandatory.selected_pts):
        graph += f"[h]{clock},select='{_selection(chosen)}',settb=1,setpts=N,format=yuv420p[hud];"
        output_clock = ["-r", "1", "-fps_mode", "cfr"]
    else:
        # Gaps in VFR media can repeat the same picture across multiple seconds.
        graph += f"[h]fps=1,trim=start_pts={start}:end_pts={stop},setpts=PTS-STARTPTS,format=yuv420p[hud];"
    # Scale directly from the decoded NV12. One set of reduced pictures feeds
    # the original grid clock and any clip samples selected on this pass.
    graph += f"[p]{clock},select='{_selection(retained)}',scale=384:-1:out_range=full,format=yuv420p"
    if ticks:
        graph += f",split[g][c];[c]select='{_selection(ticks)}'[cliptiles];[g]"
    else:
        graph += ","
    graph += f"fps={rate},trim=start_pts={first_tile}:end_pts={end_tile},setpts=PTS-STARTPTS[tiles]"
    return graph, output_clock


def _same_video_packets(source, clip, original_offsets, clip_offsets, sizes):
    # Interleaved audio separates some video packets. Compare only the video
    # bytes, but read contiguous blocks so a hard drive can read ahead.
    with source.open("rb") as original, open(clip, "rb") as cut:
        i = 0
        while i < len(sizes):
            checkpoint()
            j = i
            while j < len(sizes):
                size = sizes[j]
                if (not 0 < size <= 8 * 1024**2 or original_offsets[j] < 0 or clip_offsets[j] < 0
                        or (j and (original_offsets[j] < original_offsets[j-1] + sizes[j-1]
                                   or clip_offsets[j] < clip_offsets[j-1] + sizes[j-1]))):
                    return False
                original_end = original_offsets[j] + size
                clip_end = clip_offsets[j] + size
                if j > i and (original_end - original_offsets[i] > 1024**2 or clip_end - clip_offsets[i] > 1024**2):
                    break
                j += 1
            last = j - 1
            original.seek(original_offsets[i])
            cut.seek(clip_offsets[i])
            a = original.read(original_offsets[last] + sizes[last] - original_offsets[i])
            b = cut.read(clip_offsets[last] + sizes[last] - clip_offsets[i])
            for n in range(i, j):
                x, y = original_offsets[n] - original_offsets[i], clip_offsets[n] - clip_offsets[i]
                if (x < 0 or y < 0 or x + sizes[n] > len(a) or y + sizes[n] > len(b)
                        or a[x:x+sizes[n]] != b[y:y+sizes[n]]):
                    return False
            i = j
    return True


def _clip_packets(path, expected_stream=None):
    result = run_media(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#2304",
                        "-show_data_hash", "sha256", "-show_entries",
                        "packet=pts,dts,pos,size,duration,flags:packet_side_data=side_data_type:"
                        "stream=codec_name,codec_tag_string,extradata_hash,width,height,sample_aspect_ratio,pix_fmt,"
                        "field_order,color_range,color_transfer,color_primaries,color_space,has_b_frames,time_base,"
                        "start_pts,duration_ts,nb_frames:stream_side_data=side_data_type:format=start_time",
                        "-of", "compact=p=1", str(path)], timeout=10, text=True)
    result.check_returncode()
    times, positions, sizes = [], [], []
    first_visible = None
    stream = {}
    origin = None
    last_duration = 0
    for row in result.stdout.splitlines():
        kind, _, fields = row.partition("|")
        data = dict(item.split("=", 1) for item in fields.split("|"))
        if kind == "stream":
            stream = data
        elif kind == "format":
            origin = Fraction(data["start_time"])
        elif kind == "packet":
            timestamp, flags = int(data["pts"]), data["flags"].replace("_", "")
            if (timestamp != int(data["dts"]) or (times and timestamp <= times[-1])
                    or flags not in ("", "D", "KD", "K") or (not times and "K" not in flags)):
                return None
            if "D" in flags:
                if first_visible is not None:
                    return None
            elif first_visible is None:
                first_visible = len(times)
            times.append(timestamp)
            pos, size = int(data["pos"]), int(data["size"])
            if pos < 0 or not 0 < size <= 8 * 1024**2 or (positions and pos < positions[-1] + sizes[-1]):
                return None
            positions.append(pos)
            sizes.append(size)
            last_duration = int(data["duration"])
        else:
            return None
    if (origin != 0 or first_visible is None or times[first_visible] != 0 or stream.get("has_b_frames") != "0"
            or int(stream["start_pts"]) or stream["codec_tag_string"] not in ("hvc1", "avc1")
            or last_duration <= 0 or len(times) != int(stream["nb_frames"]) or len(times) >= 2304):
        return None
    if expected_stream is not None:
        def value(info, name):
            v = info.get(name)
            return None if v in (None, "unknown", "N/A") else str(v)
        guarded = ("extradata_hash", "codec_name", "codec_tag_string", "width", "height", "sample_aspect_ratio",
                   "pix_fmt", "field_order", "color_range", "color_space", "color_transfer", "color_primaries")
        if not stream.get("extradata_hash") or any(value(stream, k) != value(expected_stream, k) for k in guarded):
            return None
    tb = Fraction(stream["time_base"])
    duration = int(stream["duration_ts"])
    # MP4 edit-list end rounding can differ from the last displayed packet.
    # Use this cache only if both clocks emit the same number of scrub tiles.
    if int(duration * tb * 3 + Fraction(1, 2)) != int((times[-1] + last_duration) * tb * 3 + Fraction(1, 2)):
        return None
    return times, positions, sizes, first_visible, tb, duration


class ClipSamples:
    """A bounded, job-owned disk cache. The actual detector alone decides which clips exist."""

    def __init__(self):
        self.file = None
        self.header = None
        self.frame_bytes = 0
        self.offsets = {}
        self.windows = []
        self.active_periods = set()
        self.source_key = None
        self.track_index = None

    def close(self):
        if self.file is not None:
            self.file.close()
        self.file = None
        self.offsets.clear()
        self.windows.clear()
        self.active_periods.clear()
        self.header = None
        self.frame_bytes = 0
        self.source_key = None
        self.track_index = None

    def observe(self, timestamp, state):
        if self.file is not None and state in {"pvp_kill", "pve_kill", "death", "extraction", "close_call", "revive", "combat"}:
            self.active_periods.add(int(timestamp) // 15)

    def targets(self, window, source_key, start, stop):
        # Warm the first minute. Spend additional decode work only after the HUD
        # actually observed activity in at least two quarters of the preceding minute.
        active = start == 0 or sum(q in self.active_periods for q in range(start // 15 - 4, start // 15)) >= 2
        if not active or window is None:
            return []
        pts, tb = window.pts, window.time_base
        ticks = {pts[_sample_index(pts, tb, i)] for i in range(3*start, 3*stop)}
        for second in range(start, stop):
            i = bisect_left(pts, Fraction(second) / tb)
            if i < len(pts):
                ticks.add(pts[i])
        required = len(ticks) * (self.frame_bytes or (384*384*3//2 + 6))
        written = self.file.tell() if self.file is not None else 0
        if written + required > _LIMIT or shutil.disk_usage(source_key[0].parent).free < _RESERVE + 2 * required:
            return []
        if self.file is None:
            self.file = TemporaryFile(dir=source_key[0].parent, buffering=0)
            self.source_key = source_key
        return sorted(ticks)

    @staticmethod
    def graph(window, ticks):
        tb = window.time_base
        return (f"[c]settb={tb.numerator}/{tb.denominator},select='{_selection(ticks)}',"
                "format=yuv420p,scale=384:-1:out_range=full[cliptiles]")

    def append(self, part, geometry, window, ticks, *, keep=None):
        header, frame_bytes = geometry
        if self.header is None:
            self.header, self.frame_bytes = header, frame_bytes
        if self.header != header or self.frame_bytes != frame_bytes:
            return
        if self.track_index is None:
            self.windows.append(window)
        for tick in ticks:
            checkpoint()
            if keep is not None and tick not in keep:
                part.seek(frame_bytes, 1)
                continue
            self._store_frame(tick, part.read(frame_bytes))

    def _store_frame(self, tick, frame):
        if (not 0 < self.frame_bytes - len(_FRAME_HEADER) <= _MAX_PIXELS_BYTES
                or len(frame) != self.frame_bytes or not frame.startswith(_FRAME_HEADER)):
            raise ValueError("Invalid preview cache frame")
        if tick in self.offsets:
            return False
        # Independent byte differences compress the smooth luma and chroma
        # planes while allowing a clip to restore any one frame directly.
        pixels = memoryview(frame)[len(_FRAME_HEADER):]
        values = np.frombuffer(pixels, dtype=np.uint8)
        delta = values.copy()
        np.subtract(values[1:], values[:-1], out=delta[1:])
        codec = zlib.compressobj(1, strategy=zlib.Z_RLE)
        packed = codec.compress(delta) + codec.flush()
        payload = packed if len(packed) < len(pixels) else pixels
        offset = self.file.seek(0, 2)
        if offset + len(payload) > _LIMIT:
            return False
        if self.file.write(payload) != len(payload):
            self.file.truncate(offset)
            raise OSError("Short preview cache write")
        self.offsets[tick] = (offset, len(payload), zlib.adler32(pixels))
        return True

    def _read_frame(self, tick):
        offset, size, checksum = self.offsets[tick]
        expected = self.frame_bytes - len(_FRAME_HEADER)
        if not 0 < size <= expected <= _MAX_PIXELS_BYTES or offset < 0 or offset + size > _LIMIT:
            raise ValueError("Invalid cached clip frame size")
        self.file.seek(offset)
        pixels = self.file.read(size)
        if len(pixels) != size:
            raise ValueError("Incomplete cached clip frame")
        if size < expected:
            codec = zlib.decompressobj()
            try:
                delta = codec.decompress(pixels, expected + 1)
            except zlib.error as error:
                raise ValueError("Invalid compressed clip frame") from error
            if len(delta) != expected or not codec.eof or codec.unused_data or codec.unconsumed_tail:
                raise ValueError("Invalid compressed clip frame length")
            pixels = np.cumsum(np.frombuffer(delta, dtype=np.uint8), dtype=np.uint8).tobytes()
        if zlib.adler32(pixels) != checksum:
            raise ValueError("Cached clip frame checksum mismatch")
        return _FRAME_HEADER + pixels

    def needed_after_batch(self, predictions, start, stop):
        """Retain provisional clip pixels only until the final cut can verify them."""
        needed = set()
        for event in predictions:
            checkpoint()
            needed.update(_candidate_ticks(self.track_index, event, start, stop))
        return needed

    def prime(self, source, highlights, video_start_seconds=0.0):
        """Fill predicted holes for confirmed highlights in bounded, shared GPU decodes."""
        index = self.track_index
        if self.file is None or self.header is None or index is None or video_start_seconds:
            return 0
        source = Path(source).resolve()
        saved = 0
        try:
            stat = source.stat()
            if (source, stat.st_size, stat.st_mtime_ns) != self.source_key:
                return 0
            space = min(_LIMIT - self.file.seek(0, 2), (shutil.disk_usage(source.parent).free - _RESERVE) // 2)
            budget = max(0, space // self.frame_bytes)
            missing = set()
            for event in highlights:
                if len(missing) >= budget:
                    break
                checkpoint()
                # These predictions are only a cache hint. render() still checks
                # the actual cut's packet timeline, metadata and compressed bytes.
                ticks = _candidate_ticks(index, event)
                missing.update(t for t in ticks if t not in self.offsets)
            missing = sorted(missing)[:budget]
            if not missing:
                return 0
            mode = decode_options(source)
            if mode is None:
                return 0
            # At most 90 independent GOPs and ~19 MiB of temporary pixels per
            # command, even when many clips occur far apart in a long video.
            for i in range(0, len(missing), 90):
                checkpoint()
                chunk = missing[i:i+90]
                needed = self.frame_bytes * len(chunk)
                if (self.file.seek(0, 2) + needed > _LIMIT or
                        shutil.disk_usage(source.parent).free < _RESERVE + 2 * needed):
                    break
                plan = index.for_ticks(chunk)
                if plan is None:
                    continue
                with TemporaryDirectory(prefix=".runlog-clip-samples-", dir=source.parent) as folder, \
                        TemporaryFile(dir=source.parent, buffering=0) as part:
                    inputs = plan.input_args(source, folder)
                    tb = index.time_base
                    select = f"settb={tb.numerator}/{tb.denominator},select='{_selection(chunk)}'"
                    filters = mode.sample_filter(select) + ",scale=384:-1:out_range=full"
                    result = run_media(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                                        "-threads", "1", "-filter_threads", "1", *mode.input_args, *inputs,
                                        "-vf", filters, "-frames:v", str(len(chunk)), "-threads", "1",
                                        "-pix_fmt", "yuv420p", "-fps_mode", "passthrough",
                                        "-f", "yuv4mpegpipe", "pipe:1"], timeout=60, output_file=part)
                    result.check_returncode()
                    length = part.seek(0, 2)
                    part.seek(0)
                    header = part.readline(4096)
                    if (length != len(header) + needed or
                            [v for v in header.split() if not v.startswith(b"F")] !=
                            [v for v in self.header.split() if not v.startswith(b"F")]):
                        continue
                    for tick in chunk:
                        checkpoint()
                        frame = part.read(self.frame_bytes)
                        if not frame.startswith(b"FRAME\n") or len(frame) != self.frame_bytes:
                            break
                        if self._store_frame(tick, frame):
                            saved += 1
            return saved
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return saved  # Missing samples still use the verified per-clip path.

    def render(self, source, clip, start, duration, sprite, poster):
        if not self.offsets or self.file is None or not (10 <= duration <= 25 and float(duration).is_integer()):
            return False
        source = Path(source).resolve()
        stat = source.stat()
        if (source, stat.st_size, stat.st_mtime_ns) != self.source_key:
            return False
        source_streams = sampling_info(source).get("streams", ())
        if len(source_streams) != 1:
            return False
        packets = _clip_packets(clip, source_streams[0])
        if packets is None:
            return False
        times, positions, sizes, first, tb, duration_ticks = packets
        visible = times[first:]
        cols = 10
        rows = ceil(int(duration*3) / cols)
        count = min(cols*rows, int(duration_ticks * tb * 3 + Fraction(1, 2)))
        if not count:
            return False
        order = [first + _sample_index(visible, tb, i) for i in range(count)]
        index = bisect_left(visible, Fraction(4) / tb)
        poster_index = first + (index if index < len(visible) else 0)
        windows = [self.track_index.window(start)] if self.track_index is not None else self.windows
        for window in windows:
            if window is None or window.time_base != tb or not window.pts[0]*tb-1 <= start <= window.pts[-1]*tb+1:
                continue
            for base in window.keys:
                if base + len(times) > len(window.pts) or window.sizes[base] != sizes[0]:
                    continue
                # The clip is freshly stream-copied from this source. Validate every
                # compressed picture from its IDR, including pre-roll references.
                if any(window.sizes[base+i] != size for i,size in enumerate(sizes)):
                    continue
                points = [window.pts[base+i] for i in order]
                poster_tick = window.pts[base+poster_index]
                prefix_count = max((i + 1 for i, tick in enumerate(points) if tick not in self.offsets), default=0)
                if poster_tick not in self.offsets or prefix_count > len(points) // 2:
                    continue
                original_offsets = window.positions[base:base+len(sizes)]
                if not _same_video_packets(source, clip, original_offsets, positions, sizes):
                    continue
                self._encode(points, poster_tick, rows, sprite, poster, clip, prefix_count)
                return True
        return False

    def _encode(self, points, poster, rows, sprite_path, poster_path, clip, prefix_count):
        # Append the independent poster last, after all scrub samples. FFmpeg
        # encodes both images with the same quantization and sample aspect ratio.
        with TemporaryFile(dir=Path(sprite_path).parent, buffering=0) as stream, poster_path.open("w+b",buffering=0) as output:
            if prefix_count:
                mode = decode_options(clip)
                sampling = mode.sample_filter("fps=3") if mode else "fps=3"
                result = run_media(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                                    "-threads", "1", "-filter_threads", "1", *(mode.input_args if mode else ()),
                                    "-i", str(clip), "-vf", sampling + ",scale=384:-1:out_range=full",
                                    "-frames:v", str(prefix_count), "-threads", "1", "-pix_fmt", "yuv420p",
                                    "-fps_mode", "passthrough", "-f", "yuv4mpegpipe", "pipe:1"],
                                   timeout=30, output_file=stream)
                result.check_returncode()
                length = stream.seek(0, 2)
                stream.seek(0)
                prefix_header = stream.readline(4096)
                if ([x for x in prefix_header.split() if not x.startswith(b"F")] !=
                        [x for x in self.header.split() if not x.startswith(b"F")]
                        or length != len(prefix_header) + prefix_count * self.frame_bytes):
                    raise ValueError("Clip prefix has incompatible thumbnail geometry")
                stream.seek(0, 2)
            else:
                stream.write(self.header)
            for tick in [*points[prefix_count:], poster]:
                checkpoint()
                stream.write(self._read_frame(tick))
            graph = (f"[0:v]split[g][p];[g]trim=end_frame={len(points)},tile=10x{rows}[grid];"
                     f"[p]trim=start_frame={len(points)},setpts=PTS-STARTPTS[poster]")
            jpeg = ["-q:v","5","-frames:v","1","-threads","1"]
            write_media(["ffmpeg","-nostdin","-y","-hide_banner","-loglevel","error","-threads","1",
                         "-filter_complex_threads","1","-f","yuv4mpegpipe","-i","pipe:0","-filter_complex",graph,
                         "-map","[poster]",*jpeg,"-c:v","mjpeg","-f","image2pipe","pipe:1",
                         "-map","[grid]",*jpeg],sprite_path,timeout=15,minimum_bytes=5001,input_file=stream,output_file=output)
            if output.tell() <= 0:
                raise ValueError("Empty cached clip poster")
