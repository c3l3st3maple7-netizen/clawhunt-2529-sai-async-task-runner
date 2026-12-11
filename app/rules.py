"""Queue rules as pure functions — the single place the decisions live.

Both the PostgreSQL service/worker and the in-memory harness
(``app/offline_flow.py``) call these functions, so the offline demonstration
proves the same rules the production path executes, not a copy of them.

Nothing here touches a database, a clock or a network.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping

ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running", "in_review")
RETRYABLE_STATUSES: tuple[str, ...] = ("failed", "cancelled")
CANCELLABLE_STATUSES: tuple[str, ...] = ("queued", "running")
MAX_ATTEMPTS = 3


def input_hash(task_type: str, payload: Mapping[str, object]) -> str:
    """Stable digest of (task_type, input); key order and spacing do not matter."""
    canonical = json.dumps({"task_type": task_type, "payload": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_active(status: str) -> bool:
    return status in ACTIVE_STATUSES


def enqueue_decision(active_task_id: str | None) -> str:
    """``"return_existing"`` when an identical task is still active, else ``"create"``."""
    return "return_existing" if active_task_id is not None else "create"


def claim_decision(running_for_org: int, cap: int) -> str:
    """``"defer"`` when the organisation already runs ``cap`` tasks, else ``"run"``."""
    return "defer" if running_for_org >= cap else "run"


def retry_decision(status: str, attempts: int, max_attempts: int = MAX_ATTEMPTS) -> tuple[bool, str | None]:
    if status not in RETRYABLE_STATUSES:
        return False, "NOT_RETRYABLE"
    if attempts >= max_attempts:
        return False, "ATTEMPTS_EXHAUSTED"
    return True, None


def cancel_decision(status: str) -> tuple[bool, str | None]:
    if status not in CANCELLABLE_STATUSES:
        return False, "NOT_CANCELLABLE"
    return True, None


def progress_value(percent: int) -> int:
    return max(0, min(100, int(percent)))


def clamp_output_version(previous: int | None) -> int:
    return (previous or 0) + 1


def finalize_decision(current_status: str, target_status: str) -> str:
    """A user's cancel during a run wins over the handler's late result."""
    if current_status != "running":
        return current_status
    return target_status
