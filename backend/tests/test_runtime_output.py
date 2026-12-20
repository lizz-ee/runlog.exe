import io
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.runtime_output import ManagedOutput, _StrictRotatingFileHandler, install_managed_output


class Source(io.StringIO):
    encoding = "utf-8"
    errors = "strict"
    label = "preserved"

    def fileno(self):
        return 47


class RuntimeOutputTests(unittest.TestCase):
    def test_unmanaged_launch_preserves_original_streams(self):
        original = (sys.stdout, sys.stderr)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(install_managed_output())
        self.assertEqual((sys.stdout, sys.stderr), original)

    def test_managed_log_redacts_chunked_token_and_player_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backend.log"
            handler = _StrictRotatingFileHandler(path, maxBytes=1024, backupCount=2, encoding="utf-8")
            stream = ManagedOutput(Source(), handler, "secret-token", "stdout")
            self.assertEqual(stream.write("header secret-"), 14)
            stream.write("token player#1234\n")
            stream.flush()
            handler.close()
            text = path.read_text()
            self.assertNotIn("secret-token", text)
            self.assertNotIn("player#1234", text)
            self.assertIn("[REDACTED]", text)
            self.assertEqual(stream.encoding, "utf-8")
            self.assertEqual(stream.errors, "strict")
            self.assertFalse(stream.isatty())
            self.assertEqual(stream.fileno(), 47)
            self.assertEqual(stream.label, "preserved")

    def test_managed_log_does_not_write_to_dead_original_pipe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backend.log"
            handler = _StrictRotatingFileHandler(path, maxBytes=1024, backupCount=2)
            original = Source()
            with patch.object(original, "write", side_effect=BrokenPipeError("reader gone")), patch.object(original, "flush", side_effect=BrokenPipeError("reader gone")):
                stream = ManagedOutput(original, handler, "", "stderr")
                stream.write("still observable\n")
                stream.flush()
            handler.close()
            self.assertIn("still observable", path.read_text())

    def test_unexpected_sink_errors_are_not_suppressed(self):
        handler = logging.Handler()
        stream = ManagedOutput(Source(), handler, "", "stdout")
        with patch.object(handler, "handle", side_effect=OSError("disk failure")):
            with self.assertRaisesRegex(OSError, "disk failure"):
                stream.write("message\n")

    def test_log_rotation_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backend.log"
            handler = _StrictRotatingFileHandler(path, maxBytes=128, backupCount=2, encoding="utf-8")
            stream = ManagedOutput(Source(), handler, "", "stdout")
            for index in range(25):
                stream.write(f"diagnostic {index:02d} " + "x" * 32 + "\n")
            stream.flush()
            handler.close()
            files = list(Path(directory).iterdir())
            self.assertLessEqual(len(files), 3)
            self.assertTrue(all(file.stat().st_size < 128 for file in files))

    def test_oversized_complete_lines_are_bounded_and_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backend.log"
            handler = _StrictRotatingFileHandler(path, maxBytes=128 * 1024, backupCount=2, encoding="utf-8")
            stream = ManagedOutput(Source(), handler, "secret-token", "stdout")
            stream.write("secret-token " + "x" * 200000 + "\n")
            stream.flush()
            handler.close()
            self.assertLess(path.stat().st_size, 128 * 1024)
            self.assertNotIn("secret-token", path.read_text())
            self.assertIn("[TRUNCATED]", path.read_text())


if __name__ == "__main__":
    unittest.main()
