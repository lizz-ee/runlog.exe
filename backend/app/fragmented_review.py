"""Feed validated, independently decodable GOP prefixes to a private review batch.

A tiny fragmented MP4 carries the original compressed packets on their original
clock. The caller still validates the complete HUD, grid and optional tile
count. Preview predictions only decide which extra packets are worth decoding.
"""
from bisect import bisect_left, bisect_right
from pathlib import Path
import struct
import time

from .highlight_media import run_media


_INPUT = ["-copyts", "-probesize", "32", "-analyzeduration", "1", "-fpsprobesize", "0",
          "-f", "mov", "-i", "pipe:0"]


def initialization(source, tb):
    if tb.numerator != 1 or str(source).startswith("\\\\"):
        return None
    # Copy codec configuration (including sample description and SAR) with
    # the bundled muxer; no original media samples belong in this header.
    result = run_media(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
                        "-i", str(source), "-map", "0:v:0", "-c:v", "copy", "-t", "0",
                        "-video_track_timescale", str(tb.denominator),
                        "-movflags", "+empty_moov+frag_keyframe+default_base_moof",
                        "-f", "mp4", "pipe:1"], timeout=15)
    result.check_returncode()
    data = result.stdout
    if not data or len(data) > 256 * 1024:
        return None
    pieces = {}
    pos = 0
    while pos + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        if size < 8 or pos + size > len(data):
            return None
        if kind in (b"ftyp", b"moov"):
            pieces[kind] = data[pos:pos+size]
        pos += size
    return pieces[b"ftyp"] + pieces[b"moov"] if len(pieces) == 2 and pos == len(data) else None


def _box(kind, data):
    return struct.pack(">I4s", 8+len(data), kind) + data


def _fragment(sequence, window, first, last):
    # One original packet per sample. Release every new IDR on its original
    # DTS. An extension inside an open fragment's GOP starts with a non-IDR.
    samples = bytearray()
    payload_size = 0
    for i in range(first, last+1):
        size = window.sizes[i]
        payload_size += size
        samples.extend(struct.pack(">III", window.durations[i], size,
                                   0x02000000 if i in window.keys else 0x01010000))
    if payload_size > 128 * 1024**2:
        raise ValueError("Compressed review fragment too large")
    mfhd = _box(b"mfhd", struct.pack(">II", 0, sequence))
    tfhd = _box(b"tfhd", struct.pack(">II", 0x020000, 1))
    tfdt = _box(b"tfdt", struct.pack(">IQ", 0x01000000, window.pts[first]))
    # moof + traf + trun box headers and the trun's three 32-bit fields.
    offset = len(mfhd)+len(tfhd)+len(tfdt)+len(samples)+36+8
    trun = _box(b"trun", struct.pack(">III", 0x701, last-first+1, offset) + samples)
    return _box(b"moof", mfhd+_box(b"traf", tfhd+tfdt+trun)) + struct.pack(">I4s", payload_size+8, b"mdat")


class AdaptivePackets:
    input_args = _INPUT

    def __init__(self, source, header, window, required, ticks, start, stop, folder, reads, predict):
        self.source = source
        self.header = header
        self.window = window
        self.ticks = ticks
        self.start, self.stop = start, stop
        self.folder, self.reads, self.predict = Path(folder), reads, predict
        self.output_ticks = None
        keys = list(window.keys)
        self.required = {}
        self.optional = {}
        self.group_end = {key: keys[i+1]-1 if i+1 < len(keys) else len(window.pts)-1
                          for i, key in enumerate(keys)}
        for tick in required.selected_pts:
            i = bisect_left(window.pts, tick)
            key = keys[bisect_right(keys, i)-1]
            self.required[key] = max(self.required.get(key, key), i)
        for tick in ticks:
            i = bisect_left(window.pts, tick)
            key = keys[bisect_right(keys, i)-1]
            self.optional.setdefault(key, []).append(i)
        self.groups = sorted(self.required.keys() | self.optional.keys())

    def __call__(self, pipe, stopped):
        window = self.window
        self.output_ticks = None
        events = list(self.reads.committed) if self.optional and self.reads is not None else []
        latest = self.start
        intervals = []
        previous = events[-1] if events else {}
        dirty = bool(events)
        retained = []
        pipe.write(self.header)
        with open(self.source, "rb") as source:
            sequence = 0

            def write(first, last):
                nonlocal sequence
                if first > last:
                    return
                sequence += 1
                pipe.write(_fragment(sequence, window, first, last))
                for i in range(first, last+1):
                    source.seek(window.positions[i])
                    remaining = window.sizes[i]
                    while remaining:
                        if stopped.is_set():
                            return
                        block = source.read(min(remaining, 128*1024))
                        if not block:
                            raise ValueError("Review packet ended before its declared size")
                        pipe.write(block)
                        remaining -= len(block)
                pipe.flush()

            for key in self.groups:
                if stopped.is_set():
                    return
                last = self.required.get(key, key-1)
                write(key, last)
                choices = self.optional.get(key, ())
                if choices and choices[-1] > last:
                    # Feed a second of mandatory work without waiting for the
                    # newest JPEG. A slow OCR read must never hold up decoding.
                    deadline = time.monotonic() + .035
                    lookback = float(window.pts[key]*window.time_base) - 2
                    while latest < self.stop:
                        observed = self.reads.results.get(self.folder / f"frame_{latest+1:04d}.jpg")
                        if observed is None:
                            if latest > lookback or time.monotonic() >= deadline or stopped.wait(.002):
                                break
                            continue
                        event = {**observed, "timestamp":latest}
                        events.append(event)
                        state = event.get("state")
                        if state in {"close_call", "pve_kill", "pvp_kill", "combat", "death", "extraction", "revive"}:
                            dirty |= state != previous.get("state") or event.get("kill_feed") != previous.get("kill_feed")
                        previous = event
                        latest += 1
                    if dirty:
                        intervals = []
                        for candidate in self.predict(events, [], None):
                            kind = candidate["type"]
                            lead = 0 if kind in {"pvp_kill", "death", "revive", "close_call", "combat"} else 3
                            begin = max(0, candidate["timestamp_seconds"] - lead)
                            intervals.append((begin, begin + candidate["duration_seconds"] + .1))
                        dirty = False
                    extra = last
                    for i in choices:
                        t = float(window.pts[i]*window.time_base)
                        if t <= self.start+1 or any(lo <= t <= hi for lo,hi in intervals):
                            extra = max(extra, i)
                    if extra > last:
                        # Keep the same decoder guard picture as the static
                        # sparse path when cutting an optional GOP extension.
                        extra = min(extra+1, self.group_end[key])
                        write(max(key, last+1), extra)
                        last = extra
                retained.extend(window.pts[i] for i in choices if i <= last)
        self.output_ticks = retained
