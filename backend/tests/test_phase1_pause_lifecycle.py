"""Exercise a saved-evidence job that is already inside the P1 worker."""

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from app.api import capture_api
from app.capture import AutoCapture
from app.phase1_control import checkpoint


class Phase1PauseLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.engine = AutoCapture(str(root / "recordings"), str(root / "clips"))
        self.engine._running = True
        self.engine._game_process_running = False
        folder = Path(self.engine.clips_dir) / "run_20260718_123456"
        folder.mkdir()
        self.source = folder / (folder.name + ".mp4")
        self.source.touch()
        self.marker = Path(str(self.source) + ".reprocess")
        self.marker.write_text('{"run_id": 42}', encoding="utf-8")
        self.engine._add_processing_item(str(self.source), 0, skip_thumbnail=True)

        self.first_read = threading.Event()
        self.next_read = threading.Event()
        self.parked = threading.Event()
        self.reads = []
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.release_worker)

    def release_worker(self):
        self.engine._processing_guard_mode = "off"
        self.next_read.set()
        self.engine._notify_p1_workers()

    def processing_items(self):
        return self.engine.get_status()["processing_items"]

    def start_worker(self):
        def observe_status():
            if any(item.get("paused_for_gameplay") for item in self.processing_items()):
                self.parked.set()

        def read_saved_evidence(_source, run_id, on_phase):
            on_phase("analyzing_stats", "reading scorecard")
            self.reads.append("first row")
            self.first_read.set()
            if not self.next_read.wait(5):
                raise AssertionError("test did not release the first row")
            checkpoint()
            self.reads.append("second row")
            return {"status": "success", "run_id": run_id}

        self.engine._broadcast_status = observe_status
        stub = patch("app.video_processor.process_saved_evidence", side_effect=read_saved_evidence)
        self.reader = stub.start()
        self.addCleanup(stub.stop)
        self.future = self.pool.submit(self.engine._run_queued_phase1, str(self.source))
        self.assertTrue(self.first_read.wait(5))

    def start_and_pause(self, *, whole_game=False):
        self.start_worker()
        self.engine._capture_kind = "stats"
        self.engine._recording = True
        if whole_game:
            self.engine._game_process_running = True
            self.engine.set_processing_guard_mode("game")
        else:
            self.engine._notify_p1_workers()
        self.wait_for_pause()

    def wait_for_pause(self):
        self.next_read.set()
        self.assertTrue(self.parked.wait(5))
        self.assertEqual(self.reads, ["first row"])
        self.assertEqual(self.processing_items()[0]["status"], "analyzing_stats")
        self.assertIn(os.path.normcase(str(self.source)), self.engine._p1_processing)
        self.assertTrue(self.marker.exists())

    def assert_resumed_once(self):
        self.future.result(timeout=5)
        self.reader.assert_called_once()
        self.assertEqual(self.reads, ["first row", "second row"])
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.engine._p1_processing)
        self.assertEqual(self.processing_items(), [])
        self.assertTrue(self.engine._process_queue.empty())

    def test_turning_guard_off_mid_match_resumes_the_admitted_job(self):
        self.start_and_pause()
        self.engine._auto_p1 = False
        self.engine.set_processing_guard_mode("off")
        self.assert_resumed_once()

    def test_full_game_guard_resumes_only_when_marathon_closes(self):
        self.start_and_pause(whole_game=True)
        self.engine._stop_recording()
        self.assertTrue(self.processing_items()[0]["paused_for_gameplay"])
        self.assertTrue(self.engine._processing_gate_active("p1"))
        with patch("app.wasapi_loopback.find_process_id", return_value=None):
            self.engine._refresh_game_process_state()
        self.assert_resumed_once()

    def test_finishing_stats_capture_resumes_work_even_with_game_open(self):
        self.start_and_pause()
        self.engine._game_process_running = True
        self.engine._stop_recording()
        self.assert_resumed_once()

    def test_slow_encoder_start_parks_job_and_failed_start_releases_it(self):
        self.start_worker()
        entering = threading.Event()
        fail_start = threading.Event()

        def encoder_start():
            entering.set()
            fail_start.wait(5)
            raise OSError("encoder unavailable")

        with patch.object(self.engine, "_start_recording_locked", side_effect=encoder_start), ThreadPoolExecutor(1) as control:
            startup = control.submit(self.engine._start_recording)
            try:
                self.assertTrue(entering.wait(5))
                self.assertFalse(self.engine._recording)
                self.wait_for_pause()
            finally:
                fail_start.set()
            with self.assertRaisesRegex(OSError, "encoder unavailable"):
                startup.result(timeout=5)
        self.assert_resumed_once()

    def test_stop_unwinds_parked_job_and_keeps_reprocessing_request(self):
        self.start_and_pause(whole_game=True)
        self.engine._resume_unprocessed()
        self.assertTrue(self.engine._process_queue.empty())
        self.assertEqual(len(self.processing_items()), 1)
        self.engine.stop()
        self.future.result(timeout=5)
        self.assertEqual(self.reads, ["first row"])
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.engine._p1_processing)
        self.assertFalse(any(item["status"] == "error" for item in self.processing_items()))
        self.engine._running = True
        self.engine.set_processing_guard_mode("off")
        self.engine._resume_unprocessed()
        self.assertEqual(len(self.processing_items()), 1)
        self.engine._run_queued_phase1(self.engine._process_queue.get_nowait())
        self.assertEqual(self.reader.call_count, 2)
        self.assertEqual(self.reads, ["first row", "first row", "second row"])
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.engine._process_queue.empty())

    def test_startup_scans_pending_stats_only_manifest_exactly_once(self):
        self.marker.unlink()
        stats = self.source.with_suffix(".stats.json")
        stats.write_text('{"state": "complete"}', encoding="utf-8")
        self.engine._resume_unprocessed()
        self.engine._resume_unprocessed()
        self.assertEqual(self.engine._process_queue.get_nowait(), str(stats))
        self.assertTrue(self.engine._process_queue.empty())
        self.assertEqual(sum(item["file"] == stats.name for item in self.processing_items()), 1)

    def test_failure_row_does_not_hide_a_recovery_request_or_duplicate_its_row(self):
        self.engine._update_processing_item(str(self.source), "error", p1_failed=True)
        self.engine._resume_unprocessed()
        self.assertEqual(self.engine._process_queue.get_nowait(), str(self.source))
        self.assertTrue(self.engine._process_queue.empty())
        self.assertEqual(len(self.processing_items()), 1)
        self.assertFalse(self.processing_items()[0]["p1_failed"])

    def test_parked_owner_blocks_retry_and_deletion_of_shared_folder(self):
        self.start_and_pause()
        self.assertFalse(self.engine.retry_processing(self.source.name))
        with patch.object(capture_api, "_engine", self.engine), patch.object(capture_api, "CLIPS_DIR", self.engine.clips_dir):
            with self.assertRaises(HTTPException) as raised:
                capture_api.delete_recording(capture_api.RecordingAction(filename=self.source.with_suffix(".stats.json").name))
        self.assertEqual(raised.exception.status_code, 409)
        self.assertTrue(self.source.exists())
        self.engine.set_processing_guard_mode("off")
        self.assert_resumed_once()

    def test_dismissing_parked_job_stops_it_before_the_next_read(self):
        self.start_and_pause()
        self.engine.dismiss_item(self.source.name)
        self.future.result(timeout=5)
        self.assertEqual(self.reads, ["first row"])
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.source.exists())
        self.assertEqual(self.processing_items(), [])
        self.assertFalse(self.engine._p1_processing)
        screenshots = self.source.parent / "screenshots"
        screenshots.mkdir()
        (screenshots / "stats_1.jpg").touch()
        self.engine.queue_reprocess(str(self.source), 42)
        self.engine.set_processing_guard_mode("off")
        self.engine._run_queued_phase1(self.engine._process_queue.get_nowait())
        self.assertEqual(self.reads, ["first row", "first row", "second row"])
        self.assertFalse(self.marker.exists())
        self.assertFalse(Path(str(self.source) + ".dismissed").exists())
