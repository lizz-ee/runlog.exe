"""Build a bounded sample index for plain, single-video, zero-origin RunLog MP4 files."""
from array import array
from bisect import bisect_left, bisect_right
from fractions import Fraction
from pathlib import Path
from struct import Struct, error as StructError, unpack_from
import sys

from ..highlight_media import sampling_info
from ..processing_control import checkpoint
from .sparse_decode import PacketWindow, SparseBatch, _is_closed_idr, _PACKET_LIMIT, _MAX_SEGMENTS


# Fall back to the bounded ffprobe reader for longer files or uncommon MP4 layouts.
_MAX_SAMPLES = 250_000
_MAX_MOOV = 16 * 1024**2
_U32 = Struct(">I")


def _require(condition):
    if not condition:
        raise ValueError("Unsupported MP4 sample table")


def _boxes(data):
    cursor = 0
    while cursor < len(data):
        _require(cursor + 8 <= len(data))
        size, name = unpack_from(">I4s", data, cursor)
        _require(8 <= size <= len(data) - cursor)
        yield name, data[cursor + 8:cursor + size]
        cursor += size


def _children(data):
    children = {}
    for name, child in _boxes(data):
        _require(name not in children)
        children[name] = child
    return children


def _top_level(path):
    length = path.stat().st_size
    cursor = 0
    moov = None
    media = []
    with path.open("rb") as source:
        for _ in range(128):
            if cursor == length:
                break
            source.seek(cursor)
            header = source.read(8)
            _require(len(header) == 8)
            size, name = unpack_from(">I4s", header)
            header_bytes = 8
            if size == 1:
                size = unpack_from(">Q", source.read(8))[0]
                header_bytes = 16
            if size == 0:
                size = length - cursor
            _require(header_bytes <= size <= length - cursor and name != b"moof")
            if name == b"moov":
                _require(moov is None and size <= _MAX_MOOV)
                moov = memoryview(source.read(size - header_bytes))
                _require(len(moov) == size - header_bytes)
            if name == b"mdat":
                media.append((cursor + header_bytes, cursor + size))
            cursor += size
    _require(cursor == length and moov is not None and media)
    return moov, media


def _table(data, form, max_rows=_MAX_SAMPLES):
    record = Struct(form)
    count = _U32.unpack_from(data, 4)[0]
    _require(data[:4] == bytes(4) and count <= max_rows and len(data) == 8 + record.size * count)
    return record.iter_unpack(data[8:])


def _integers(data, code, size):
    _require(len(data) % size == 0)
    result = array(code)
    result.frombytes(data)
    if sys.byteorder == "little":
        result.byteswap()
    return result


def _clock(header):
    version = header[0]
    _require(version in (0, 1))
    return unpack_from(">IQ" if version else ">II", header, 20 if version else 12)


def _track(moov):
    tracks = []
    movie_scale = None
    for name, box in _boxes(moov):
        if name == b"mvhd":
            movie_scale, _ = _clock(box)
        if name == b"mvex":
            raise ValueError("Fragmented source")
        if name == b"trak":
            track = _children(box)
            mdia = _children(track[b"mdia"])
            if mdia[b"hdlr"][8:12] == b"vide":
                tracks.append((track, mdia))
    _require(len(tracks) == 1 and movie_scale)
    track, mdia = tracks[0]
    timescale, duration = _clock(mdia[b"mdhd"])
    _require(0 < timescale <= 500_000 and duration > 0)
    if b"edts" in track:
        edits = _children(track[b"edts"])[b"elst"]
        version = edits[0]
        _require(version in (0, 1) and _U32.unpack_from(edits, 4)[0] == 1)
        segment, origin, speed = unpack_from(">QqI" if version else ">IiI", edits, 8)
        _require(origin == 0 and speed == 65536 and abs(segment * timescale - duration * movie_scale) <= timescale)
    media_info = _children(mdia[b"minf"])
    reference = _children(media_info[b"dinf"])[b"dref"]
    _require(reference[:8] == bytes(7) + b"\x01")
    (url, flags), = _boxes(reference[8:])
    _require(url == b"url " and flags == b"\x00\x00\x00\x01")
    tree = _children(media_info[b"stbl"])
    _require(not {b"ctts", b"cslg", b"sgpd", b"sbgp", b"senc", b"saio", b"saiz"}.intersection(tree))
    desc = tree[b"stsd"]
    _require(desc[:8] == bytes(7) + b"\x01")
    (name, entry), = _boxes(desc[8:])
    _require(name in (b"hvc1", b"avc1") and entry[6:8] == b"\x00\x01")
    return tree, Fraction(1, timescale), duration, "hevc" if name == b"hvc1" else "h264"


class _TrackIndex:
    def __init__(self, path, identity, pts, durations, sizes, positions, keys, tb, duration, codec):
        self.path = path
        self.identity = identity
        self.pts, self.durations, self.sizes, self.positions = pts, durations, sizes, positions
        self.keys = keys
        self.time_base, self.duration, self.codec = tb, duration, codec
        self.checked = set()

    def _check_keys(self, keys):
        with self.path.open("rb") as source:
            for i in keys:
                if i in self.checked:
                    continue
                checkpoint()
                if not _is_closed_idr(source, self.positions[i], self.sizes[i], self.codec == "hevc"):
                    return False
                self.checked.add(i)
        return True

    def for_ticks(self, ticks):
        """Build a small independent decode for missing thumbnail packets."""
        stat = self.path.stat()
        if (stat.st_size, stat.st_mtime_ns) != self.identity:
            return None
        wanted = tuple(sorted(set(ticks)))
        if not 0 < len(wanted) <= _PACKET_LIMIT:
            return None
        ends = {}
        for tick in wanted:
            i = bisect_left(self.pts, tick)
            if i == len(self.pts) or self.pts[i] != tick:
                return None
            key = self.keys[bisect_right(self.keys, i)-1]
            ends[key] = i
        if len(ends) > _MAX_SEGMENTS or not self._check_keys(ends):
            return None
        ranges = []
        for key, last in ends.items():
            # Keep one successor in a truncated GOP, just as in the HUD scan.
            next_key = bisect_right(self.keys, key)
            limit = self.keys[next_key] if next_key < len(self.keys) else len(self.pts)
            ranges.append((key, min(last + 1, limit - 1)))
        return SparseBatch(self.pts, self.time_base, ranges, wanted)

    def window(self, start):
        stat = self.path.stat()
        if (stat.st_size, stat.st_mtime_ns) != self.identity:
            return None
        before = max(0, bisect_right(self.pts, Fraction(max(0, start-2)) / self.time_base) - 1)
        key_start = bisect_right(self.keys, before) - 1
        left = self.keys[key_start]
        end = min(len(self.pts), left + _PACKET_LIMIT)
        key_end = bisect_left(self.keys, end)
        if key_end - key_start > 2 * _MAX_SEGMENTS:
            return None
        selected = self.keys[key_start:key_end]
        if not self._check_keys(selected):
            return None
        keys = {i-left: (self.positions[i], self.sizes[i]) for i in selected}
        return PacketWindow(self.pts[left:end], self.sizes[left:end], self.positions[left:end], self.durations[left:end],
                            self.time_base, keys, self.duration, end == len(self.pts), self.codec)


def read_index(source):
    path = Path(source)
    if path.suffix.lower() != ".mp4":
        return None
    try:
        checkpoint()
        stat = path.stat()
        identity = stat.st_size, stat.st_mtime_ns
        moov, media = _top_level(path)
        tables, tb, duration, codec = _track(moov)
        info = sampling_info(path)
        stream, = info["streams"]
        _require(stream["codec_name"] == codec and Fraction(stream["time_base"]) == tb
                 and int(stream["duration_ts"]) == duration and float(stream["start_time"]) == 0
                 and float(info["format"]["start_time"]) == 0)
        fixed, count = unpack_from(">II", tables[b"stsz"], 4)
        _require(0 < count <= _MAX_SAMPLES and not fixed and len(tables[b"stsz"]) == 12 + 4*count)
        sizes = _integers(tables[b"stsz"][12:], "I", 4)
        keys = array("I", (value-1 for (value,) in _table(tables[b"stss"], ">I")))
        _require(keys and keys[0] == 0 and keys[-1] < count and all(a < b for a,b in zip(keys, keys[1:])))
        durations = array("I")
        for n, delta in _table(tables[b"stts"], ">II"):
            _require(0 < n <= count - len(durations) and delta)
            durations.extend(array("I", [delta]) * n)
        _require(len(durations) == count and sum(durations) == duration)
        pts = array("q")
        t = 0
        for i, delta in enumerate(durations):
            if i % 2048 == 0:
                checkpoint()
            pts.append(t)
            t += delta
        use64 = b"co64" in tables
        chunk_table = tables[b"co64" if use64 else b"stco"]
        offsets = _integers(chunk_table[8:], "Q" if use64 else "I", 8 if use64 else 4)
        _require(0 < len(offsets) <= count and len(offsets) == _U32.unpack_from(chunk_table, 4)[0])
        runs = iter(_table(tables[b"stsc"], ">III"))
        first, per, desc = next(runs)
        _require(first == 1 and per and desc == 1)
        following = next(runs, None)
        positions = array("q")
        last_end = 0
        media_index = 0
        for number, offset in enumerate(offsets, 1):
            if number % 2048 == 0:
                checkpoint()
            if following and following[0] == number:
                first, per, desc = following
                _require(per and desc == 1)
                following = next(runs, None)
            _require((not following or number < following[0] <= len(offsets)) and offset >= last_end
                     and per <= count-len(positions))
            while media_index < len(media) and offset >= media[media_index][1]:
                media_index += 1
            _require(media_index < len(media) and offset >= media[media_index][0])
            for _ in range(per):
                size = sizes[len(positions)]
                _require(0 < size <= 8*1024**2)
                positions.append(offset)
                offset += size
            _require(offset <= media[media_index][1])
            last_end = offset
        _require(len(positions) == count and following is None)
        current = path.stat()
        _require((current.st_size, current.st_mtime_ns) == identity)
        return _TrackIndex(path, identity, pts, durations, sizes, positions, keys, tb, duration, codec)
    except (OSError, ValueError, IndexError, KeyError, TypeError, OverflowError, StopIteration, ArithmeticError, StructError):
        return None
