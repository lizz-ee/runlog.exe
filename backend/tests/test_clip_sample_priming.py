from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import clip_samples
from app.alpha.mp4_index import read_index
from app.processing_control import ProcessingCancelled


@unittest.skipUnless(shutil.which("ffmpeg"), "requires bundled FFmpeg")
class ClipSamplePrimingTests(unittest.TestCase):
    def test_one_supplemental_decode_restores_exact_pixels_for_two_clips(self):
        ff = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-threads", "1", "-filter_threads", "1"]
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "run.mp4"
            subprocess.run([*ff, "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=6:duration=14",
                            "-threads", "1", "-c:v", "libx264", "-bf", "0", "-g", "6",
                            "-x264-params", "scenecut=0", "-pix_fmt", "yuv420p", str(source)],
                           capture_output=True, check=True, timeout=20)
            index = read_index(source)
            self.assertIsNotNone(index)
            raw = folder / "continuous.y4m"
            subprocess.run([*ff, "-i", str(source), "-vf", "format=yuv420p,scale=384:-1:out_range=full",
                            "-threads", "1", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough",
                            "-f", "yuv4mpegpipe", str(raw)], capture_output=True, check=True, timeout=20)
            bank = clip_samples.ClipSamples()
            self.addCleanup(bank.close)
            stat = source.stat()
            bank.source_key = source.resolve(), stat.st_size, stat.st_mtime_ns
            bank.file = TemporaryFile(dir=temp, buffering=0)
            bank.track_index = index
            bank.windows = [index.window(0)]
            bank.frame_bytes = 6 + 384 * 216 * 3 // 2
            # All cached offsets except these three are already available.
            wanted = [index.pts[2], index.pts[30], index.pts[64]]
            bank.offsets = {p:0 for p in index.pts if p not in wanted}
            with raw.open("rb") as truth:
                bank.header = truth.readline()
                expected = {}
                for p in index.pts:
                    frame = truth.read(bank.frame_bytes)
                    if p in wanted:
                        expected[p] = frame
            events = [dict(type="combat", timestamp_seconds=t, duration_seconds=10) for t in (0,2)]
            mode = SimpleNamespace(input_args=(), sample_filter=lambda clock:clock)
            with patch.object(clip_samples, "decode_options", return_value=mode), patch.object(
                clip_samples, "run_media", wraps=clip_samples.run_media
            ) as media:
                self.assertEqual(bank.prime(source, events), len(wanted))
                self.assertEqual(media.call_count, 1)
                self.assertEqual(bank.prime(source, events), 0)
                self.assertEqual(media.call_count, 1)
            for tick in wanted:
                self.assertEqual(bank._read_frame(tick), expected[tick])
            for tick in wanted:
                del bank.offsets[tick]
            with patch.object(clip_samples,"decode_options",return_value=mode), patch.object(
                clip_samples,"run_media",side_effect=ProcessingCancelled()
            ):
                with self.assertRaises(ProcessingCancelled):
                    bank.prime(source,events)
            self.assertFalse(list(folder.glob(".runlog-clip-samples-*")))
            bank.close()
