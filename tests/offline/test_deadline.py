"""Offline unit tests for the deadline mechanism (no database, no Redis).

The worker tests prove the end-to-end behaviour on PostgreSQL; this file lets a
reviewer verify the timeout mechanism itself with nothing installed but pytest.
"""

from __future__ import annotations

import threading
import time

import pytest

from app.deadline import call_with_deadline
from app.errors import TaskTimeout

pytestmark = pytest.mark.offline


def test_signal_mode_interrupts_a_blocking_call() -> None:
    started = time.monotonic()
    with pytest.raises(TaskTimeout):
        call_with_deadline(lambda: time.sleep(5), 0.05, mode="signal")
    assert time.monotonic() - started < 1.0


def test_thread_mode_interrupts_a_blocking_call() -> None:
    started = time.monotonic()
    with pytest.raises(TaskTimeout):
        call_with_deadline(lambda: time.sleep(2), 0.05, mode="thread")
    assert time.monotonic() - started < 1.0


def test_a_call_inside_the_budget_returns_its_value() -> None:
    assert call_with_deadline(lambda: 42, 5, mode="signal") == 42
    assert call_with_deadline(lambda: "ok", 5, mode="thread") == "ok"


def test_auto_mode_uses_the_alarm_in_the_times_main_thread() -> None:
    with pytest.raises(TaskTimeout):
        call_with_deadline(lambda: time.sleep(5), 0.05)


def test_auto_mode_falls_back_to_a_thread_outside_the_main_thread() -> None:
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            call_with_deadline(lambda: time.sleep(1), 0.05)
        except TaskTimeout:
            outcome["timeout"] = True

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=10)
    assert outcome.get("timeout") is True


def test_other_exceptions_are_not_swallowed() -> None:
    def boom() -> None:
        raise ValueError("handler bug")

    with pytest.raises(ValueError):
        call_with_deadline(boom, 5)


def test_a_non_positive_budget_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        call_with_deadline(lambda: None, 0)
