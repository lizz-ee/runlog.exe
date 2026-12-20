"""Admit and interrupt owned CLI calls at the capture engine's processing boundary."""

import os
import subprocess
import threading
import time

from .processing_control import checkpoint, current_interrupt_guard

_lock = threading.Lock()
_live = set()  # live subprocess.Popen handles for Claude CLI calls
_interrupted = set()


class Interrupted(RuntimeError):
    """The caller's current subprocess was interrupted for a match or shutdown."""


def register(proc) -> None:
    """Track a freshly-spawned CLI subprocess."""
    if proc is None:
        return
    with _lock:
        _live.add(proc)


def unregister(proc) -> None:
    """Stop tracking a CLI subprocess (call in finally, success or failure)."""
    with _lock:
        _live.discard(proc)
        _interrupted.discard(proc)


def _terminate_tree(proc):
    if os.name == "nt":
        try:
            stopped = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
            if stopped.returncode == 0 or proc.poll() is not None:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    proc.kill()


def _interrupt(proc) -> bool:
    with _lock:
        if proc not in _live or proc in _interrupted or proc.poll() is not None:
            return False
        _interrupted.add(proc)
    try:
        _terminate_tree(proc)
        return True
    except OSError:
        with _lock:
            _interrupted.discard(proc)
        return False


def _attempt(cmd, timeout, env, guard):
    # Starting the process and exposing it to abort_all must be atomic. A
    # capture that arrives during Popen will see this child on its first sweep.
    with _lock:
        if guard is not None and guard():
            raise Interrupted("CLI work is paused")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env)
        _live.add(proc)
    try:
        with proc:
            until = time.monotonic() + timeout
            while True:
                if guard is not None and guard():
                    _interrupt(proc)
                remaining = until - time.monotonic()
                if remaining <= 0:
                    _terminate_tree(proc)
                    proc.communicate()
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    stdout, stderr = proc.communicate(timeout=min(.2, remaining) if guard else remaining)
                    break
                except subprocess.TimeoutExpired:
                    continue
            with _lock:
                if proc.returncode and proc in _interrupted:
                    raise Interrupted("CLI interrupted during capture")
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        unregister(proc)


def run_command(cmd, *, timeout, env, child_guard=None):
    """The owning thread parks; parallel children yield control to their owner."""
    guard = child_guard if child_guard is not None else current_interrupt_guard()
    while True:
        if child_guard is None:
            checkpoint()
        try:
            result = _attempt(cmd, timeout, env, guard)
        except Interrupted:
            if child_guard is not None or guard is None:
                raise
            continue
        if child_guard is None:
            checkpoint()  # Hold a successful response on this stack across a match.
        return result


def abort_all() -> int:
    """Interrupt registered background children and return how many were signalled."""
    with _lock:
        procs = list(_live)
    return sum(_interrupt(proc) for proc in procs)
