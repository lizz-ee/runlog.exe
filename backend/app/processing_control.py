"""Cooperative boundaries for work owned by a background processing job."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import local
from time import monotonic


_worker = local()


class ProcessingCancelled(BaseException):
    """Unwind this worker without turning cancellation into a model or media error."""
    def __init__(self, *, retry_on_restart: bool = False):
        super().__init__()
        self.retry_on_restart = retry_on_restart


@contextmanager
def processing_work(checkpoint: Callable[[], None],
                    should_pause_or_cancel: Callable[[], bool] | None = None) -> Iterator[None]:
    previous = getattr(_worker, "control", None)
    _worker.control = (checkpoint, should_pause_or_cancel)
    try:
        yield
    finally:
        _worker.control = previous
        if previous is None:
            _worker.checkpoint_seconds = 0.0


def checkpoint() -> None:
    control = getattr(_worker, "control", None)
    if control is not None:
        started = monotonic()
        try:
            control[0]()
        finally:
            _worker.checkpoint_seconds = getattr(_worker, "checkpoint_seconds", 0.0) + monotonic() - started


def active_time() -> float:
    """A thread-local monotonic clock excluding time inside scheduler checkpoints."""
    return monotonic() - getattr(_worker, "checkpoint_seconds", 0.0)


def controlled_work_active() -> bool:
    """Whether this worker can interrupt and retry a subprocess stage."""
    control = getattr(_worker, "control", None)
    return control is not None and control[1] is not None


def current_interrupt_guard() -> Callable[[], bool] | None:
    """Capture the owning job's predicate before dispatching a CLI subcall."""
    control = getattr(_worker, "control", None)
    return control[1] if control is not None else None


def should_pause_or_cancel() -> bool:
    control = getattr(_worker, "control", None)
    return bool(control and control[1] and control[1]())
