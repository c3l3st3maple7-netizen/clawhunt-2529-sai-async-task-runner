"""In-memory task flow: the acceptance rules without PostgreSQL or Redis.

This is the harness the reviewer can run with nothing installed:

    python -m scripts.offline_demo        # prints a PASS/FAIL table
    python -m pytest tests/test_offline_flow.py -m offline -q

It keeps tasks in a dict and drives exactly the decisions in ``app.rules``:
idempotent enqueue, the per-org ceiling, the wall-clock deadline (through
``app.deadline``), the retry ceiling and "cancel wins over a late result".
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from app import rules
from app.deadline import call_with_deadline
from app.errors import TaskTimeout


@dataclass
class OfflineTask:
    id: str
    org_id: str
    created_by: str
    task_type: str
    input_hash: str
    status: str = "queued"
    progress: int = 0
    error_code: str | None = None
    output_version: int | None = None
    attempts: int = 0


@dataclass
class OfflineFlow:
    cap: int = 4
    tasks: dict[str, OfflineTask] = field(default_factory=dict)
    queue: list[str] = field(default_factory=list)

    # --- enqueue -----------------------------------------------------------
    def enqueue(
        self, org_id: str, task_type: str, payload: Mapping[str, object], actor: str = "kim"
    ) -> tuple[OfflineTask, bool]:
        digest = rules.input_hash(task_type, payload)
        active = next(
            (
                task
                for task in self.tasks.values()
                if task.org_id == org_id
                and task.created_by == actor
                and task.input_hash == digest
                and rules.is_active(task.status)
            ),
            None,
        )
        if rules.enqueue_decision(None if active is None else active.id) == "return_existing" and active is not None:
            return active, False
        task = OfflineTask(
            id=str(uuid.uuid4()),
            org_id=org_id,
            created_by=actor,
            task_type=task_type,
            input_hash=digest,
        )
        self.tasks[task.id] = task
        self.queue.append(task.id)
        return task, True

    # --- worker ------------------------------------------------------------
    def running_for(self, org_id: str) -> int:
        return sum(1 for task in self.tasks.values() if task.org_id == org_id and task.status == "running")

    def pop(self, org_id: str) -> OfflineTask | None:
        for index, task_id in enumerate(self.queue):
            task = self.tasks[task_id]
            if task.org_id != org_id or task.status != "queued":
                continue
            self.queue.pop(index)
            return task
        return None

    def run_once(self, org_id: str, handler, deadline_seconds: float = 180.0) -> dict[str, object]:
        task = self.pop(org_id)
        if task is None:
            return {"result": "empty"}
        if rules.claim_decision(self.running_for(org_id), self.cap) == "defer":
            self.queue.append(task.id)  # over the cap: stay queued
            return {"result": "deferred"}
        task.status = "running"
        task.attempts += 1
        try:
            output = call_with_deadline(handler, deadline_seconds, mode="signal")
        except TaskTimeout:
            task.status = "failed"
            task.error_code = "TIMEOUT"
            return {"result": "timeout"}
        task.progress = 100
        task.output_version = rules.clamp_output_version(task.output_version)
        task.status = rules.finalize_decision(task.status, "in_review")
        return {"result": task.status, "output": output}

    # --- user actions ------------------------------------------------------
    def retry(self, task: OfflineTask) -> str:
        ok, code = rules.retry_decision(task.status, task.attempts)
        if not ok:
            return code or "ERROR"
        task.status = "queued"
        task.error_code = None
        task.progress = 0
        self.queue.append(task.id)
        return "queued"

    def cancel(self, task: OfflineTask) -> str:
        ok, code = rules.cancel_decision(task.status)
        if not ok:
            return code or "ERROR"
        task.status = "cancelled"
        return "cancelled"


def slow_handler(seconds: float):
    def run() -> dict[str, object]:
        time.sleep(seconds)
        return {"summary": "fictional draft"}

    return run
