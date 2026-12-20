from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.capture import AutoCapture


class OcrModelLifecycleTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        directory = Path(scratch.name)
        self.engine = AutoCapture(str(directory/"rec"), str(directory/"clips"))
        self.engine._running = True
        self.engine._game_process_running = False
        self.release = Mock()
        module = SimpleNamespace(release=self.release)
        fake = patch.dict(sys.modules, {"app.alpha.easyocr_worker":module})
        fake.start()
        self.addCleanup(fake.stop)

    def test_start_releases_reader_once_before_the_encoder_is_armed(self):
        with self.engine._guard_recording_start():
            with self.engine._guard_recording_start():
                self.release.assert_called_once()
        self.release.reset_mock()
        self.engine.set_processing_guard_mode("off")
        with self.engine._guard_recording_start():
            self.release.assert_not_called()

    def test_full_game_releases_on_open_without_waiting_for_a_recording(self):
        self.engine.set_processing_guard_mode("game")
        self.engine._recorder.window_name = "Marathon"
        self.engine._refresh_game_process_state()
        self.engine._refresh_game_process_state()
        self.release.assert_called_once()

    def test_two_workers_keep_reader_until_last_job_finishes(self):
        both = threading.Barrier(3)
        finish = {name:threading.Event() for name in ("one.mp4","two.mp4")}
        def process(name):
            both.wait(timeout=5)
            if not finish[name].wait(timeout=5):
                raise AssertionError("missing release")
        with patch.object(self.engine, "_process_phase1_inner", side_effect=process), ThreadPoolExecutor(2) as pool:
            jobs = {name:pool.submit(self.engine._process_phase1,name) for name in finish}
            try:
                both.wait(timeout=5)
                finish["one.mp4"].set()
                jobs["one.mp4"].result(5)
                self.release.assert_not_called()
                finish["two.mp4"].set()
                jobs["two.mp4"].result(5)
                self.release.assert_called_once()
            finally:
                for signal in finish.values():
                    signal.set()
