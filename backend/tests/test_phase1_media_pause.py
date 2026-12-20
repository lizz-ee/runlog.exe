"""An old video's frame extraction must yield to the next match."""
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.capture import AutoCapture
from app.video_processor import extract_key_frames


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Media tools required")
class Phase1FrameSamplingTests(unittest.TestCase):
    def test_running_end_batch_parks_without_restarting_completed_start_frames(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "run.mp4"
            output = root / "frames"
            output.mkdir()
            previous = output / "end_0041.jpg"
            previous.write_bytes(b"previous extraction")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                            "color=s=96x64:r=10:d=2", "-threads", "1", str(source)],
                           capture_output=True, check=True, timeout=15)
            cap = AutoCapture(str(root/"rec"), str(root/"clips"))
            cap._running = True
            cap._auto_p1 = True
            cap._processing_guard_mode = "recording"
            cap._broadcast_status = lambda: None
            cap._process_phase1_inner = lambda path: extract_key_frames(path, str(output), 2)
            end_children = []
            end_started = threading.Event()
            start_paths = []
            popen = subprocess.Popen

            def observe(command, *args, **kwargs):
                command = list(command)
                name = Path(command[-1]).name
                first_end = name == "end_%04d.jpg" and not end_children
                if first_end:
                    command.insert(command.index("-i"), "-re")
                child = popen(command, *args, **kwargs)
                if name == "start_%04d.jpg":
                    start_paths.append(command[-1])
                if name == "end_%04d.jpg":
                    end_children.append(child)
                    end_started.set()
                return child

            with patch.object(subprocess, "Popen", observe), ThreadPoolExecutor(1) as pool:
                worker = pool.submit(cap._run_queued_phase1, str(source))
                try:
                    self.assertTrue(end_started.wait(10))
                    cap._starting_capture = True
                    until = time.monotonic()+5
                    while time.monotonic()<until:
                        with cap._p1_condition:
                            if source.name in cap._p1_paused:
                                break
                        time.sleep(.01)
                    self.assertIn(source.name, cap._p1_paused)
                    self.assertIsNotNone(end_children[0].poll())
                    self.assertEqual(previous.read_bytes(), b"previous extraction")
                    self.assertEqual(list(output.glob("end_*.jpg")), [previous])
                    self.assertTrue((output/"start_0001.jpg").is_file())
                finally:
                    cap._starting_capture = False
                    cap._notify_p1_workers()
                worker.result(timeout=10)
            self.assertEqual(len(start_paths), 1)
            self.assertEqual(len(end_children), 2)
            self.assertEqual(len(list(output.glob("end_*.jpg"))), 10)
            self.assertFalse(previous.exists())
            self.assertFalse(list(output.glob(".runlog-frame-batch-*")))
