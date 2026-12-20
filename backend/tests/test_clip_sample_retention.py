"""Preserve optional pixels only after the actual HUD batch has committed."""
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import clip_samples, highlight_media, review_samples, video_processor
from app.processing_control import processing_work


class ClipRetentionTests(unittest.TestCase):
    def test_crossing_window_uses_same_source_clock_as_final_prime(self):
        index = SimpleNamespace(pts=list(range(1500)), time_base=Fraction(1, 12))
        event = {"type": "extraction", "timestamp_seconds": 61, "duration_seconds": 11}
        left = clip_samples._candidate_ticks(index, event, 0, 60)
        right = clip_samples._candidate_ticks(index, event, 60, 120)
        self.assertTrue(left and right)
        self.assertFalse(left & right)
        self.assertEqual(left | right, clip_samples._candidate_ticks(index, event))
        self.assertIn(62 * 12, right)  # Start = 58s, poster = 62s.
        self.assertFalse(clip_samples._candidate_ticks(index, event, 75, 100))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_committed_seam_retains_selected_frames_and_late_event_repairs_its_own(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / "recording.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=10:duration=102", "-threads", "1", "-c:v", "libx264",
                            "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p", str(source)],
                           timeout=25, check=True, capture_output=True)
            crossing = {"type": "combat", "timestamp_seconds": 55, "duration_seconds": 11}
            late_audio = {"type": "combat", "timestamp_seconds": 17, "duration_seconds": 11}
            refs = video_processor.cut_clips(str(source), str(folder / "refs"), [crossing, late_audio], "test")
            self.assertEqual(len(refs), 2)
            ffmpeg = review_samples.run_media

            def software(command, **kwargs):
                cmd = list(command)
                i = cmd.index("-hwaccel")
                del cmd[i:i+4]
                if "-/filter_complex" in cmd:
                    f = Path(cmd[cmd.index("-/filter_complex")+1])
                    f.write_text(f.read_text().replace("hwdownload,format=nv12,", ""))
                else:
                    f = cmd.index("-filter_complex") + 1
                    cmd[f] = cmd[f].replace("hwdownload,format=nv12,", "")
                return ffmpeg(cmd, **kwargs)

            with review_samples.collecting_review_samples(), processing_work(lambda: None, lambda: False), \
                 patch.object(review_samples, "run_media", side_effect=software):
                owner = review_samples.current_review_samples()
                self.assertTrue(owner.reserve(source))
                owner.fragment_header = b""  # CPU proxy exercises the unfragmented fallback graph.
                owner.predict_highlights = lambda events, _audio, _stats: [crossing] if len(events) >= 60 else []
                early = SimpleNamespace(committed=[], start=lambda *_: None, discard=lambda: None, finish=lambda: None)
                mode = SimpleNamespace(input_args=highlight_media._D3D11Decode().input_args, indexed_review=True)
                hud = folder / "hud"
                hud.mkdir()
                batches = owner.batches(str(source), str(hud), 60, 102, mode,
                                        ["-q:v", "3", "-threads", "1"], early_reads=early)
                try:
                    bank = owner.clip_samples
                    for start in (0, 60):
                        frames = next(batches)
                        expected = clip_samples._candidate_ticks(bank.track_index, crossing, 0, start)
                        self.assertEqual(set(bank.offsets), set(expected))
                        for second, _frame in enumerate(frames, start):
                            state = "combat"
                            bank.observe(second, state)
                            early.committed.append({"timestamp": second, "state": state})
                    self.assertEqual(list(batches), [])
                    self.assertEqual(set(bank.offsets), set(clip_samples._candidate_ticks(bank.track_index, crossing)))
                    cpu = SimpleNamespace(input_args=(), sample_filter=lambda clock: clock)
                    with patch.object(clip_samples, "decode_options", return_value=cpu):
                        self.assertGreater(bank.prime(source, [crossing, late_audio]), 0)
                        for event, reference in zip((crossing, late_audio), map(Path, refs)):
                            grid, poster = folder / "grid.jpg", folder / "poster.jpg"
                            self.assertTrue(bank.render(source, reference, event["timestamp_seconds"], 11, grid, poster))
                            self.assertEqual(grid.read_bytes(), reference.with_name(reference.stem + "_sprite.jpg").read_bytes())
                            self.assertEqual(poster.read_bytes(), reference.with_name(reference.stem + "_thumb.jpg").read_bytes())
                finally:
                    batches.close()
                    owner.close()
