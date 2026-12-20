"""Bounded diagnostics owned by a managed backend, independent of Electron pipes."""
from __future__ import annotations

import io
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import threading
import time


class _StrictRotatingFileHandler(RotatingFileHandler):
    def handleError(self, record):
        # Never recursively print a file error into the same managed stream.
        # Unexpected filesystem failures must remain observable to the caller.
        error = sys.exc_info()[1]
        if error is not None:
            raise error


class ManagedOutput(io.TextIOBase):
    _MAX_PENDING = 65536

    def __init__(self, original, handler, token: str, label: str):
        self._original = original
        self._handler = handler
        self._token = token
        self._label = label
        self._pending = ""
        self._lock = threading.RLock()

    @property
    def encoding(self):
        return self._original.encoding

    @property
    def errors(self):
        return self._original.errors

    def __getattr__(self, name):
        return getattr(self._original, name)

    def isatty(self):
        return self._original.isatty()

    def fileno(self):
        return self._original.fileno()

    def writable(self):
        return True

    def _redact(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "[REDACTED]")
        text = re.sub(r"\b\w+#\d{4,}\b", "[REDACTED]", text)
        text = re.sub(r"([?&]token=)[^\s&\"']+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
        text = re.sub(r"\bsk-ant-[A-Za-z0-9_-]{10,}\b", "[REDACTED]", text)
        return text

    def _emit(self, line: str):
        line = self._redact(line)
        if len(line) > self._MAX_PENDING:
            line = line[:self._MAX_PENDING] + " [TRUNCATED]"
        record = logging.LogRecord("runlog.backend", logging.INFO, "", 0, line, (), None)
        record.stream_name = self._label
        self._handler.handle(record)

    def write(self, text):
        if self.closed:
            raise ValueError("I/O operation on closed file")
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        with self._lock:
            self._pending += text
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                self._emit(line.rstrip("\r"))
            if len(self._pending) > self._MAX_PENDING:
                # Redact complete secrets before bounding the line, and retain
                # enough tail to redact a token/gamertag split across writes.
                self._pending = self._redact(self._pending)
                keep = max(512, len(self._token))
                self._emit(self._pending[:-keep] + " [CONTINUED]")
                self._pending = self._pending[-keep:]
        return len(text)

    def flush(self):
        if not hasattr(self, "_lock"):
            return
        if self.closed:
            raise ValueError("I/O operation on closed file")
        with self._lock:
            if self._pending:
                self._emit(self._pending)
                self._pending = ""
            self._handler.flush()


def install_managed_output():
    """Install only for app-managed launches; normal CLI streams are unchanged."""
    filename = os.environ.get("RUNLOG_BACKEND_LOG_FILE")
    if not filename:
        return None
    output = Path(filename)
    if not output.is_absolute():
        raise ValueError("Managed backend log path must be absolute")
    output.parent.mkdir(parents=True, exist_ok=True)
    handler = _StrictRotatingFileHandler(output, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s [%(stream_name)s] %(message)s")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    token = os.environ.get("RUNLOG_API_TOKEN", "")
    sys.stdout = ManagedOutput(sys.stdout, handler, token, "stdout")
    sys.stderr = ManagedOutput(sys.stderr, handler, token, "stderr")
    return handler
