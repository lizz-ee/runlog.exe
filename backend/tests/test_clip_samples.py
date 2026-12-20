"""Cached highlight images must match the fresh stream-copy clip, including edit-list preroll."""
from pathlib import Path
import random
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import clip_samples, highlight_media, review_samples, video_processor
from app.processing_control import processing_work


class PackedFrameTests(unittest.TestCase):
    def test_compressed_and_raw_frames_support_exact_random_reads(self):
        bank = clip_samples.ClipSamples()
        bank.file = TemporaryFile(buffering=0)
        self.addCleanup(bank.close)
        pixels = 8192
        bank.frame_bytes = pixels + len(b"FRAME\n")
        frames = [b"FRAME\n" + bytes(range(256)) * 32, b"FRAME\n" + random.Random(53).randbytes(pixels)]
        for i, frame in enumerate(frames):
            self.assertTrue(bank._store_frame(i, frame))
        self.assertLess(bank.offsets[0][1], pixels)
        self.assertEqual(bank.offsets[1][1], pixels)
        self.assertFalse(bank._store_frame(1, frames[1]))
        for i in (1, 0, 1):
            self.assertEqual(bank._read_frame(i), frames[i])
        for i in (0, 1):
            offset, size, _ = bank.offsets[i]
            bank.file.seek(offset + size // 2)
            original = bank.file.read(1)
            bank.file.seek(offset + size // 2)
            bank.file.write(bytes([original[0] ^ 255]))
            with self.assertRaises(ValueError):
                bank._read_frame(i)

    def test_disk_cap_and_truncated_record(self):
        bank = clip_samples.ClipSamples()
        bank.file = TemporaryFile(buffering=0)
        self.addCleanup(bank.close)
        frame = b"FRAME\n" + random.Random(127).randbytes(4096)
        bank.frame_bytes = len(frame)
        with patch.object(clip_samples, "_LIMIT", 4000):
            self.assertFalse(bank._store_frame(10, frame))
            self.assertFalse(bank.offsets)
            self.assertEqual(bank.file.tell(), 0)
        self.assertTrue(bank._store_frame(10, frame))
        bank.file.truncate(2000)
        with self.assertRaises(ValueError):
            bank._read_frame(10)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
class ClipSampleTests(unittest.TestCase):
    def test_joined_and_partial_cache_match_decoding_or_decline_on_changed_input(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "recording.mp4"
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-filter_threads", "1",
                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=103.25",
                "-vf", "setsar=4/3", "-threads", "1", "-c:v", "libx264", "-g", "12",
                "-bf", "0", "-pix_fmt", "yuv420p", str(source),
            ], timeout=25, check=True, capture_output=True)
            event = {"type": "combat", "duration_seconds": 11, "timestamp_seconds": 3}
            clip, = map(Path, video_processor.cut_clips(str(source), str(folder / "reference"), [event], "sample"))
            grid_ref = clip.with_name(clip.stem + "_sprite.jpg").read_bytes()
            poster_ref = clip.with_name(clip.stem + "_thumb.jpg").read_bytes()
            hud = folder / "hud"
            hud.mkdir()
            real_run = review_samples.run_media
            def software(cmd, **kwargs):
                cmd = list(cmd)
                i = cmd.index("-hwaccel")
                del cmd[i:i+4]
                if "-/filter_complex" in cmd:
                    f = Path(cmd[cmd.index("-/filter_complex") + 1])
                    f.write_text(f.read_text().replace("hwdownload,format=nv12,", ""))
                else:
                    f = cmd.index("-filter_complex") + 1
                    cmd[f] = cmd[f].replace("hwdownload,format=nv12,", "")
                return real_run(cmd, **kwargs)
            with review_samples.collecting_review_samples(), processing_work(lambda: None, lambda: False), \
                    patch.object(review_samples, "run_media", side_effect=software):
                owner = review_samples.current_review_samples()
                self.assertTrue(owner.reserve(source))
                simulated = SimpleNamespace(input_args=highlight_media._D3D11Decode().input_args,
                                            target=SimpleNamespace(vendor=0x1002), indexed_review=True)
                batches = owner.batches(str(source), str(hud), 60, 103, simulated,
                                        ["-q:v", "3", "-threads", "1"])
                try:
                    next(batches)
                    cache = owner.clip_samples
                    grid, poster = folder / "grid.jpg", folder / "poster.jpg"
                    for partial in (False, True):
                        if partial:
                            w = cache.track_index.window(0) if cache.track_index is not None else cache.windows[0]
                            for t in list(cache.offsets):
                                if 3 <= t * w.time_base < 4:
                                    del cache.offsets[t]
                        with self.subTest(partial=partial), patch("app.clip_samples.decode_options", return_value=None):
                            self.assertTrue(cache.render(source, clip, 3, 11, grid, poster))
                            self.assertEqual(grid.read_bytes(), grid_ref)
                            self.assertEqual(poster.read_bytes(), poster_ref)
                    from app.clip_samples import _clip_packets
                    _, positions, sizes, _, _, _ = _clip_packets(clip)
                    offset = positions[3] + sizes[3] // 2
                    with clip.open("r+b") as output:
                        output.seek(offset)
                        byte = output.read(1)[0]
                        output.seek(offset)
                        output.write(bytes([byte ^ 1]))
                    self.assertFalse(cache.render(source, clip, 3, 11, grid, poster))
                finally:
                    batches.close()
                    owner.close()
            self.assertIsNone(owner.clip_samples.file)
