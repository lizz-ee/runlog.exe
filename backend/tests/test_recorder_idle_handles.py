"""Use an owned child and real kernel handles without touching the desktop or a game."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.capture import AutoCapture
from app.rust_recorder import RustRecorder


@unittest.skipUnless(os.name == "nt", "Windows encoder resource accounting")
class IdleRecorderHandlesTests(unittest.TestCase):
    def test_native_finalization_measures_only_its_own_child_and_restarts_between_matches(self):
        child_code = """
import ctypes, sys
k32 = ctypes.windll.kernel32
k32.CreateEventW.restype = ctypes.c_void_p
handles = []
for text in sys.stdin:
    for _ in range(int(text)):
        h = k32.CreateEventW(None, False, False, None)
        if not h: raise OSError('CreateEventW')
        handles.append(h)
    print(len(handles), flush=True)
"""
        proc = subprocess.Popen([sys.executable, "-B", "-c", child_code], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        recorder = RustRecorder()
        recorder._proc = proc
        recorder._running = True
        recorder.recording_backend = "media_foundation"

        def allocate(number):
            proc.stdin.write(str(number) + "\n")
            proc.stdin.flush()
            return int(proc.stdout.readline())

        def acknowledge(command):
            self.assertEqual(command, {"cmd": "stop"})
            recorder.recording = False
            recorder.recording_state = "idle"
            recorder.recording_last_stop = {"path": "fixture.mp4", "finalized": True}
            recorder._recording_transition.set()
            return True

        def finalize():
            recorder.recording = True
            recorder.recording_state = "recording"
            recorder.recording_path = "fixture.mp4"
            with patch.object(recorder, "_send_command", side_effect=acknowledge):
                self.assertTrue(recorder.stop_recording()["finalized"])

        try:
            self.assertEqual(allocate(0), 0)
            finalize()
            self.assertGreater(recorder._first_finalized_handle_count, 0)
            self.assertEqual(allocate(200), 200)
            finalize()
            self.assertFalse(recorder.resource_restart_pending)
            self.assertEqual(allocate(100), 300)
            finalize()
            self.assertTrue(recorder.resource_restart_pending)
            with TemporaryDirectory() as directory:
                root = Path(directory)
                capture = AutoCapture(str(root/"recordings"), str(root/"clips"))
                capture._recorder = recorder
                capture._running = True
                with patch.object(recorder, "stop") as stop, patch.object(recorder, "start") as start:
                    capture._recording = True  # Includes a finalized recovery segment.
                    capture._maybe_restart_idle_recorder()
                    capture._recording = False
                    capture._starting_capture = True
                    capture._maybe_restart_idle_recorder()
                    stop.assert_not_called()
                    capture._starting_capture = False
                    recorder.fps_restart_pending = True
                    capture._audio.status.active = True
                    capture._maybe_restart_idle_recorder()
                    stop.assert_not_called()
                    capture._audio.status.active = False
                    capture._maybe_restart_idle_recorder()
                    stop.assert_called_once()
                    start.assert_called_once()
                    self.assertFalse(recorder.fps_restart_pending)
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)
            proc.stdout.close()
