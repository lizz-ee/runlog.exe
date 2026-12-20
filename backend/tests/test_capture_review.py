"""Capture integration checks use fake recorders and disposable evidence folders."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pydantic import ValidationError

from app.capture import AutoCapture
from app import game_profiles


class CaptureIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.recorder = Mock(is_running=True, recording=False)
        with patch("app.capture.RustRecorder", return_value=self.recorder), patch("app.capture.AudioSidecarRecorder"):
            self.engine = AutoCapture(str(self.root / "recordings"), str(self.root / "clips"))
        self.engine._broadcast_status = Mock()

    def tearDown(self):
        self.directory.cleanup()

    def start_stats(self):
        def config(key):
            return {"capture_mode": "stats", "audio_capture": True}.get(key)

        session_module = SimpleNamespace(get_or_create_session=lambda: 7)
        with patch("app.api.settings_api.get_config_value", side_effect=config), patch.dict(sys.modules, {"app.main": session_module}):
            self.engine._start_recording()
        return Path(self.engine._recording_path)

    def test_stats_capture_never_starts_video_or_audio(self):
        manifest = self.start_stats()
        self.assertTrue(self.engine._recording)
        self.assertTrue(manifest.name.endswith(".stats.json"))
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(metadata["state"], "capturing")
        self.assertEqual(metadata["session_id"], 7)
        self.recorder.start_recording.assert_not_called()
        self.engine._audio.start.assert_not_called()
        self.recorder.set_stats_active.assert_called_with(True)
        self.assertEqual(list(self.root.rglob("*.mp4")), [])

    def test_stats_stop_finalizes_manifest_and_releases_prior_video_jobs(self):
        manifest = self.start_stats()
        self.engine._recording_start = time.time() - 90
        self.engine._p2_held = [("older-run.mp4", 12)]
        self.engine._submit_phase2 = Mock()
        self.engine._stop_recording()
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(metadata["state"], "complete")
        self.assertGreaterEqual(metadata["duration_seconds"], 90)
        self.assertFalse(self.engine._recording)
        self.assertIsNone(self.engine._recording_path)
        self.assertEqual(self.engine._process_queue.get_nowait(), str(manifest))
        self.assertEqual(self.engine._p2_held, [])
        self.engine._submit_phase2.assert_called_once_with("older-run.mp4", 12)

    def test_failed_video_stop_releases_older_highlights_if_auto_processing_is_enabled(self):
        engine = self.engine
        engine._audio.stop.return_value = None
        self.recorder.stop_recording.return_value = {"frames": 0, "duration": 5, "finalized": False}
        rejected = self.root / "rejected.mp4"
        rejected.touch()
        held = [("older-run.mp4", 12)]
        for source in (None, str(self.root / "missing.mp4"), str(rejected)):
            for enabled in (True, False):
                with self.subTest(source=source, enabled=enabled), patch.object(engine, "_submit_phase2") as submit, \
                        patch.object(engine, "_queue_stopped_screenshots"):
                    engine._recording = True
                    engine._recording_start = time.time() - 5
                    engine._recording_path = source
                    engine._auto_p2 = enabled
                    engine._p2_held = held.copy()
                    engine._stop_recording()
                    self.assertFalse(engine._recording)
                    if enabled:
                        submit.assert_called_once_with(*held[0])
                        self.assertEqual(engine._p2_held, [])
                    else:
                        submit.assert_not_called()
                        self.assertEqual(engine._p2_held, held)

    def test_interrupted_stats_capture_resumes_from_its_evidence_directory(self):
        manifest = self.start_stats()
        self.engine._recording = False
        self.engine._resume_unprocessed()
        self.assertEqual(self.engine._process_queue.get_nowait(), str(manifest))
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(metadata["state"], "complete")
        self.assertTrue(metadata["interrupted"])
        self.assertEqual(self.engine.resumed_count, 1)

    def test_successful_stats_processing_marks_manifest_without_phase_two(self):
        manifest = self.start_stats()
        self.engine._stop_recording()
        self.engine._submit_phase2 = Mock()
        result = {"status": "success", "run_id": 42, "analysis": {}, "clips": []}
        with patch("app.video_processor.process_stats_capture", return_value=result):
            self.engine._process_phase1(str(manifest))
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["run_id"], 42)
        self.assertEqual(self.engine._last_process_result, result)
        self.assertEqual(self.engine._processing_items, [])
        self.engine._submit_phase2.assert_not_called()

    def test_failed_stats_processing_keeps_retryable_evidence(self):
        manifest = self.start_stats()
        self.engine._stop_recording()
        with patch("app.video_processor.process_stats_capture", side_effect=RuntimeError("synthetic OCR failure")):
            self.engine._process_phase1(str(manifest))
        self.assertTrue(manifest.is_file())
        self.assertEqual(self.engine._processing_items[0]["status"], "error")
        self.assertIn("synthetic OCR failure", self.engine._processing_items[0]["detail"])


class ProfileIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.paths = patch("app.game_profiles._override_path", side_effect=lambda game_id: self.root / f"{game_id}.json")
        self.paths.start()
        self.cache = patch("app.game_profiles._cache", {})
        self.cache.start()

    def tearDown(self):
        self.cache.stop()
        self.paths.stop()
        self.directory.cleanup()

    def test_profile_import_and_rollback_preserve_previous_valid_revision(self):
        first = game_profiles.get_game_profile()
        first["version"] = "review-first"
        game_profiles.install_game_profile(first)
        second = deepcopy(first)
        second["version"] = "review-second"
        game_profiles.install_game_profile(second)
        self.assertEqual(game_profiles.get_game_profile()["version"], "review-second")
        self.assertEqual(game_profiles.rollback_game_profile()["version"], "review-first")
        self.assertFalse((self.root / "marathon.tmp").exists())

    def test_invalid_region_cannot_replace_valid_profile(self):
        profile = game_profiles.get_game_profile()
        invalid = deepcopy(profile)
        invalid["regions"]["lobby"] = [0.8, 0.1, 0.2, 0.9]
        with self.assertRaises(ValidationError):
            game_profiles.install_game_profile(invalid)
        self.assertEqual(game_profiles.get_game_profile(), profile)
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
