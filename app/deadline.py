"""Wall-clock deadline enforcement for a single task.

Two strategies, both bounded by the same interface:

* ``signal`` — ``SIGALRM``/``setitimer`` in the main thread.  This interrupts a
  blocking call (``time.sleep``, a socket read) instead of waiting for it, and
  is what the RQ worker child process uses.
* ``thread`` — a worker thread plus ``Future.result(timeout=...)``.  Used when
  the caller is not the main thread (for example an in-process test harness);
  the task is marked failed at the deadline and the abandoned call's result is
  discarded.

The deadline is always *wall clock*: the spec allows 180 s per task, not 180 s
of CPU time.
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import TypeVar

from app.errors import TaskTimeout

T = TypeVar("T")

TimeoutMode = str  # "auto" | "signal" | "thread"


def _resolve_mode(mode: TimeoutMode) -> str:
    if mode != "auto":
        return mode
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer"):
        return "signal"
    return "thread"


def call_with_deadline(
    fn: Callable[[], T],
    seconds: float,
    *,
    mode: TimeoutMode = "auto",
) -> T:
    """Call ``fn`` and raise :class:`TaskTimeout` once ``seconds`` have passed."""
    if seconds <= 0:
        raise ValueError("deadline must be positive")
    resolved = _resolve_mode(mode)
    if resolved == "signal":
        return _call_with_alarm(fn, seconds)
    return _call_with_thread(fn, seconds)


def _call_with_alarm(fn: Callable[[], T], seconds: float) -> T:
    if threading.current_thread() is not threading.main_thread():  # pragma: no cover - guarded by caller
        raise RuntimeError("SIGALRM deadlines only work in the main thread")

    def _handler(signum: int, frame: object) -> None:
        raise TaskTimeout(f"task exceeded its {seconds:g}s budget")

    previous = signal.signal(signal.SIGALRM, _handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _call_with_thread(fn: Callable[[], T], seconds: float) -> T:
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sai-task")
    future = executor.submit(fn)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout as exc:
        future.cancel()
        raise TaskTimeout(f"task exceeded its {seconds:g}s budget") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
