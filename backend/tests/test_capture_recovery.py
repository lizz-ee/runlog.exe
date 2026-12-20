"""Capture recovery contracts use fake recorder acknowledgements and tiny files.

These checks never start a recorder, audio capture, worker, decoder, or model.
The fake MP4 bytes stand for a file finalized by the recorder acknowledgement;
container validity belongs to the media integration tests.
"""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.capture import AutoCapture


class FakeRecorder:
    """Only the synchronous recorder contract used by capture transitions."""

    def __init__(self):
        self.is_running = True
        self.recording = False
        self.recording_path = None
        self.recording_started_at = 100.0
        self.recording_geometry = {
            "width": 1920, "height": 1080, "output_width": 1280, "output_height": 720,
        }
        self.next_started_at = 100.0
        self.next_geometry = dict(self.recording_geometry)
        self.start_succeeds = True
        self.last_error = None
        self.recording_interrupted_reason = None
        self.recording_interrupted_recoverable = False
        self._direct_proc = None
        self.fps_restart_pending = False
        self.starts = []
        self.stop_timeouts = []
        self.commands = []
        self.stats_states = []
        self.ocr_fast_states = []
        self.detection_states = []
        self.stop_result = {
            "duration": 20.0, "frames": 600, "captured_frames": 600,
            "fps": 30.0, "finalized": True,
        }

    def start_recording(self, path, **options):
        self.starts.append((str(path), dict(options)))
        if not self.start_succeeds:
            return False
        self.recording = True
        self.recording_path = str(path)
        self.recording_started_at = self.next_started_at
        self.recording_geometry = dict(self.next_geometry)
        Path(path).write_bytes(b"recorder-finalized test bytes")
        return True

    def stop_recording(self, timeout=20):
        self.stop_timeouts.append(timeout)
        self.recording = False
        return deepcopy(self.stop_result)

    def _send_command(self, command):
        self.commands.append(dict(command))
        return True

    def set_stats_active(self, active):
        self.stats_states.append(active)

    def set_ocr_fast(self, active):
        self.ocr_fast_states.append(active)

    def set_detection_state(self, state):
        self.detection_states.append(state)


class CaptureRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.recorder = FakeRecorder()
        self.audio = SimpleNamespace(
            active=False, error=None,
            status=SimpleNamespace(active=False, path=None, error=None),
            start=Mock(return_value=True), stop=Mock(return_value=None),
        )
        settings = {
            "capture_mode": "video", "audio_capture": True, "encoder": "hevc",
            "bitrate": 20, "fps": 30, "resolution": "720p",
        }
        self._patch("app.api.settings_api.get_config_value", side_effect=settings.get)
        self._patch("app.capture.get_game_profile", return_value={"id": "marathon", "version": "test"})
        # A successful start can otherwise enumerate or abort real child processes.
        self.background = self._patch("app.capture.perf.background_inflight_decoders", return_value=0)
        self.abort_uploads = self._patch("app.capture.cli_registry.abort_all", return_value=0)
        session_module = SimpleNamespace(get_or_create_session=lambda: 7)
        module_patch = patch.dict(sys.modules, {"app.main": session_module})
        module_patch.start()
        self.addCleanup(module_patch.stop)
        with patch("app.capture.RustRecorder", return_value=self.recorder), \
             patch("app.capture.AudioSidecarRecorder", return_value=self.audio):
            self.engine = AutoCapture(str(self.root / "recordings"), str(self.root / "clips"))
        self.engine._broadcast_status = Mock()
        # Queueing is verified below; asset generation and worker dispatch stay disabled.
        self.engine._add_processing_item = Mock()
        self.engine._drain_p2_waiting = Mock()
        self.engine._submit_phase2 = Mock()

    def _patch(self, target, **options):
        handle = patch(target, **options)
        result = handle.start()
        self.addCleanup(handle.stop)
        return result

    def start_video(self):
        with patch("app.capture.time.time", return_value=1000.0), \
             patch("app.capture.time.monotonic", return_value=100.0):
            self.engine._start_recording()
        return Path(self.engine._recording_path)

    def interrupt(self, *, recoverable):
        self.recorder.recording_interrupted_reason = "Capture geometry changed"
        self.recorder.recording_interrupted_recoverable = recoverable

    def test_resize_recovery_keeps_one_run_and_global_event_offsets(self):
        canonical = self.start_video()
        original_bytes = canonical.read_bytes()
        started_at = self.engine._capture_started_at
        self.engine._scan_state = "in_run"
        self.engine._endgame_timestamp = 18.5
        self.interrupt(recoverable=True)
        self.recorder.next_started_at = 121.25
        self.recorder.next_geometry = {
            "width": 2560, "height": 1440, "output_width": 1280, "output_height": 720,
        }

        self.engine._recover_recording_segment()

        part = canonical.with_name(canonical.stem + "_part_002.mp4")
        self.assertTrue(self.engine._recording)
        self.assertEqual(self.engine._capture_kind, "video")
        self.assertEqual(self.engine._recording_path, str(canonical))
        self.assertEqual(self.engine._recording_start, 1000.0)
        self.assertEqual(self.engine._recording_monotonic_start, 100.0)
        self.assertEqual(self.engine._capture_started_at, started_at)
        self.assertEqual(self.engine._scan_state, "in_run")
        self.assertEqual(self.engine._endgame_timestamp, 18.5)
        self.assertEqual(self.engine._recording_recoveries, 1)
        self.assertEqual(canonical.read_bytes(), original_bytes)
        self.assertEqual([path for path, _ in self.recorder.starts], [str(canonical), str(part)])
        self.assertEqual(self.recorder.starts[0][1], self.recorder.starts[1][1])
        manifest = json.loads(Path(str(canonical) + ".segments.json").read_text(encoding="utf-8"))
        self.assertFalse(manifest["incomplete"])
        self.assertEqual(manifest["recoveries"], 1)
        self.assertEqual(len(manifest["segments"]), 2)
        first, second = manifest["segments"]
        self.assertEqual((first["path"], first["offset_seconds"], first["duration_seconds"]),
                         (canonical.name, 0.0, 20.0))
        self.assertEqual((second["path"], second["offset_seconds"], second["started_at"]),
                         (part.name, 21.25, 121.25))
        self.assertEqual(second["geometry"]["width"], 2560)

        self.engine._observation_at = 125.0
        with patch("app.capture.detect_kill_feed", return_value=["Player eliminated Runner"]):
            self.engine._scan_kill_feed({})
        event = json.loads(Path(str(canonical) + ".events").read_text(encoding="utf-8"))
        self.assertEqual(event["t"], 25.0)
        self.assertFalse(Path(str(part) + ".events").exists())
        self.audio.start.assert_called_once()
        self.assertEqual(self.audio.start.call_args.kwargs["video_started_at"], 100.0)
        self.audio.stop.assert_not_called()
        self.engine._add_processing_item.assert_not_called()
        self.engine._submit_phase2.assert_not_called()
        self.assertTrue(self.engine._process_queue.empty())

    def test_unrecoverable_resize_falls_back_to_stats_with_original_timeline_and_video(self):
        canonical = self.start_video()
        original_bytes = canonical.read_bytes()
        started_at = self.engine._capture_started_at
        screenshots = canonical.parent / "screenshots"
        evidence = screenshots / "stats_1.jpg"
        evidence.write_bytes(b"retained screenshot evidence")
        self.interrupt(recoverable=False)

        self.engine._recover_recording_segment()

        manifest = canonical.with_suffix(".stats.json")
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertTrue(self.engine._recording)
        self.assertEqual(self.engine._capture_kind, "stats")
        self.assertEqual(self.engine._recording_path, str(manifest))
        self.assertEqual(self.engine._recording_start, 1000.0)
        self.assertEqual(self.engine._recording_monotonic_start, 100.0)
        self.assertEqual(metadata["started_at"], started_at)
        self.assertEqual(metadata["state"], "capturing")
        self.assertEqual(metadata["partial_recording"], canonical.name)
        self.assertIn("Capture geometry changed", metadata["capture_warning"])
        self.assertEqual(metadata["session_id"], 7)
        self.assertEqual(canonical.read_bytes(), original_bytes)
        self.assertEqual(evidence.read_bytes(), b"retained screenshot evidence")
        segments = json.loads(Path(str(canonical) + ".segments.json").read_text(encoding="utf-8"))
        self.assertTrue(segments["incomplete"])
        self.assertEqual(segments["segments"][0]["duration_seconds"], 20.0)
        self.assertEqual(self.recorder.commands, [{"cmd": "stop"}])
        self.assertEqual(self.recorder.stats_states, [True])
        self.assertIsNone(self.recorder.recording_interrupted_reason)
        self.background.assert_called_once()
        self.abort_uploads.assert_called_once()
        self.audio.stop.assert_called_once_with()
        self.assertTrue(self.engine._process_queue.empty())

        with patch("app.capture.time.time", return_value=1060.0):
            self.engine._stop_recording()
        completed = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(completed["state"], "complete")
        self.assertEqual(completed["duration_seconds"], 60.0)
        self.assertEqual(completed["partial_recording"], canonical.name)
        self.engine._add_processing_item.assert_called_once_with(str(manifest), 60.0, skip_thumbnail=True)
        self.assertEqual(self.engine._process_queue.get_nowait(), str(manifest))
        self.assertTrue(self.engine._process_queue.empty())
        self.assertEqual(self.recorder.stop_timeouts, [20])
        self.engine._submit_phase2.assert_not_called()

    def test_failed_segment_restart_uses_stats_instead_of_starting_a_new_logical_run(self):
        canonical = self.start_video()
        self.interrupt(recoverable=True)
        self.recorder.start_succeeds = False
        self.recorder.last_error = "Encoder restart failed"

        self.engine._recover_recording_segment()

        manifest = canonical.with_suffix(".stats.json")
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(self.engine._capture_kind, "stats")
        self.assertEqual(self.engine._recording_start, 1000.0)
        self.assertEqual(self.engine._recording_monotonic_start, 100.0)
        self.assertEqual(self.engine._recording_recoveries, 0)
        self.assertEqual(metadata["partial_recording"], canonical.name)
        self.assertEqual(len(self.recorder.starts), 2)
        self.assertEqual(len(list((self.root / "clips").iterdir())), 1)
        self.assertTrue(canonical.exists())
        self.assertTrue(self.engine._process_queue.empty())

    def test_initial_encoder_failure_preserves_a_stats_capture_without_audio(self):
        self.recorder.start_succeeds = False
        self.recorder.last_error = "Media Foundation encoder unavailable"

        manifest = self.start_video()

        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertTrue(self.engine._recording)
        self.assertEqual(self.engine._capture_kind, "stats")
        self.assertTrue(manifest.name.endswith(".stats.json"))
        self.assertTrue((manifest.parent / "screenshots").is_dir())
        self.assertEqual(metadata["state"], "capturing")
        self.assertEqual(metadata["capture_mode"], "stats")
        self.assertEqual(metadata["capture_warning"], "Media Foundation encoder unavailable")
        self.assertNotIn("partial_recording", metadata)
        self.assertEqual(self.recorder.stats_states, [True])
        self.assertEqual(self.engine._recording_segments, [])
        self.assertIsNone(self.engine._recording_failure_latched)
        self.assertEqual(list(self.root.rglob("*.mp4")), [])
        self.audio.start.assert_not_called()
        self.audio.stop.assert_not_called()
        self.background.assert_called_once_with(os.getpid(), exclude_pids=set())
        self.abort_uploads.assert_called_once_with()

    def test_stats_only_match_protects_game_and_excludes_active_capture_encoder(self):
        with patch("app.api.settings_api.get_config_value", side_effect={"capture_mode": "stats"}.get):
            self.recorder._direct_proc = SimpleNamespace(pid=1234)
            self.start_video()
        self.assertEqual(self.recorder.starts, [])
        self.assertTrue(self.engine._recording)
        self.background.assert_called_once_with(os.getpid(), exclude_pids={1234})
        self.abort_uploads.assert_called_once_with()

    def test_match_start_respects_disabled_processing_guard(self):
        self.engine._processing_guard_mode = "off"
        self.start_video()
        self.background.assert_not_called()
        self.abort_uploads.assert_not_called()

    def test_short_finalized_video_under_one_megabyte_is_queued_at_stop(self):
        canonical = self.start_video()
        self.recorder.stop_result = {
            "duration": 2.0, "frames": 60, "captured_frames": 60,
            "fps": 30.0, "finalized": True,
        }
        self.assertLess(canonical.stat().st_size, 1024 * 1024)

        with patch("app.capture.time.time", return_value=1002.0):
            self.engine._stop_recording()

        self.assertFalse(self.engine._recording)
        self.assertIsNone(self.engine._recording_path)
        self.assertIsNone(self.engine._capture_health_error)
        self.assertTrue(canonical.is_file())
        self.assertTrue(Path(str(canonical) + ".encoded").exists())
        self.assertFalse(Path(str(canonical) + ".capture_failed").exists())
        self.assertFalse(canonical.with_suffix(".stats.json").exists())
        self.engine._add_processing_item.assert_called_once_with(str(canonical), 2.0)
        self.assertEqual(self.engine._process_queue.get_nowait(), str(canonical))
        self.assertTrue(self.engine._process_queue.empty())
        self.assertEqual(self.recorder.stop_timeouts, [20.0])
        self.assertEqual(self.recorder.ocr_fast_states, [False])
        self.assertEqual(self.recorder.detection_states, ["lobby"])
        self.audio.stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
