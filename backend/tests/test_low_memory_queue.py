from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.capture import AutoCapture
from app.database import Base
from app.models import Run
from app.processing_control import checkpoint


class LowMemoryQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cap = AutoCapture(str(root / "rec"), str(root / "clips"))
        self.cap._running = True
        self.cap._broadcast_status = lambda: None
        self.database = create_engine("sqlite:///" + (root / "queue.db").as_posix())
        self.addCleanup(self.database.dispose)
        Base.metadata.create_all(self.database)
        sessions = sessionmaker(bind=self.database)
        with sessions() as db:
            db.add_all([Run(id=1), Run(id=2)])
            db.commit()
        local = patch("app.database.SessionLocal", sessions)
        local.start()
        self.addCleanup(local.stop)
        self.paths = [str(root / "one.mp4"), str(root / "two.mp4")]

    def configure(self, mode):
        workers = self.cap._create_processing_pools(2, 2, mode)
        self.addCleanup(self.cap._p1_executor.shutdown)
        if self.cap._p2_executor is not self.cap._p1_executor:
            self.addCleanup(self.cap._p2_executor.shutdown)
        return workers

    def test_low_runs_both_scorecards_before_decoding_the_backlog(self):
        cap = self.cap
        workers = self.configure("low")
        self.assertEqual(workers, 1)
        self.assertIs(cap._p1_executor, cap._p2_executor)
        history = []
        done = threading.Event()

        def stats(path):
            run_id = self.paths.index(path) + 1
            history.append(("stats", run_id))
            cap._submit_phase2(path, run_id)

        def highlights(path, run_id):
            history.append(("highlights", run_id))
            if run_id == 2:
                done.set()

        for path in self.paths:
            cap._process_queue.put(path)
        with patch.object(cap, "_process_phase1_inner", side_effect=stats), \
             patch.object(cap, "_run_phase2", side_effect=highlights):
            cap._dispatcher_thread = threading.Thread(target=cap._dispatcher_loop, args=(workers,), daemon=True)
            cap._dispatcher_thread.start()
            try:
                self.assertTrue(done.wait(8))
            finally:
                cap._running = False
                cap._dispatcher_thread.join(3)
        self.assertEqual(history, [("stats", 1), ("stats", 2), ("highlights", 1), ("highlights", 2)])

    def test_disabled_or_empty_stats_queue_leaves_slot_available(self):
        self.configure("low")
        with self.cap._p2_active_lock:
            self.assertFalse(self.cap._scorecards_first_locked())
            self.cap._process_queue.put(self.paths[0])
            self.assertTrue(self.cap._scorecards_first_locked())
            self.cap._auto_p1 = False
            self.assertFalse(self.cap._scorecards_first_locked())

    def test_balanced_keeps_its_configured_concurrency(self):
        workers = self.configure("balanced")
        self.assertEqual((workers, self.cap._p2_max_workers), (2, 2))
        self.assertIsNot(self.cap._p1_executor, self.cap._p2_executor)
        self.cap._process_queue.put(self.paths[0])
        with self.cap._p2_active_lock:
            self.assertFalse(self.cap._scorecards_first_locked())

    def test_low_adopts_an_existing_library_worker(self):
        library = ThreadPoolExecutor(1)
        self.cap._library_asset_executor = library
        self.configure("low")
        self.assertIs(self.cap._p1_executor, library)
        self.assertIs(self.cap._p2_executor, library)
        self.assertIsNone(self.cap._library_asset_executor)

    def test_parked_highlight_and_new_scorecard_both_finish_after_the_match(self):
        cap = self.cap
        workers = self.configure("low")
        first, second = self.paths
        running = threading.Event()
        reach_checkpoint = threading.Event()
        parked = threading.Event()
        done = threading.Event()
        order = []
        def highlights(path, run_id):
            running.set()
            if not reach_checkpoint.wait(5):
                raise AssertionError("checkpoint not released")
            checkpoint()
            order.append("resumed highlight")
        def stats(path):
            order.append("new scorecard")
            done.set()
        def broadcast():
            if Path(first).name in cap._p2_paused:
                parked.set()
        cap._broadcast_status = broadcast
        cap._dispatcher_thread = threading.Thread(target=cap._dispatcher_loop, args=(workers,), daemon=True)
        with patch.object(cap, "_run_phase2", side_effect=highlights), \
             patch.object(cap, "_process_phase1_inner", side_effect=stats):
            cap._dispatcher_thread.start()
            try:
                cap._submit_phase2(first, 1)
                self.assertTrue(running.wait(5))
                cap._recording = True
                reach_checkpoint.set()
                self.assertTrue(parked.wait(5))
                cap._process_queue.put(second)
                self.assertFalse(done.is_set())
                cap._recording = False
                cap._notify_p1_workers()
                self.assertTrue(done.wait(8))
            finally:
                cap._recording = False
                cap._running = False
                reach_checkpoint.set()
                cap._notify_p1_workers()
                cap._dispatcher_thread.join(3)
        self.assertEqual(order, ["resumed highlight", "new scorecard"])
