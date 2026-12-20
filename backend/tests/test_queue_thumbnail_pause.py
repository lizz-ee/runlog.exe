"""A queue thumbnail should yield to the next match even after FFmpeg has started."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from app.capture import AutoCapture
from app import highlight_media


class QueueThumbnailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.engine = AutoCapture(str(root/"recordings"), str(root/"clips"))
        self.engine._running = True
        self.engine._game_process_running = False
        self.engine._p2_executor = ThreadPoolExecutor(1)
        self.addCleanup(self.release)
        folder = Path(self.engine.clips_dir)/"run_qthumb"
        folder.mkdir()
        self.source = folder/"run_qthumb.mp4"
        self.thumb = folder/"run_qthumb_thumb.jpg"

    def release(self):
        self.engine._recording = False
        self.engine._notify_p1_workers()
        self.engine._p2_executor.shutdown(wait=True)

    def wait_for_assets(self):
        self.engine._p2_executor.submit(lambda: None).result(timeout=8)

    def test_saved_result_image_is_copied_exactly_and_only_usable_size_is_advertised(self):
        shots = self.source.parent/"screenshots"
        shots.mkdir()
        image = shots/"endgame.jpg"
        self.engine._recording = True  # Already saved JPEG data can populate the row during a match.
        with patch.object(highlight_media.subprocess, "Popen", side_effect=AssertionError("unexpected media child")):
            image.write_bytes(b"X"*5000)
            self.engine._add_processing_item(str(self.source), None)
            self.wait_for_assets()
            self.assertEqual(self.thumb.read_bytes(), image.read_bytes())
            self.assertIsNone(self.engine._processing_items[0]["thumbnail"])
            image.write_bytes(b"Y"*5001)
            self.engine._generate_thumbnail(str(self.source), None)
            self.wait_for_assets()
            self.assertEqual(self.thumb.read_bytes(), image.read_bytes())
            self.assertEqual(self.engine._processing_items[0]["thumbnail"], self.thumb.name)

    def test_dismissing_queued_capture_cancels_its_pending_thumbnail(self):
        self.source.touch()
        self.engine._recording = True
        parked = threading.Event()

        def broadcast():
            if self.engine._p2_paused:
                parked.set()

        with patch.object(self.engine, "_broadcast_status", side_effect=broadcast), \
             patch.object(highlight_media.subprocess, "Popen", side_effect=AssertionError("cancelled media started")):
            self.engine._add_processing_item(str(self.source), 2.0)
            self.assertTrue(parked.wait(3))
            self.engine.dismiss_item(self.source.name)
            self.wait_for_assets()
        self.assertFalse(self.engine._asset_generating)
        self.assertFalse(self.engine._processing_items)
        self.assertFalse(self.thumb.exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "Bundled FFmpeg required")
    def test_active_thumbnail_reaps_ffmpeg_then_publishes_once_after_match(self):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=12",
                        "-t", "2", "-threads", "1", "-c:v", "mpeg4", str(self.source)], check=True)
        parked, started = threading.Event(), threading.Event()
        children = []
        launch = subprocess.Popen

        def ffmpeg(args, *a, **kw):
            if not children:
                args = list(args)
                seek = args.index("-ss")
                slower_seek = args[seek:seek+2]
                del args[seek:seek+2]
                input_index = args.index("-i")
                args[input_index:input_index] = ["-readrate", "0.25", "-readrate_initial_burst", "0"]
                after_input = args.index("-i") + 2
                args[after_input:after_input] = slower_seek
            child = launch(args, *a, **kw)
            children.append(child)
            started.set()
            return child

        def broadcast():
            if self.engine._p2_paused:
                parked.set()

        with patch.object(highlight_media.subprocess, "Popen", side_effect=ffmpeg), \
             patch.object(self.engine, "_broadcast_status", side_effect=broadcast):
            self.engine._add_processing_item(str(self.source), 2.0)
            try:
                self.assertTrue(started.wait(4))
                self.engine._recording = True
                self.engine._notify_p1_workers()
                self.assertTrue(parked.wait(3))
                self.assertIsNotNone(children[0].poll())
                self.assertFalse(self.thumb.exists())
                self.assertFalse(self.engine.get_status()["processing_items"][0]["paused_for_gameplay"])
                self.engine._generate_thumbnail(str(self.source), 2.0)
            finally:
                self.engine._recording = False
                self.engine._notify_p1_workers()
            self.wait_for_assets()
        self.assertEqual(len(children), 2)
        self.assertGreater(self.thumb.stat().st_size, 5000)
        self.assertEqual(self.engine._processing_items[0]["thumbnail"], self.thumb.name)
        self.assertFalse(self.engine._asset_generating)
        self.assertFalse(list(self.thumb.parent.glob(".runlog-*")))
