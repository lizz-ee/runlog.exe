"""Completed captures can re-read their screenshots after video removal."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from pydantic import ValidationError

from app.api import capture_api
from app.api.runs import reprocess_run
from app.capture import AutoCapture


class ReprocessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.engine = AutoCapture(str(self.root / "recordings"), str(self.root / "clips"))
        self.engine._running = True
        self.engine._broadcast_status = Mock()
        self.source = self.root / "clips/run_20260101_000000/run_20260101_000000.mp4"
        screenshots = self.source.parent / "screenshots"
        screenshots.mkdir(parents=True)
        Image.new("RGB", (40, 40)).save(screenshots / "stats_1.jpg")

    def tearDown(self):
        self.directory.cleanup()

    def test_deleted_video_can_queue_and_complete_evidence_reprocessing(self):
        self.assertFalse(self.source.exists())
        self.engine.queue_reprocess(str(self.source), 7)
        self.assertEqual(self.engine._process_queue.get_nowait(), str(self.source))
        marker = Path(str(self.source) + ".reprocess")
        self.assertEqual(json.loads(marker.read_text())["run_id"], 7)
        result = {"status": "success", "run_id": 7, "analysis": {}, "clips": []}
        with patch("app.video_processor.process_saved_evidence", return_value=result) as processor:
            self.engine._process_phase1(str(self.source))
        processor.assert_called_once()
        self.assertFalse(marker.exists())
        self.assertEqual(self.engine._processing_items, [])
        self.assertEqual(self.engine._last_process_result["run_id"], 7)

    def test_failed_reprocess_of_deleted_video_keeps_retry_marker(self):
        self.engine.queue_reprocess(str(self.source), 7)
        self.engine._process_queue.get_nowait()
        with patch("app.video_processor.process_saved_evidence", side_effect=RuntimeError("retry")):
            self.engine._process_phase1(str(self.source))
        self.assertTrue(Path(str(self.source) + ".reprocess").is_file())
        self.assertTrue(self.engine.retry_processing(self.source.name))
        self.assertEqual(self.engine._process_queue.get_nowait(), str(self.source))

    def test_api_uses_stored_capture_identity(self):
        db = SimpleNamespace(get=Mock(return_value=SimpleNamespace(capture_source=str(self.source), recording_path=None)))
        with patch.object(capture_api, "_engine", self.engine):
            self.assertEqual(reprocess_run(7, db), {"status": "queued", "run_id": 7})
        with self.assertRaises(ValueError):
            self.engine.queue_reprocess(str(self.source), 7)

    def test_capture_actions_cannot_supply_a_path(self):
        for name in ("../run.mp4", r"C:\other\run.mp4", r"..\run.mp4"):
            with self.assertRaises(ValidationError):
                capture_api.RecordingAction(filename=name)


if __name__ == "__main__":
    unittest.main()
