from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from app.capture import AutoCapture
from app.phase1_control import checkpoint


class ParallelPauseTests(unittest.TestCase):
    def test_dismissing_one_parked_worker_keeps_the_other_in_place(self):
        with TemporaryDirectory() as directory:
            engine = AutoCapture(directory + "/recordings", directory + "/clips")
            sources = [str(Path(directory) / name) for name in ("a.mp4", "b.mp4")]
            for source in sources:
                engine._add_processing_item(source, None, skip_thumbnail=True)
            engine._running = True
            begun = threading.Barrier(3)
            finish_read = threading.Event()
            both_paused = threading.Event()
            completed = []

            def publish():
                with engine._p1_condition:
                    if engine._p1_paused == {"a.mp4", "b.mp4"}:
                        both_paused.set()

            def process(source):
                begun.wait(5)
                self.assertTrue(finish_read.wait(5))
                checkpoint()
                completed.append(source)

            engine._broadcast_status = publish
            engine._process_phase1_inner = process
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = [pool.submit(engine._run_queued_phase1, source) for source in sources]
                try:
                    begun.wait(5)
                    engine._recording = True
                    finish_read.set()
                    self.assertTrue(both_paused.wait(5))
                    engine.dismiss_item("a.mp4")
                    first.result(5)
                    self.assertEqual(completed, [])
                    self.assertFalse(second.done())
                    self.assertEqual(engine._p1_paused, {"b.mp4"})
                finally:
                    finish_read.set()
                    engine._recording = False
                    engine._notify_p1_workers()
                second.result(5)
            self.assertEqual(completed, sources[1:])
            self.assertEqual(engine._p1_paused, set())
            self.assertTrue(engine._process_queue.empty())
