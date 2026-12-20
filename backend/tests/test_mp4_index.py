"""Guard the fast MP4 sample table path against wrong clocks and offsets."""
from pathlib import Path
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from app.alpha.mp4_index import read_index
from app.alpha.sparse_decode import read_window


class MP4IndexTests(unittest.TestCase):
    def test_truncated_or_oversized_boxes_decline(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "broken.mp4"
            for data in (b"", b"\x00\x00\x00\x10moov", b"\xff\xff\xff\xffmdat",
                         b"\x00\x00\x00\x01mdat\xff", b"\x00\x00\x00\x08moof"):
                with self.subTest(data=data):
                    path.write_bytes(data)
                    self.assertIsNone(read_index(path))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_packet_arrays_match_demuxer_for_vfr_and_reject_reordering(self):
        with TemporaryDirectory() as root:
            for bframes in (0, 2):
                path = Path(root) / f"fixture-{bframes}.mp4"
                subprocess.run([
                    "ffmpeg", "-v", "error", "-threads", "1", "-filter_threads", "1", "-f", "lavfi", "-i",
                    "testsrc2=size=160x92:rate=12:duration=13", "-vf", "select='not(between(t,3.1,4.9))'",
                    "-fps_mode", "vfr", "-c:v", "libx264", "-g", "12", "-bf", str(bframes),
                    "-threads", "1", "-movflags", "+faststart", str(path),
                ], check=True, capture_output=True, timeout=15)
                index = read_index(path)
                if bframes:
                    self.assertIsNone(index)
                    continue
                reference = read_window(path, 0)
                self.assertIsNotNone(index)
                actual = index.window(0)
                self.assertEqual(actual, reference)
                tick = actual.pts[17]
                plan = index.for_ticks([tick, actual.pts[25]])
                self.assertIsNotNone(plan)
                self.assertEqual(plan.selected_pts, (tick, actual.pts[25]))
                self.assertIsNone(index.for_ticks([tick + 1]))
                old = path.stat()
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))
                self.assertIsNone(index.window(0))
                self.assertIsNone(index.for_ticks([tick]))
