"""Worker: claims a queued task, enforces deadline and per-org concurrency.

``execute_task`` is the RQ job function (it is referenced by name from the queue
adapter, so it must stay importable as ``app.worker.execute_task``).  It is
also the unit under test: the tests call it directly with fake LLM and
in-memory queue, and one test drives it through a real RQ worker on real Redis.

State machine: queued -> running -> in_review | failed | cancelled.
Nothing here writes a partial output: the handler's return value is stored in
``message`` only when the task reaches ``in_review``.
"""

from __future__ import annotations

import argparse
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session

from app import config, rules, service
from app.db import get_engine
from app.deadline import call_with_deadline
from app.errors import HandlerError, TaskTimeout
from app.handlers import HANDLERS
from app.llm import LLMClient, default_llm
from app.models import SaiTask, utcnow
from app.queueing import TaskQueue, default_queue

logger = logging.getLogger("sai.worker")

MAX_OUTPUT_CHARS = 4000


@dataclass(frozen=True)
class Claimed:
    task_id: uuid.UUID
    org_id: uuid.UUID
    task_type: str
    payload: dict[str, object]
    attempt: int


def org_lock_key(org_id: uuid.UUID) -> int:
    """Stable signed 64-bit key for ``pg_advisory_xact_lock`` per organisation."""
    return int.from_bytes(org_id.bytes[:8], "big", signed=True)


def _claim(session: Session, task_id: uuid.UUID, queue: TaskQueue) -> Claimed | dict[str, Any]:
    task = session.execute(
        select(SaiTask).where(SaiTask.id == task_id, SaiTask.deleted_at.is_(None)).with_for_update()
    ).scalar_one_or_none()
    if task is None:
        session.rollback()
        return {"result": "missing"}
    if task.status != "queued":
        # Stale or duplicated job: the row already moved on.
        status = task.status
        session.rollback()
        return {"result": "skipped", "status": status}

    # Serialise the queue->running transition for one organisation so the cap is
    # exact even with several worker processes.  Row lock first, then the org
    # key: every worker takes them in this order, so there is no lock cycle.
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(task.org_id)})
    running = session.scalar(
        select(func.count())
        .select_from(SaiTask)
        .where(
            SaiTask.org_id == task.org_id,
            SaiTask.status == "running",
            SaiTask.deleted_at.is_(None),
        )
    )
    if rules.claim_decision(running or 0, config.max_concurrency_per_org()) == "defer":
        session.rollback()
        queue.push_later(str(task_id), config.requeue_delay_seconds())
        return {"result": "deferred", "running": running}

    claimed = Claimed(
        task_id=task.id,
        org_id=task.org_id,
        task_type=task.task_type,
        payload=dict(task.payload),
        attempt=task.attempts + 1,
    )
    task.status = "running"
    task.attempts = claimed.attempt
    task.progress = 0
    task.error_code = None
    task.finished_at = None
    task.started_at = utcnow()
    task.updated_at = utcnow()
    service.record_event(session, task, "queued", "running", actor="worker")
    session.commit()
    return claimed


def _progress_sink(engine: Engine, task_id: uuid.UUID) -> Callable[[int], None]:
    def sink(percent: int) -> None:
        value = rules.progress_value(percent)
        with Session(engine) as session:
            session.execute(
                update(SaiTask)
                .where(SaiTask.id == task_id, SaiTask.status == "running")
                .values(progress=value, updated_at=utcnow())
            )
            session.commit()

    return sink


def _finalize(
    engine: Engine,
    claimed: Claimed,
    *,
    status: str,
    error_code: str | None = None,
    progress: int | None = None,
    bump_output_version: bool = False,
    message: str | None = None,
) -> str:
    """Close the task in its own transaction; returns the status actually stored."""
    with Session(engine) as session:
        task = session.execute(
            select(SaiTask).where(SaiTask.id == claimed.task_id).with_for_update()
        ).scalar_one_or_none()
        if task is None:  # pragma: no cover - deleted mid-run
            session.rollback()
            return "missing"
        resolved = rules.finalize_decision(task.status, status)
        if resolved != status:
            # cancelled (or otherwise closed) while the handler was running:
            # the user's decision wins over the late job result.
            session.rollback()
            return resolved
        task.status = status
        task.error_code = error_code
        if progress is not None:
            task.progress = progress
        if bump_output_version:
            task.output_version = rules.clamp_output_version(task.output_version)
        if message is not None:
            task.message = message[:MAX_OUTPUT_CHARS]
        task.finished_at = utcnow()
        task.updated_at = utcnow()
        service.record_event(session, task, "running", status, actor="worker", detail=error_code)
        session.commit()
        return status


def execute_task(
    task_id: str,
    *,
    llm: LLMClient | None = None,
    progress_sink: Callable[[int], None] | None = None,
    deadline_seconds: float | None = None,
    deadline_mode: str = "auto",
    queue: TaskQueue | None = None,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Run one task.  Returns a small dict the tests (and RQ logs) can assert on."""
    engine = engine if engine is not None else get_engine()
    queue = queue if queue is not None else default_queue()
    llm = llm if llm is not None else default_llm()
    deadline = config.task_deadline_seconds() if deadline_seconds is None else deadline_seconds

    try:
        task_uuid = uuid.UUID(task_id)
    except ValueError:
        logger.warning("ignoring job with malformed task id %r", task_id)
        return {"result": "missing"}

    with Session(engine) as session:
        claimed = _claim(session, task_uuid, queue)
    if isinstance(claimed, dict):
        return claimed

    sink = progress_sink or _progress_sink(engine, claimed.task_id)
    handler = HANDLERS.get(claimed.task_type)
    if handler is None:
        # The registry changed after the task was queued (deployment rollback,
        # feature removed).  Close the row instead of leaving it running forever.
        logger.error("task %s has an unregistered task_type %r", task_id, claimed.task_type)
        _finalize(
            engine,
            claimed,
            status="failed",
            error_code="UNKNOWN_TASK_TYPE",
            message=f"handler for {claimed.task_type!r} is not registered",
        )
        return {"result": "failed", "error_code": "UNKNOWN_TASK_TYPE", "task_id": task_id}

    def body() -> dict[str, object]:
        return handler(claimed.payload, llm, sink)

    try:
        output = call_with_deadline(body, deadline, mode=deadline_mode)
    except TaskTimeout:
        _finalize(engine, claimed, status="failed", error_code="TIMEOUT", message="deadline exceeded")
        return {"result": "timeout", "error_code": "TIMEOUT", "task_id": task_id}
    except HandlerError as exc:
        _finalize(engine, claimed, status="failed", error_code=exc.code, message=exc.message)
        return {"result": "failed", "error_code": exc.code, "task_id": task_id}
    except Exception as exc:  # noqa: BLE001 - a handler bug must not wedge the queue
        logger.exception("task %s crashed", task_id)
        stored = _finalize(engine, claimed, status="failed", error_code="HANDLER_ERROR", message=type(exc).__name__)
        return {"result": stored, "error_code": "HANDLER_ERROR", "task_id": task_id}

    stored = _finalize(
        engine,
        claimed,
        status="in_review",
        progress=100,
        bump_output_version=True,
        message=json.dumps(output, ensure_ascii=False, default=str),
    )
    return {"result": stored, "task_id": task_id}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SAI async task worker (RQ)")
    parser.add_argument("--burst", action="store_true", help="drain the queue and exit")
    parser.add_argument("--inline", action="store_true", help="run jobs in this process (no fork)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    from rq import SimpleWorker, Worker

    queue = default_queue()
    connection = getattr(queue, "connection", None)
    rq_queue = getattr(queue, "queue", None)
    if connection is None or rq_queue is None:
        raise SystemExit("the worker needs the Redis-backed queue (RQTaskQueue)")
    worker_class = SimpleWorker if args.inline else Worker
    worker = worker_class([rq_queue], connection=connection)
    # with_scheduler drains delayed jobs, which is how over-cap tasks are retried.
    worker.work(burst=args.burst, with_scheduler=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
