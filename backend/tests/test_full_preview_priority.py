"""Full-run scrub sheets yield the single analysis worker to subsequent runs."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from app.capture import AutoCapture
from app import video_processor


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires the bundled media tools")
class FullPreviewPriorityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.engine = AutoCapture(str(root / "rec"), str(root / "clips"))
        self.engine._broadcast_status = lambda: None
        self.engine._running = True
        self.engine._p1_executor = ThreadPoolExecutor(1)
        self.engine._p2_executor = ThreadPoolExecutor(1)
        self.engine._p2_max_workers = 1
        self.addCleanup(self.stop_workers)
        first = root / "one.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=12:duration=2",
                        "-threads", "1", "-c:v", "mpeg4", str(first)], check=True, timeout=10)
        second = root / "two.mp4"
        shutil.copyfile(first, second)
        self.files = [str(first), str(second)]

    def stop_workers(self):
        with patch.object(self.engine._recorder, "stop"), patch.object(self.engine, "get_status", return_value={}):
            self.engine.stop()
        self.engine._p1_executor.shutdown(wait=True)
        self.engine._p2_executor.shutdown(wait=True)

    def wait(self, condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(condition())

    def test_ready_previews_wake_dispatcher_but_a_match_holds_the_reservation(self):
        engine = self.engine
        waiting = threading.Event()
        entered = [threading.Event(), threading.Event()]
        leave = threading.Event()
        originals = self.files
        wake = engine._process_queue.activity
        real_wait = wake.wait

        def watchdog(_seconds):
            waiting.set()
            return real_wait(10)  # Admission in this test must come from a real signal.

        def preview(path, _seconds):
            index = originals.index(path)
            entered[index].set()
            if index == 0:
                self.assertTrue(leave.wait(5))
            return True

        engine._dispatcher_thread = threading.Thread(target=engine._dispatcher_loop, args=(1,), daemon=True)
        with patch.object(wake, "wait", side_effect=watchdog), patch.object(
            video_processor, "_generate_sprite_sheet", side_effect=preview
        ):
            engine._dispatcher_thread.start()
            try:
                self.assertTrue(waiting.wait(3))
                engine._generate_recording_assets(originals[0], background=True)
                self.assertTrue(entered[0].wait(3))
                engine._generate_recording_assets(originals[1], background=True)
                self.assertFalse(entered[1].is_set())
                engine._recording = True
                leave.set()
                self.wait(lambda: engine._active_full_preview is None)
                self.assertFalse(entered[1].is_set())
                self.assertEqual(len(engine._pending_full_previews), 1)
                self.assertTrue(engine._process_queue.empty())
                engine._recording = False
                engine._drain_full_previews()
                self.assertTrue(entered[1].wait(3))
                self.wait(lambda: not engine._asset_generating)
            finally:
                engine._recording = False
                leave.set()
                engine._running = False
                wake.set()
                engine._dispatcher_thread.join(3)
            self.assertFalse(engine._dispatcher_thread.is_alive())

    def test_releasing_preview_admits_next_reservation_without_polling(self):
        engine = self.engine
        first_started = threading.Event()
        second_started = threading.Event()
        leave = threading.Event()
        wake = engine._process_queue.activity
        real_wait = wake.wait
        def preview(path, _seconds):
            if path == self.files[0]:
                first_started.set()
                self.assertTrue(leave.wait(4))
            else:
                second_started.set()
            return True

        engine._dispatcher_thread = threading.Thread(target=engine._dispatcher_loop, args=(1,), daemon=True)
        with patch.object(wake, "wait", side_effect=lambda seconds: real_wait(10)), patch.object(
            video_processor, "_generate_sprite_sheet", side_effect=preview
        ):
            engine._dispatcher_thread.start()
            try:
                engine._generate_recording_assets(self.files[0], background=True)
                self.assertTrue(first_started.wait(3))
                engine._generate_recording_assets(self.files[1], background=True)
                leave.set()
                self.assertTrue(second_started.wait(3))
                self.wait(lambda: not engine._asset_generating)
            finally:
                leave.set()
                engine._running = False
                wake.set()
                engine._dispatcher_thread.join(3)
            self.assertFalse(engine._dispatcher_thread.is_alive())

    def test_required_run_finishes_before_either_optional_preview(self):
        first, second = self.files
        engine = self.engine
        for path in self.files:
            engine._add_processing_item(path, 2, skip_thumbnail=True)
        second_started = threading.Event()
        allow_second = threading.Event()
        history = []
        real_sprite = video_processor._generate_sprite_sheet

        def required(path, _clips, run_id, on_phase):
            history.append(("required", path))
            if path == second:
                second_started.set()
                self.assertTrue(allow_second.wait(5))
            return {"status": "success", "clips": [], "recording_path": path}

        def sprite(path, duration):
            history.append(("preview", path))
            return real_sprite(path, duration)

        engine._p2_active = 1
        engine._p2_processing.add((os.path.normcase(first), 1))
        engine._p2_waiting.append((second, 2))
        engine._dispatcher_thread = threading.Thread(target=engine._dispatcher_loop, args=(1,), daemon=True)
        with patch.object(video_processor, "process_recording_phase2", side_effect=required), \
             patch.object(video_processor, "_generate_sprite_sheet", side_effect=sprite):
            engine._dispatcher_thread.start()
            initial = engine._p2_executor.submit(engine._process_phase2, first, 1)
            try:
                self.assertTrue(second_started.wait(5))
                with ThreadPoolExecutor(4) as callers:
                    requests = [callers.submit(engine._generate_recording_assets, first, background=True) for _ in range(8)]
                    for request in requests:
                        request.result(5)
                self.assertEqual(len(engine._pending_full_previews), 1)
                self.assertEqual(history, [("required", first), ("required", second)])
                self.assertFalse(any(row["file"] == Path(first).name for row in engine._processing_items))
            finally:
                allow_second.set()
            initial.result(5)
            self.wait(lambda: not engine._processing_items and not engine._asset_generating)
        self.assertEqual(history, [("required", first), ("required", second), ("preview", first), ("preview", second)])
        for path in map(Path, self.files):
            self.assertTrue(path.with_name(path.stem + "_sprite.jpg").is_file())
            self.assertTrue(path.with_name(path.stem + "_sprite.json").is_file())

    def test_unstarted_preview_is_recoverable_from_library_after_stop(self):
        engine = self.engine
        first, second = self.files
        engine._process_queue.put(second)
        engine._generate_recording_assets(first, background=True)
        engine._generate_recording_assets(first, background=True)
        self.assertEqual(len(engine._pending_full_previews), 1)
        self.assertIsNone(engine._active_full_preview)
        self.stop_workers()
        self.assertFalse(engine._asset_generating)
        self.assertFalse(engine._pending_full_previews)
        engine._generate_recording_assets(first, background=True)
        self.wait(lambda: not engine._asset_generating)
        self.assertTrue(Path(first).with_name("one_sprite.jpg").exists())

    def test_pending_library_request_uses_samples_from_highlights_after_match(self):
        engine = self.engine
        source = self.files[0]
        prepared = Mock(ready=True)
        engine._p2_active = 1
        # Run History asks for this grid before its background HUD scan finishes.
        engine._generate_recording_assets(source, background=True)
        with patch("app.review_samples.current_review_samples", return_value=prepared):
            engine._generate_recording_assets(source)
        engine._generate_recording_assets(source, background=True)
        engine._recording = True
        engine._p2_active = 0
        with patch.object(video_processor, "_generate_sprite_sheet", return_value=True) as sprite:
            engine._drain_full_previews()
            self.assertEqual(len(engine._pending_full_previews), 1)
            sprite.assert_not_called()
            engine._recording = False
            engine._notify_p1_workers()
            engine._drain_full_previews()
            self.wait(lambda: not engine._asset_generating)
            sprite.assert_called_once_with(source, 2.0, prepared=prepared)
        prepared.close.assert_called_once()

    def test_required_run_arriving_before_admitted_preview_starts_wins_the_slot(self):
        engine = self.engine
        first, second = self.files
        occupied = threading.Event()
        leave = threading.Event()
        history = []
        real_sprite = video_processor._generate_sprite_sheet

        def thumbnail():
            occupied.set()
            leave.wait(5)

        def required():
            history.append("required")
            engine._p2_finished(second, 2)

        def sprite(path, seconds):
            history.append("preview")
            return real_sprite(path, seconds)

        with patch.object(video_processor, "_generate_sprite_sheet", side_effect=sprite):
            engine._p2_executor.submit(thumbnail)
            try:
                self.assertTrue(occupied.wait(5))
                engine._generate_recording_assets(first, background=True)
                self.assertEqual(engine._active_full_preview, os.path.normcase(first))
                with engine._p2_active_lock:
                    engine._p2_active = 1
                    engine._p2_processing.add((os.path.normcase(second), 2))
                engine._p2_executor.submit(required)
            finally:
                leave.set()
            self.wait(lambda: not engine._asset_generating)
        self.assertEqual(history, ["required", "preview"])
