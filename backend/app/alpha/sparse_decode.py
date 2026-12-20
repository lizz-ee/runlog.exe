"""Skip unneeded tails of independently decodable GOPs in private LOW review jobs."""
from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from fractions import Fraction
import math
import os
from pathlib import Path
import subprocess

from ..highlight_media import run_media
from ..processing_control import checkpoint


# The recorder writes at most 60 frames/second. Limit packet metadata even if
# a third-party video advertises an incorrect frame rate or unusually long GOP.
_PACKET_LIMIT = 4608
_MAX_SEGMENTS = 96


@dataclass
class SparseBatch:
    pts: array
    time_base: Fraction
    ranges: list[tuple[int, int]]
    selected_pts: tuple[int, ...]

    def input_args(self, source, folder):
        """Keep user paths out of the concat language; every entry uses the same private hard link."""
        folder = Path(folder)
        alias = folder / "source.mp4"
        os.link(source, alias)
        times = [math.ceil(self.pts[left] * self.time_base * 1_000_000) for left, _ in self.ranges]
        lines = ["ffconcat version 1.0"]
        for i, (_, right) in enumerate(self.ranges):
            # Round the seek up by less than a track tick so even a fractional
            # IDR timestamp seeks to that IDR. The exclusive end selects the last packet.
            end_us = math.ceil((self.pts[right] + Fraction(1, 2)) * self.time_base * 1_000_000)
            lines.extend(("file source.mp4", f"inpoint {times[i]}us", f"outpoint {end_us}us"))
            if i + 1 < len(times):
                # Differences of integral microsecond boundaries avoid accumulating
                # a new rounding error at every splice. Original PTS remain intact.
                lines.append(f"duration {times[i+1] - times[i]}us")
        manifest = folder / "slices.ffconcat"
        manifest.write_text("\n".join(lines) + "\n", encoding="ascii")
        return ["-copyts", "-itsoffset", f"{times[0]}us", "-f", "concat",
                "-safe", "1", "-protocol_whitelist", "file", "-i", str(manifest)]

@dataclass
class PacketWindow:
    pts: array
    sizes: array
    positions: array
    durations: array
    time_base: Fraction
    keys: dict[int, tuple[int, int]]
    duration_ticks: int
    complete: bool
    codec: str

    def plan(self, start, stop, first_tile, end_tile, rate, extra_times=(), *, max_fraction=.82):
        if not .05 <= rate <= 3 or not 0 < stop-start <= 60:
            return None
        selected = _ranges(self.pts, list(self.keys), self.time_base, start, stop,
                           first_tile, end_tile, rate, self.complete, extra_times, max_fraction)
        if selected:
            ranges, indexes = selected
            if indexes[0] != ranges[0][0]:
                indexes.insert(0, ranges[0][0])  # Keep the sparse decoder's initial presentation clock.
            return SparseBatch(self.pts, self.time_base, ranges, tuple(self.pts[i] for i in indexes))
        return None


def _is_closed_idr(file, position, size, hevc):
    """A container key flag alone can also describe an open-GOP recovery point."""
    end = position + size
    for _ in range(32):
        if position + 6 > end:
            return False
        file.seek(position)
        header = file.read(6)
        if len(header) < 6 or header[4] & 128:
            return False
        length = int.from_bytes(header[:4], "big")
        position += 4 + length
        if length < (2 if hevc else 1) or position > end:
            return False
        kind = (header[4] >> 1) & 63 if hevc else header[4] & 31
        if hevc and kind < 32:
            return kind in (19, 20) and header[5] & 7 != 0
        if not hevc and kind < 6:
            return kind == 5
    return False


def _ranges(pts, keys, tb, start, stop, first_tile, end_tile, rate, last_pts, extra_times, max_fraction=.82):
    # fps rounds input timestamps to nearest. The last frame strictly
    # before each output-bin boundary supplies its output.
    targets = [(Fraction(2*i+1, 2) / tb, Fraction(2*i+1, 2) / tb) for i in range(start, stop)]
    # FFmpeg reduces the decimal preview cadence to a bounded rational.
    # Retain neighbors on both sides of a small rounding margin; the original
    # fps filters still make the actual decision on the original clock.
    margin = .001 + 2e-6 * (end_tile + 1) / rate
    scale = float(tb)
    for i in range(first_tile, end_tile):
        center = (i + .5) / rate
        targets.append(((center-margin)/scale, (center+margin)/scale))
    selected = set()
    for low, high in targets:
        # A seek that landed on the far side of an input timestamp gap must
        # go through the normal preroll retry instead of shifting the samples.
        if pts[0] and pts[0] > low:
            return None
        first = max(0, bisect_left(pts, low) - 1)
        after = bisect_left(pts, high)
        if after == len(pts) and not last_pts:
            return None
        selected.update(range(first, max(first+1, after)))
    # A later selected frame advances all earlier bins. Only the final bin
    # needs its own following frame (or the original final frame at true EOF).
    flush = bisect_left(pts, max(high for _, high in targets))
    selected.add(min(flush, len(pts)-1))
    for time in extra_times:
        tick = round(time / scale)
        index = bisect_left(pts, tick)
        if index == len(pts) or pts[index] != tick:
            return None
        selected.add(index)
    bounds = {}
    for index in selected:
        key = keys[bisect_right(keys, index)-1]
        bounds[key] = max(bounds.get(key, key), index)
    # A D3D12 decoder intermittently returned a damaged last selected picture
    # at a truncated GOP boundary. Keep one original successor before splicing.
    for last in tuple(bounds.values()):
        if last + 1 < len(pts):
            guard = last + 1
            key = keys[bisect_right(keys, guard)-1]
            bounds[key] = max(bounds.get(key, key), guard)
            selected.add(guard)
    ranges = []
    for first, last in sorted(bounds.items()):
        if ranges and first - ranges[-1][1] <= 3:
            ranges[-1] = ranges[-1][0], last
        else:
            ranges.append((first, last))
    if not ranges or len(ranges) > _MAX_SEGMENTS:
        return None
    decoded = sum(last-first+1 for first, last in ranges)
    if decoded < max_fraction * (ranges[-1][1]-ranges[0][0]+1):
        return ranges, sorted(selected)
    return None


def read_window(source, start):
    """Read a limited, presentation-ordered index with independently verified IDRs."""
    source = Path(source)
    if source.suffix.lower() != ".mp4":
        return None
    try:
        checkpoint()
        result = run_media(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals",
                            f"{max(0,start-2)}%+#{_PACKET_LIMIT}", "-show_entries",
                            "packet=pts,dts,duration,size,pos,flags:packet_side_data=side_data_type:"
                            "stream=codec_name,codec_tag_string,has_b_frames,time_base,start_pts,duration_ts",
                            "-of", "compact=p=1", str(source)], text=True, timeout=15)
        result.check_returncode()
        pts = array("q")
        sizes = array("I")
        positions = array("q")
        durations = array("I")
        keys = {}
        stream = None
        last_duration = 0
        for row in result.stdout.splitlines():
            kind, _, fields = row.partition("|")
            values = dict(field.split("=", 1) for field in fields.split("|"))
            if kind == "stream":
                stream = values
            elif kind == "packet":
                timestamp = int(values["pts"])
                if (timestamp != int(values["dts"]) or timestamp < 0 or (pts and timestamp <= pts[-1])
                        or values["flags"] not in ("K__", "___", "K_", "__")):
                    return None
                size = int(values["size"])
                position = int(values["pos"])
                if size <= 0 or position < 0:
                    return None
                if values["flags"].startswith("K"):
                    keys[len(pts)] = position, size
                last_duration = int(values["duration"])
                if last_duration <= 0:
                    return None
                pts.append(timestamp)
                sizes.append(size)
                positions.append(position)
                durations.append(last_duration)
            else:
                return None
        if not stream or not pts or 0 not in keys or stream["has_b_frames"] != "0" or int(stream["start_pts"]):
            return None
        codec = stream["codec_name"], stream["codec_tag_string"]
        if codec not in (("hevc", "hvc1"), ("h264", "avc1")):
            return None
        tb = Fraction(stream["time_base"])
        if tb < Fraction(1, 500_000) or tb > 1:
            return None
        duration = int(stream["duration_ts"])
        complete = last_duration > 0 and pts[-1] + last_duration == duration
        if not 0 < duration or len(keys) > 2 * _MAX_SEGMENTS:
            return None
        with source.open("rb") as inp:
            for position, size in keys.values():
                checkpoint()
                if not _is_closed_idr(inp, position, size, codec[0] == "hevc"):
                    return None
        return PacketWindow(pts, sizes, positions, durations, tb, keys, duration, complete, codec[0])
    except (OSError, ValueError, OverflowError, KeyError, ZeroDivisionError, subprocess.SubprocessError):
        pass
    return None
