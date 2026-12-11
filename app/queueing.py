"""Redis queue adapter.

RQ was chosen over arq.  Reasons, also stated in the README:

* The rest of this service is synchronous SQLAlchemy 2 ORM on PostgreSQL; RQ's
  worker runs plain synchronous callables, so a task function opens the same
  Session class the API uses.  arq is asyncio-only and would force a second,
  async database stack for the worker.
* RQ's delayed jobs (``enqueue_in``) let a task that is over the per-org
  concurrency ceiling put itself back with a delay, which is exactly the
  "keep it queued" behaviour the spec asks for.

The queue only ever carries the task id; the task row in PostgreSQL stays the
source of truth, and a job whose task is no longer ``queued`` is skipped, so a
duplicated or stale job is harmless.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Protocol

from app import config

JOB_FUNCTION = "app.worker.execute_task"


class TaskQueue(Protocol):
    def push(self, task_id: str) -> None: ...

    def push_later(self, task_id: str, delay_seconds: float) -> None: ...


class InMemoryQueue:
    """Unit-test double: records what would have been pushed."""

    def __init__(self) -> None:
        self.pushed: list[str] = []
        self.delayed: list[tuple[str, float]] = []

    def push(self, task_id: str) -> None:
        self.pushed.append(task_id)

    def push_later(self, task_id: str, delay_seconds: float) -> None:
        self.delayed.append((task_id, delay_seconds))

    def __len__(self) -> int:
        return len(self.pushed) + len(self.delayed)


class RQTaskQueue:
    """Real Redis queue backed by RQ."""

    def __init__(self, url: str | None = None, queue_name: str | None = None) -> None:
        import redis
        from rq import Queue

        self._connection = redis.Redis.from_url(url or config.redis_url())
        self.queue = Queue(name=queue_name or config.queue_name(), connection=self._connection)

    @property
    def connection(self) -> Any:
        return self._connection

    def push(self, task_id: str) -> None:
        self.queue.enqueue(JOB_FUNCTION, task_id, job_timeout=config.job_timeout_seconds())

    def push_later(self, task_id: str, delay_seconds: float) -> None:
        self.queue.enqueue_in(
            dt.timedelta(seconds=delay_seconds),
            JOB_FUNCTION,
            task_id,
            job_timeout=config.job_timeout_seconds(),
        )


def default_queue() -> TaskQueue:
    return RQTaskQueue()
