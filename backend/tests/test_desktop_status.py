import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from app.api import capture_api
from app.capture import AutoCapture


class DesktopStatusTests(unittest.TestCase):
    def test_quiet_engine_does_not_read_settings(self):
        with patch.object(capture_api, "_engine", None), patch(
            "app.api.settings_api.get_config_value", side_effect=AssertionError("unexpected disk access")
        ):
            status = json.loads(capture_api.desktop_status().body)
        self.assertFalse(status["recording"])
        self.assertFalse(status["window_found"])
        self.assertEqual(status["processing_items"], [])

    def test_desktop_gets_hud_transitions_without_scorecards_or_previews(self):
        with TemporaryDirectory() as directory:
            capture = AutoCapture(str(Path(directory) / "recordings"), str(Path(directory) / "clips"))
            capture._processing_items = [
                {"file": "run_earlier.mp4", "status": "cutting_clips", "run_id": 3,
                 "thumbnail": "large private preview"}
            ]
            capture._last_process_result = {"analysis": {"summary": "retained scorecard"}}
            capture._running = True
            capture._recorder.window_name = "Marathon"
            capture._recording_start = time.time() - 30
            with patch.object(capture_api, "_engine", capture), patch(
                "app.capture.get_game_profile", side_effect=AssertionError("HUD read profile from disk")
            ):
                for kind, recording, problem, expected_health in [
                    ("stats", True, None, "healthy"),
                    ("video", True, "lost connection", "recovering"),
                    ("video", False, None, "idle"),
                ]:
                    with self.subTest(expected_health=expected_health):
                        capture._capture_kind = kind
                        capture._recording = recording
                        capture._recorder.recording_interrupted_reason = problem
                        status = json.loads(capture_api.desktop_status().body)
                        self.assertEqual(status["recording_health"], expected_health)
                        self.assertEqual(status["tracking_mode"], kind)
                        self.assertEqual(status["recording"], recording)
                        self.assertTrue(status["window_found"])
                        self.assertEqual(status["processing_items"], [{"file": "run_earlier.mp4", "status": "cutting_clips"}])
                        self.assertNotIn("last_result", status)
            full = capture.get_status()
            self.assertEqual(full["last_result"], capture._last_process_result)
            self.assertEqual(full["processing_items"][0]["thumbnail"], "large private preview")
