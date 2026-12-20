"""Collect full-review thumbnails alongside the LOW-mode HUD scan."""
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil, isfinite
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Lock
from uuid import uuid4
from weakref import WeakSet, finalize

from .highlight_media import run_media, sampling_info
from .clip_samples import ClipSamples, compact_review_graph
from .processing_control import checkpoint


_collector = ContextVar("review_samples", default=None)
_outstanding = WeakSet()
_lock = Lock()
# A landscape grid needs at most 64 MiB at 384px. A long backlog keeps
# at most three such files; the existing preview queue handles overflow.
_MAX_PENDING = 3
_TILES = 300
_WIDTH = 384


@contextmanager
def collecting_review_samples():
    candidate = ReviewSamples()
    token = _collector.set(candidate)
    try:
        yield
    finally:
        candidate.clip_samples.close()
        _collector.reset(token)


def current_review_samples():
    return _collector.get()


def _identity(path):
    source = Path(path).resolve()
    stat = source.stat()
    return source, stat.st_size, stat.st_mtime_ns


def _part_header(part, count):
    """Check the exact bounded YUV420 payload before appending it."""
    size = part.seek(0, 2)
    part.seek(0)
    line = part.readline(4096)
    fields = line.split()
    if not fields or fields[0] != b"YUV4MPEG2" or not line.endswith(b"\n"):
        return None
    tags = {field[:1]: field[1:] for field in fields[1:]}
    try:
        width, height = int(tags[b"W"]), int(tags[b"H"])
    except (KeyError, ValueError):
        return None
    if width != _WIDTH or not 0 < height <= _WIDTH or not tags.get(b"C", b"").startswith(b"420"):
        return None
    frame_bytes = len(b"FRAME\n") + width * height + 2 * ((width + 1) // 2) * ((height + 1) // 2)
    return (line, frame_bytes) if size == len(line) + count * frame_bytes else None


class ReviewSamples:
    """The queued preview closure owns the delete-on-close sample file."""

    def __init__(self):
        self.file = None
        self.jpeg_size = 0
        self._close_file = None
        self.ready = False
        self.duration = 0
        self.source_key = None
        self.clip_samples = ClipSamples()
        self.predict_highlights = None
        self.fragment_header = None

    def close(self):
        self.ready = False
        self.jpeg_size = 0
        self.clip_samples.close()
        if self.file is not None:
            self._close_file()
            self.file = None
        with _lock:
            _outstanding.discard(self)

    def matches(self, path, duration):
        return self.ready and duration == self.duration and _identity(path) == self.source_key

    def _pack_grid(self):
        """Keep a finished JPEG while the optional preview waits behind other jobs."""
        output = None
        try:
            output = TemporaryFile(dir=self.source_key[0].parent, buffering=0)
            result = run_media(
                ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-filter_threads", "1",
                 "-f", "yuv4mpegpipe", "-i", "pipe:0", "-vf", "tile=10x30", "-q:v", "5",
                 "-frames:v", "1", "-threads", "1", "-huffman", "default",
                 "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
                timeout=30, input_file=self.file, output_file=output,
            )
            result.check_returncode()
            size = output.seek(0, 2)
            if size < 5001:
                return
            output.seek(0)
            if output.read(2) != b"\xff\xd8":
                return
            output.seek(-2, 2)
            if output.read(2) != b"\xff\xd9":
                return
            self._close_file()
            self.file = output
            self._close_file = finalize(self, output.close)
            self.jpeg_size = size
            output = None
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass  # The validated Y4M remains usable by the queued encoder.
        finally:
            if output is not None:
                output.close()

    def publish_jpeg(self, destination):
        """Atomically publish the exact bytes produced from the validated 300 samples."""
        temporary = destination.with_name(f".runlog-{uuid4().hex}.jpg")
        try:
            self.file.seek(0)
            with temporary.open("xb") as out:
                while chunk := self.file.read(256 * 1024):
                    checkpoint()
                    out.write(chunk)
            if temporary.stat().st_size != self.jpeg_size:
                raise ValueError("Incomplete prepared preview JPEG")
            checkpoint()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

    def reserve(self, path):
        if self.file is not None:
            return False
        source = Path(path)
        sprite = source.with_name(source.stem + "_sprite.jpg")
        if sprite.is_file() and sprite.stat().st_size > 5000 and sprite.with_suffix(".json").is_file():
            return False
        info = sampling_info(path)
        try:
            stream, = info["streams"]
            width, height = int(stream["width"]), int(stream["height"])
            duration = float(info["format"]["duration"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if not isfinite(duration) or duration < 100 or not 0 < height <= width:
            return False
        # Room for a complete grid, one decoded slice, and its HUD batch.
        if shutil.disk_usage(source.parent).free < 128 * 1024**2:
            return False
        with _lock:
            if len(_outstanding) >= _MAX_PENDING:
                return False
            _outstanding.add(self)
        self.duration = duration
        self.source_key = _identity(source)
        self.file = TemporaryFile(dir=source.parent, buffering=0)
        self._close_file = finalize(self, self.file.close)
        return True

    def batches(self, source, output_dir, batch_size, expected, decoder, jpeg_options, *, early_reads=None):
        from .alpha.sparse_decode import read_window
        from .alpha.mp4_index import read_index
        rate = _TILES / self.duration
        header = None
        try_sparse = getattr(decoder, "indexed_review", False)
        cache_clips = try_sparse
        index = read_index(source) if try_sparse else None
        if cache_clips:
            self.clip_samples.track_index = index
        # This profile admits at most one in-flight image reader per batch.
        if not try_sparse:
            early_reads = None
        for start in range(0, expected, batch_size):
            checkpoint()
            stop = min(start + batch_size, expected)
            first_tile = min(_TILES, ceil(start * rate))
            end_tile = _TILES if stop == expected else min(_TILES, ceil(stop * rate))
            tile_count = end_tile - first_tile
            if tile_count == 0:
                self.close()
                return
            hud = f"fps=1,trim=start_pts={start}:end_pts={start+batch_size},setpts=PTS-STARTPTS,format=yuv420p"
            preview = (f"fps={rate},trim=start_pts={first_tile}:end_pts={end_tile},setpts=PTS-STARTPTS,"
                       f"format=yuv420p,scale={_WIDTH}:-1:out_range=full")
            base_graph = f"[0:v:0]hwdownload,format=nv12,split[h][p];[h]{hud}[hud];[p]{preview}[tiles]"
            # first_tile / rate is at or after this HUD batch's start. The
            # earlier target therefore sets the preroll even for sparse grids.
            # If seeking crosses a timestamp gap, the count checks below extend it.
            position = max(0, start - 2)
            lookback = batch_size
            with TemporaryDirectory(prefix=".hud_batch_", dir=output_dir) as staging, TemporaryFile(dir=output_dir, buffering=0) as part:
                folder = Path(staging)
                window = index.window(start) if try_sparse and index is not None else None
                if try_sparse and window is None:
                    window = read_window(source, start)
                ticks = []
                bank = folder / "clip-samples.y4m"
                if window is not None:
                    if cache_clips:
                        try:
                            ticks = self.clip_samples.targets(window, self.source_key, start, stop)
                        except OSError:
                            pass
                else:
                    try_sparse = False

                def discard():
                    bank.unlink(missing_ok=True)
                    if early_reads is not None:
                        early_reads.discard()
                    for image in folder.glob("frame_*.jpg*"):
                        image.unlink(missing_ok=True)
                    part.seek(0)
                    part.truncate()

                adaptive = None
                mandatory = None
                if window is not None:
                    from .fragmented_review import AdaptivePackets, initialization
                    can_predict = ticks and early_reads is not None and self.predict_highlights
                    extra = () if can_predict else (float(t * window.time_base) for t in ticks)
                    mandatory = window.plan(start, stop, first_tile, end_tile, rate, extra,
                                            max_fraction=1.01 if can_predict else (.96 if ticks else .82))
                    try:
                        if mandatory and self.fragment_header is None:
                            self.fragment_header = initialization(source, window.time_base) or b""
                        if mandatory and self.fragment_header:
                            adaptive = AdaptivePackets(source, self.fragment_header, window, mandatory, ticks,
                                                      start, stop, folder, early_reads, self.predict_highlights)
                    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
                        self.fragment_header = b""

                while True:
                    seek = ["-ss", str(position), "-noaccurate_seek", "-copyts", "-start_at_zero"] if position else []
                    graph = base_graph
                    clip_output = []
                    output_clock = []
                    if ticks:
                        graph = graph.replace("split[h][p]", "split=3[h][p][c]") + ";" + self.clip_samples.graph(window, ticks)
                        clip_output = ["-map", "[cliptiles]", "-threads", "1", "-pix_fmt", "yuv420p",
                                       "-fps_mode", "passthrough", "-frames:v", str(len(ticks)),
                                       "-f", "yuv4mpegpipe", str(bank)]
                    if adaptive and getattr(decoder, "indexed_review", False):
                        compact = compact_review_graph(window, mandatory, start, stop, first_tile,
                                                       end_tile, rate, ticks)
                        if compact:
                            graph, output_clock = compact
                    graph_args = ["-filter_complex", graph]
                    if len(graph) > 16000:
                        # Keep the same bounded-memory graph for long expressions.
                        # FFmpeg reads the argument directly from our private file.
                        script = folder / "review-filter.txt"
                        script.write_text(graph, encoding="ascii")
                        graph_args = ["-/filter_complex", str(script)]
                    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                           "-threads", "1", "-filter_complex_threads", "1", *decoder.input_args,
                           *(adaptive.input_args if adaptive else [*seek, "-i", source]), *graph_args,
                           "-map", "[hud]", *jpeg_options, *output_clock, *(["-atomic_writing", "1"] if early_reads else ()),
                           "-start_number", str(start + 1),
                           "-frames:v", str(batch_size), str(folder / "frame_%04d.jpg"),
                           "-map", "[tiles]", "-threads", "1", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough",
                           "-frames:v", str(tile_count), "-f", "yuv4mpegpipe", "pipe:1", *clip_output]
                    try:
                        result = run_media(cmd, timeout=300, on_interrupted=discard, output_file=part,
                                           on_started=(lambda: early_reads.start(folder, start, stop)) if early_reads else None,
                                           **({"input_producer": adaptive} if adaptive else {}))
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        if not adaptive:
                            raise
                        discard()
                        adaptive = None
                        try_sparse = False
                        continue
                    finally:
                        if early_reads is not None:
                            early_reads.finish()
                    frames = sorted(folder.glob("frame_*.jpg"), key=lambda file: int(file.stem[6:]))
                    valid_hud = len(frames) >= stop-start and all(
                        file.name == f"frame_{index:04d}.jpg" and file.stat().st_size
                        for index, file in enumerate(frames, start+1)
                    )
                    geometry = _part_header(part, tile_count)
                    if not result.returncode and valid_hud and geometry:
                        if adaptive:
                            ticks = adaptive.output_ticks or []
                        break
                    if adaptive:
                        discard()
                        adaptive = None
                        try_sparse = False
                        continue
                    if ticks:
                        discard()
                        ticks = []
                        continue
                    result.check_returncode()
                    if position <= 0:
                        raise ValueError("Incomplete HUD frames or review samples")
                    discard()
                    position = max(0, position - lookback)
                    lookback *= 2
                part_header, frame_bytes = geometry
                if header is None:
                    header = part_header
                    self.file.write(header)
                elif part_header != header:
                    raise ValueError("Review sample geometry changed")
                while block := part.read(256 * 1024):
                    checkpoint()
                    self.file.write(block)
                committed = getattr(early_reads, "committed", None)
                defer_bank = bool(ticks and self.clip_samples.track_index is not None
                                  and committed is not None and self.predict_highlights)
                if defer_bank:
                    # The consumer publishes the validated HUD events before it asks
                    # for the next batch. Keep this minute's private tiles until then.
                    yield frames
                if ticks and bank.is_file():
                    try:
                        keep = None
                        if defer_bank and len(committed) >= stop:
                            predictions = self.predict_highlights(committed, [], None)
                            keep = self.clip_samples.needed_after_batch(predictions, start, stop)
                        with bank.open("rb") as inp:
                            geometry = _part_header(inp, len(ticks))
                            if geometry:
                                self.clip_samples.append(inp, geometry, window, ticks, keep=keep)
                    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
                        self.clip_samples.close()
                if not defer_bank:
                    yield frames
                if end_tile == _TILES:
                    self.file.flush()
                    if self.file.seek(0, 2) != len(header) + _TILES * frame_bytes:
                        raise ValueError("Incomplete combined review samples")
                    if cache_clips:
                        self._pack_grid()
                    self.ready = True
                    return
