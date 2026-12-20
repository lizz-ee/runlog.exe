"""Offline checks for resumable Marathon highlight analysis."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import numpy as np

from app.alpha import hud_detector
from app import highlight_media
from app.alpha.audio_analyzer import AudioAnalyzer
from app.processing_control import processing_work


class HighlightAnalysisTests(unittest.TestCase):
    def test_highlight_scans_load_pixel_calibration_without_decoding_unused_templates(self):
        with patch("app.alpha.templates.TemplateEngine._load_templates") as load:
            detector = hud_detector.HUDDetector()
            load.assert_not_called()
        self.assertTrue(detector.engine._calibration)

    def test_frame_ocr_resumes_at_next_sample_after_two_match_transitions(self):
        frames = [f"frame_{index}.jpg" for index in range(5)]
        detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
        detector._frame_batches = Mock(return_value=[(0, frames[:2]), (2, frames[2:])])
        match = threading.Event()
        parked = threading.Event()
        release = threading.Event()
        calls = []

        def checkpoint():
            if match.is_set():
                parked.set()
                if not release.wait(5):
                    raise AssertionError("test did not end the simulated match")
                parked.clear()
                release.clear()

        def inspect(path):
            calls.append(path)
            if len(calls) in (1, 3):
                match.set()
            return {"state": "idle"}

        def scan(path):
            with processing_work(checkpoint, match.is_set):
                return detector.scan_video(str(path), fps=2)

        detector.analyze_frame = inspect
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(1) as pool:
            future = pool.submit(scan, Path(directory) / "archive.mp4")
            try:
                for count in (1, 3):
                    self.assertTrue(parked.wait(5))
                    self.assertEqual(calls, frames[:count])
                    self.assertFalse(future.done())
                    parked.clear()
                    match.clear()
                    release.set()
                self.assertEqual([event["timestamp"] for event in future.result(5)],
                                 [0, 0.5, 1, 1.5, 2])
            finally:
                match.clear()
                release.set()
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(calls, frames)

    def test_unavailable_hardware_discards_partial_samples_and_retries_current_batch(self):
        detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
        attempted = []
        read = []
        previous_folder = None

        def decode(command, **kwargs):
            start = int(command[command.index("-start_number") + 1])
            folder = Path(command[-1]).parent
            gpu = "-hwaccel" in command
            attempted.append((start, gpu))
            if gpu and start == 3:
                (folder/"frame_9999.jpg").write_bytes(b"partial")
                return subprocess.CompletedProcess(command, 1, b"", b"device lost")
            self.assertFalse((folder/"frame_9999.jpg").exists())
            for index in range(start, min(start + 2, 6)):
                (folder/f"frame_{index:04d}.jpg").write_bytes(bytes([index]))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        def inspect(path):
            nonlocal previous_folder
            frame = Path(path)
            if previous_folder is not None and previous_folder != frame.parent:
                self.assertFalse(previous_folder.exists(), "Completed batch remained on disk")
            previous_folder = frame.parent
            read.append(frame.read_bytes())
            return {"state": "idle"}

        detector.analyze_frame = inspect
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(hud_detector, "_can_batch_frames", return_value=True), \
             patch.object(hud_detector, "_BATCH_SECONDS", 2), \
             patch.object(hud_detector, "decode_options", return_value=highlight_media._D3D11Decode()), \
             patch.object(hud_detector, "run_media", side_effect=decode):
            events = detector.scan_video(str(Path(directory)/"run.mp4"))
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(attempted, [(1, True), (3, True), (3, False), (5, False)])
        self.assertEqual(read, [bytes([i]) for i in range(1, 6)])
        self.assertEqual([e["timestamp"] for e in events], list(range(5)))

    def test_decode_options_require_supported_stream_active_guard_and_setting(self):
        valid = {"codec_name":"hevc","pix_fmt":"yuv420p","color_range":"tv"}
        with patch.object(highlight_media.os, "name", "nt"), \
             patch.object(highlight_media, "sampling_info") as probe, \
             patch("app.decode_adapter.preferred_decode_adapter", return_value=None), \
             patch("app.api.settings_api.get_config_value", return_value=True) as setting:
            self.assertIsNone(highlight_media.decode_options("x"))
            probe.assert_not_called()
            with processing_work(lambda: None, lambda: False):
                setting.return_value = False
                self.assertIsNone(highlight_media.decode_options("x"))
                probe.assert_not_called()
                setting.return_value = True
                probe.return_value = {"streams":[valid]}
                clock = "fps=1,trim=start_pts=60,setpts=PTS-STARTPTS"
                for profile, expected in (
                    ("balanced", f"{clock},hwdownload,format=nv12,format=yuv420p"),
                    ("low", f"hwdownload,format=nv12,{clock},format=yuv420p"),
                ):
                    with self.subTest(profile=profile):
                        setting.side_effect = {"hardware_acceleration": True, "resource_mode": profile}.get
                        self.assertEqual(highlight_media.decode_options("x").sample_filter(clock), expected)
                for changes in ({"pix_fmt":"yuv420p10le"}, {"color_range":"pc"},
                                {"field_order":"tt"}, {"codec_name":"vp9"}, {"color_transfer":"linear"},
                                {"color_space":"bt2020nc"}, {"color_primaries":"bt2020"},
                                {"disposition":{"attached_pic":1}},
                                {"side_data_list":[{"side_data_type":"Display Matrix"}]}):
                    with self.subTest(changes=changes):
                        probe.return_value = {"streams":[dict(valid, **changes)]}
                        self.assertIsNone(highlight_media.decode_options("x"))
                probe.return_value = {"streams":[valid,valid]}
                self.assertIsNone(highlight_media.decode_options("x"))

    def test_nominal_hardware_success_cannot_drop_a_batch_or_shift_timestamps(self):
        detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
        for partial in ([], [1], [1, 3]):
            with self.subTest(partial=partial), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)/"frames"
                def generate(command, **kwargs):
                    folder = Path(command[-1]).parent
                    start = int(command[command.index("-start_number")+1])
                    gpu = "-hwaccel" in command
                    if start == 1:
                        if not gpu:
                            self.assertFalse(list(folder.glob("*.jpg")))
                        ids = partial if gpu else [1, 2]
                    else:
                        self.assertFalse(gpu, "Decoder retried a failed accelerator on later batches")
                        ids = [3, 4] if start == 3 else []
                    for index in ids:
                        (folder/f"frame_{index:04d}.jpg").write_bytes(bytes([index]))
                    return subprocess.CompletedProcess(command, 0, b"", b"")
                with patch.object(hud_detector, "_can_batch_frames", return_value=True), \
                     patch.object(hud_detector, "_BATCH_SECONDS", 2), \
                     patch.object(hud_detector, "decode_options", return_value=highlight_media._D3D11Decode()), \
                     patch.object(hud_detector, "_expected_sample_count", return_value=3), \
                     patch.object(hud_detector, "run_media", side_effect=generate):
                    frames = detector.extract_frames(str(Path(directory)/"video.mp4"), output_dir=str(output))
                self.assertEqual([Path(frame).name for frame in frames], [f"frame_{i:04d}.jpg" for i in range(1,5)])

    def test_one_missing_hardware_sample_at_eof_retries_only_the_last_batch(self):
        # 4.5 seconds at 1 Hz rounds to five samples. A rounded decimal
        # duration below that boundary must not override the exact track clock.
        metadata = {"streams":[{"start_time":"0", "duration_ts":45, "time_base":"1/10",
                                 "duration":"4.499999"}], "format":{"start_time":"0","duration":"8.0"}}
        with patch.object(hud_detector, "sampling_info", return_value=metadata):
            self.assertEqual(hud_detector._expected_sample_count("x", 1), 5)
        attempts = []
        def decode(command, **kwargs):
            gpu = "-hwaccel" in command
            start = int(command[command.index("-start_number")+1])
            attempts.append((start, gpu))
            bound = 5 if gpu else 6
            for index in range(start, min(start+3, bound)):
                (Path(command[-1]).parent/f"frame_{index:04d}.jpg").write_bytes(bytes([index]))
            return subprocess.CompletedProcess(command, 0, b"", b"")
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(hud_detector, "_can_batch_frames", return_value=True), \
             patch.object(hud_detector, "_BATCH_SECONDS", 3), \
             patch.object(hud_detector, "decode_options", return_value=highlight_media._D3D11Decode()), \
             patch.object(hud_detector, "sampling_info", return_value=metadata), \
             patch.object(hud_detector, "run_media", side_effect=decode):
            detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
            frames = detector.extract_frames("x", output_dir=directory)
            self.assertEqual([Path(f).read_bytes() for f in frames], [bytes([i]) for i in range(1,6)])
        self.assertEqual(attempts, [(1, True), (4, True), (4, True), (4, False)])

    def test_rms_batches_match_previous_whole_array_with_partial_last_window(self):
        analyzer = AudioAnalyzer(sample_rate=1000)
        signal = np.random.default_rng(7).normal(size=33567).astype(np.float32)
        expected = np.sqrt(np.mean(signal[:33000].reshape(33, 1000) ** 2, axis=1))
        checkpoint = Mock()
        with processing_work(checkpoint):
            actual = analyzer.compute_rms(signal)
        np.testing.assert_array_equal(actual, expected)
        self.assertGreater(checkpoint.call_count, 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_seek_inside_a_gap_keeps_the_following_minute_on_the_display_clock(self):
        detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "gap.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-filter_threads", "1", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=9:duration=125.77",
                "-vf", "select='not(between(t,54.5,62))'", "-fps_mode", "vfr",
                "-c:v", "libx264", "-g", "55", "-bf", "3", "-threads", "1", str(video),
            ], check=True, capture_output=True, timeout=20)
            batch = detector.extract_frames(str(video), 1, str(root / "batch"))
            with patch.object(hud_detector, "_can_batch_frames", return_value=False):
                continuous = detector.extract_frames(str(video), 1, str(root / "continuous"))
            self.assertEqual(len(continuous), 126)
            self.assertEqual([Path(f).read_bytes() for f in batch], [Path(f).read_bytes() for f in continuous])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_seek_batches_match_continuous_samples_through_vfr_gaps_and_partial_tail(self):
        detector = hud_detector.HUDDetector.__new__(hud_detector.HUDDetector)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "archive.mp4"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-filter_threads", "1", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=13",
                "-t", "7.3", "-vf", "select='not(between(t,2.4,4.3))'",
                "-fps_mode", "vfr", "-c:v", "libx264", "-g", "15", "-threads", "1", str(video),
            ], check=True, capture_output=True, timeout=20)
            with patch.object(hud_detector, "_BATCH_SECONDS", 2):
                self.assertTrue(hud_detector._can_batch_frames(str(video)))
                for fps in (1, 2, 3):
                    with self.subTest(fps=fps):
                        frames = detector.extract_frames(str(video), fps, str(root / f"batch{fps}"))
                        with patch.object(hud_detector, "_can_batch_frames", return_value=False):
                            continuous = detector.extract_frames(str(video), fps, str(root / f"single{fps}"))
                        self.assertGreater(len(frames), fps * 6)
                        self.assertEqual([Path(s).read_bytes() for s in frames],
                                         [Path(s).read_bytes() for s in continuous])


if __name__ == "__main__":
    unittest.main()
