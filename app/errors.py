"""Error types shared by the service layer and the HTTP layer."""

from __future__ import annotations


class ApiError(Exception):
    """An error that maps to a documented HTTP status and machine-readable code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class TaskTimeout(Exception):
    """Raised inside a task when it exceeds its wall-clock budget."""


class HandlerError(Exception):
    """A handler failed for a known reason; the code is stored on the task."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
