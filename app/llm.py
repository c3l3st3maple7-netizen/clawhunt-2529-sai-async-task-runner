"""LLM port used by the task handlers.

The client's real model gateway is a separate ticket; this service only needs a
port.  ``FakeLLM`` is the deterministic implementation used by tests and by the
default local configuration (the delay is configurable so a timeout can be
provoked without touching production code).
"""

from __future__ import annotations

from typing import Protocol

from app import config


class LLMClient(Protocol):
    def complete(self, task_type: str, payload: dict[str, object]) -> dict[str, object]:
        """Return the model's structured answer for one task."""


class FakeLLM:
    """Deterministic stand-in: sleeps for the configured delay, echoes the input."""

    def __init__(self, delay_seconds: float | None = None) -> None:
        self.delay_seconds = config.fake_llm_delay_seconds() if delay_seconds is None else delay_seconds
        self.calls = 0

    def complete(self, task_type: str, payload: dict[str, object]) -> dict[str, object]:
        import time

        self.calls += 1
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        return {
            "task_type": task_type,
            "summary": "fictional draft produced by the offline model stand-in",
            "echo": payload,
        }


def default_llm() -> LLMClient:
    return FakeLLM()
