"""Match transitions while a highlight job owns its queue slot."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from app.api import capture_api
from app.capture import AutoCapture
from app.processing_control import checkpoint


class HighlightLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.engine = AutoCapture(str(root / "rec"), str(root / "clips"))
        self.engine._running = True
        self.engine._game_process_running = False
        folder = Path(self.engine.clips_dir) / "run_pause"
        folder.mkdir()
        self.source = str(folder / "run_pause.mp4")
        Path(self.source).touch()
        Path(self.source + ".p1done").write_text("7")
        self.filename = os.path.basename(self.source)
        self.engine._add_processing_item(self.source, None, skip_thumbnail=True)
        self.engine._update_processing_item(self.source, "cutting_clips", run_id=7)
        self.engine._p2_processing.add((os.path.normcase(self.source), 7))
        self.engine._p2_active = 1
        self.engine._p2_executor = Mock()
        self.started = threading.Event()
        self.allow_cut = threading.Event()
        self.parked = threading.Event()
        self.finished_cuts = []
        self.engine._broadcast_status = self.observe_status
        self.engine._run_phase2 = self.cut
        self.pool = ThreadPoolExecutor(1)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.release)

    def observe_status(self):
        if any(item["paused_phase"] == "p2" for item in self.engine.get_status()["processing_items"]):
            self.parked.set()

    def release(self):
        self.engine._processing_guard_mode = "off"
        self.allow_cut.set()
        self.engine._notify_p1_workers()

    def cut(self, source, run_id):
        self.finished_cuts.append(1)
        self.started.set()
        if not self.allow_cut.wait(5):
            raise AssertionError("missing test match transition")
        checkpoint()
        self.finished_cuts.append(2)

    def park(self):
        future = self.pool.submit(self.engine._process_phase2, self.source, 7)
        self.assertTrue(self.started.wait(5))
        self.engine._starting_capture = True
        self.allow_cut.set()
        self.assertTrue(self.parked.wait(5))
        self.assertEqual(self.finished_cuts, [1])
        self.assertEqual(self.engine._p2_active, 1)
        return future

    def test_full_game_guard_keeps_reservation_until_exit(self):
        future = self.park()
        self.engine._game_process_running = True
        self.engine.set_processing_guard_mode("game")
        self.engine._starting_capture = False
        self.engine._notify_p1_workers()
        row, = self.engine.get_status()["processing_items"]
        self.assertTrue(row["paused_for_gameplay"])
        self.assertEqual(row["status"], "cutting_clips")
        self.assertFalse(self.engine.retry_processing(self.filename))
        with patch.object(capture_api, "_engine", self.engine), patch.object(capture_api, "CLIPS_DIR", self.engine.clips_dir):
            with self.assertRaises(HTTPException) as raised:
                capture_api.delete_recording(capture_api.RecordingAction(filename=self.filename))
            self.assertEqual(raised.exception.status_code, 409)
        with patch("app.wasapi_loopback.find_process_id", return_value=None):
            self.engine._refresh_game_process_state()
        future.result(5)
        self.assertEqual(self.finished_cuts, [1, 2])
        self.assertFalse(self.engine._p2_processing)
        self.engine._p2_executor.submit.assert_not_called()

    def test_disabling_guard_immediately_resumes_current_cut(self):
        future = self.park()
        self.engine.set_processing_guard_mode("off")
        future.result(5)
        self.assertEqual(self.finished_cuts, [1, 2])
        self.assertEqual(self.engine._p2_active, 0)

    def test_stop_requeues_once_for_restart(self):
        future = self.park()
        self.engine.stop()
        future.result(5)
        self.engine._drain_p2_waiting()
        self.assertEqual(self.finished_cuts, [1])
        self.assertEqual(self.engine._p2_waiting, [(self.source, 7)])
        self.assertTrue(Path(self.source + ".p1done").is_file())
        self.engine._p2_executor.submit.assert_not_called()
        self.engine._running = True
        self.engine._starting_capture = False
        self.engine.set_processing_guard_mode("off")
        self.engine._drain_p2_waiting()
        self.engine._p2_executor.submit.assert_called_once_with(
            self.engine._process_phase2, self.source, 7, self.engine._p1_generation)

    def test_dismissal_while_parked_never_requeues(self):
        future = self.park()
        self.engine.dismiss_item(self.filename)
        future.result(5)
        self.assertEqual(self.finished_cuts, [1])
        self.assertFalse(self.engine._p2_waiting)
        self.assertFalse(self.engine._p2_processing)
        self.assertFalse(self.engine.get_status()["processing_items"])
        self.assertTrue(Path(self.source).exists())
        self.assertTrue(Path(self.source + ".dismissed").exists())

    def test_gallery_skips_private_work_directory(self):
        private = Path(self.engine.clips_dir) / ".runlog-highlights-pending"
        private.mkdir()
        (private / "clip_20260328_153802_combat_1.mp4").touch()
        with patch.object(capture_api, "CLIPS_DIR", self.engine.clips_dir), patch.object(
            capture_api, "_clips_cache", {"ts": 0, "data": None}
        ):
            self.assertEqual(capture_api.list_clips().body, b'{"clips":[]}')
