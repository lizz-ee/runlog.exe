"""A reusable, disposable CPU-model process for guarded background scorecard OCR."""

import atexit
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import queue
import struct
import subprocess
import sys
import threading
from time import monotonic


_HEADER = struct.Struct("<II")  # grayscale uint8 height, width; followed by the exact pixels
_IDLE_SECONDS = 30
_READ_SECONDS = 180  # Includes cold initialization; time parked for gameplay is excluded.
_call_lock = threading.Lock()
_state_lock = threading.Lock()
_session = None


def numeric_readings(reader, image):
    """Use identical recognition options in the background and direct paths."""
    found = reader.readtext(image, detail=1, allowlist="0123456789,:.Kk$+-")
    return [(entry[1], float(entry[2])) for entry in found]


class _Retired(Exception):
    """This request lost its model process to an idle or capture transition."""


class _Session:
    def __init__(self, library=None):
        self.library = library
        self.requests = queue.Queue()
        self.stopping = threading.Event()
        self.exited = threading.Event()
        self.proc = None
        self.error = None
        # Spawn, pipe I/O and wait/reap all run off the capture thread.
        threading.Thread(target=self._run, name="easyocr-process", daemon=True).start()

    def retire(self):
        if not self.stopping.is_set():
            self.stopping.set()
            self.requests.put(None)  # Also wake an idle I/O thread.
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass  # The process can exit at the same time.

    def _run(self):
        global _session
        request = None
        try:
            if self.stopping.is_set():
                return
            flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0) |
                     getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
            command = [sys.executable, "-B", "-s", str(Path(__file__).resolve()), str(os.getpid())]
            environment = None
            if self.library is not None:
                command.append(self.library)
                environment = {**os.environ, "OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1"}
            self.proc = subprocess.Popen(
                command, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            while not self.stopping.is_set():
                try:
                    request = self.requests.get(timeout=_IDLE_SECONDS)
                except queue.Empty:
                    break
                if request is None or self.stopping.is_set():
                    break
                header, pixels, future = request
                self.proc.stdin.write(header)
                self.proc.stdin.write(pixels)
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
                if not line:
                    raise EOFError("The offline OCR process exited without a response")
                response = json.loads(line)
                if "error" in response:
                    future.set_exception(RuntimeError(response["error"]))
                else:
                    future.set_result(response["readings"])
                request = None
                del header, pixels, response, future
        except Exception as error:
            if not self.stopping.is_set():
                self.error = f"Offline OCR worker failed: {error}"
        finally:
            self.stopping.set()
            proc = self.proc
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                proc.wait()
                for pipe in (proc.stdin, proc.stdout):
                    try:
                        pipe.close()
                    except OSError:
                        pass  # An interrupted write can leave a broken stdin pipe.
            if request is not None and not request[2].done():
                request[2].set_exception(RuntimeError(self.error) if self.error else _Retired())
            with _state_lock:
                if _session is self:
                    _session = None
                self.exited.set()


def release(*, library=None):
    """Signal the owned child to exit without waiting for model startup, inference or reap."""
    with _state_lock:
        session = _session
    if session is not None and (library is None or library == session.library):
        session.retire()


def readtext(image):
    height, width = image.shape
    if image.dtype.name != "uint8" or width == 0 or height == 0:
        raise ValueError("Expected a non-empty grayscale OCR crop")
    pixels = image.tobytes(order="C")
    return _read(_HEADER.pack(height, width), pixels)


def read_tesseract(image, library, config):
    header = _HEADER.pack(image.height, image.width) + config.encode("ascii") + b"\n"
    return _read(header, image.tobytes(), library)


def _read(header, pixels, library=None):
    """Park at the owning job's checkpoint; share one disposable model child."""
    from ..processing_control import checkpoint, should_pause_or_cancel

    global _session
    while True:
        checkpoint()
        if not _call_lock.acquire(timeout=0.1):
            continue
        try:
            with _state_lock:
                if should_pause_or_cancel():
                    continue
                if _session is None:
                    _session = _Session(library)
                session = _session
            if session.library != library:
                session.retire()
            if session.stopping.is_set():
                session.exited.wait(.1)
                continue
            future = Future()
            session.requests.put((header, pixels, future))
            deadline = monotonic() + _READ_SECONDS
            while True:
                try:
                    readings = future.result(timeout=0.1)
                    break
                except FutureTimeout:
                    if should_pause_or_cancel():
                        session.retire()
                    elif monotonic() >= deadline:
                        session.retire()
                        session.exited.wait(timeout=5)
                        raise RuntimeError("Offline OCR timed out while loading or reading the crop")
                    if session.exited.is_set() and not future.done():
                        if session.error:
                            raise RuntimeError(session.error)
                        raise _Retired()
        except _Retired:
            continue  # Retry only the interrupted crop, after this job's checkpoint.
        finally:
            _call_lock.release()
        checkpoint()
        return readings


def _watch_parent(parent):
    """Exit promptly on parent death even during native model inference."""
    if os.name != "nt":
        import time
        while os.getppid() == parent:
            time.sleep(.5)
        os._exit(0)
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, parent)  # SYNCHRONIZE only.
    if handle:
        try:
            if kernel.WaitForSingleObject(handle, 0xffffffff) == 0:
                os._exit(0)
        finally:
            kernel.CloseHandle(handle)


def _serve():
    # Use the pipe only on this thread. A second thread blocked in a CRT
    # stdin read can stall initialization of native Windows ML libraries.
    stream, replies = sys.stdin.buffer, sys.stdout.buffer
    reader = None
    library = sys.argv[2] if len(sys.argv) == 3 else None
    if len(sys.argv) >= 2:
        threading.Thread(target=_watch_parent, args=(int(sys.argv[1]),), name="easyocr-parent", daemon=True).start()
    with redirect_stdout(sys.stderr):
        while header := stream.read(_HEADER.size):
            height, width = _HEADER.unpack(header)
            config = stream.readline(128).decode("ascii").rstrip("\n") if library else None
            pixels = stream.read(width * height)
            if len(pixels) != width * height:
                return
            try:
                if library:
                    if reader is None:
                        from tesseract_native import TesseractLibrary
                        reader = TesseractLibrary(library)
                    value = reader.read(pixels, width, height, config)
                else:
                    import numpy as np
                    if reader is None:
                        import easyocr
                        reader = easyocr.Reader(["en"], gpu=False, verbose=False, download_enabled=False)
                    image = np.frombuffer(pixels, dtype=np.uint8).copy().reshape(height, width)
                    value = numeric_readings(reader, image)
                response = {"readings": value}
            except Exception as error:
                response = {"error": f"{type(error).__name__}: {error}"}
            replies.write(json.dumps(response).encode("utf-8") + b"\n")
            replies.flush()


if __name__ == "__main__":
    _serve()
else:
    atexit.register(release)
