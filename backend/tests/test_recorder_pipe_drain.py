"""Stopped/superseded readers drain bounded child output without applying events."""

import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from app.rust_recorder import RustRecorder


# Four MiB exceeds anonymous pipe capacity, making an early reader exit block
# the child. No images are decoded and the child imports only the standard library.
PRODUCER = r'''
import sys
sys.stdin.buffer.readline()
line = b'{"event":"frame","jpeg_base64":"' + b'A' * (256 * 1024) + b'"}\n'
for _ in range(16):
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
sys.stderr.buffer.write(b'all 16 payloads written\n')
sys.stderr.buffer.flush()
'''


class RecorderPipeDrainTests(unittest.TestCase):
    def run_producer(self, *, replaced):
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", PRODUCER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        recorder = RustRecorder()
        recorder._handle_event = Mock()
        if replaced:
            replacement = SimpleNamespace(name="new recorder instance")
            recorder._proc = replacement
            recorder._running = True
            recorder.window_name = "New Marathon window"
            recorder.width, recorder.height = 1920, 1080
            recorder.recording = True
            recorder.recording_state = "recording"
        else:
            recorder._proc = process
            recorder._running = False
            replacement = None
        reader = threading.Thread(target=recorder._read_events, args=(process,), daemon=True)
        reader.start()
        try:
            # Emit every large line only after the stopping/stale state is set.
            process.stdin.write(b"shutdown already requested\n")
            process.stdin.flush()
            process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.fail("Producer blocked on stdout after its event reader stopped draining")
            reader.join(timeout=3)
            self.assertFalse(reader.is_alive(), "The reader must finish after producer EOF")
            self.assertEqual(process.returncode, 0)
            self.assertEqual(process.stderr.read(), b"all 16 payloads written\n")
            recorder._handle_event.assert_not_called()
            if replaced:
                self.assertIs(recorder._proc, replacement)
                self.assertTrue(recorder._running)
                self.assertEqual(recorder.window_name, "New Marathon window")
                self.assertEqual((recorder.width, recorder.height), (1920, 1080))
                self.assertTrue(recorder.recording)
                self.assertEqual(recorder.recording_state, "recording")
            else:
                self.assertFalse(recorder._running)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            reader.join(timeout=3)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()

    def test_stopping_reader_drains_large_queued_payloads_until_producer_exits(self):
        self.run_producer(replaced=False)

    def test_replaced_reader_drains_without_dispatching_or_clearing_new_instance(self):
        self.run_producer(replaced=True)


if __name__ == "__main__":
    unittest.main()
