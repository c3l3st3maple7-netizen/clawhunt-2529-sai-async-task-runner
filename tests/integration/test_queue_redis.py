"""Queue integration: real Redis + real RQ worker (no mock at this layer).

A unit test with the in-memory queue proves the domain logic; this one proves the
wiring the deployment actually uses: enqueue writes an RQ job, an RQ worker
picks it up, the task row reaches in_review.
"""

from __future__ import annotations

import uuid

from rq import SimpleWorker
from sqlalchemy.orm import Session

from app import service, worker
from app.llm import FakeLLM
from app.models import SaiTask
from app.queueing import RQTaskQueue
from tests.conftest import ORG, PAYLOAD


def test_enqueue_creates_an_rq_job_and_the_worker_runs_it(session: Session, engine, redis_connection) -> None:
    queue = RQTaskQueue()
    task, created = service.submit(
        session,
        queue,
        org_id=ORG,
        task_type="invite_draft",
        subject="invite",
        payload=PAYLOAD,
        actor="kim",
    )
    assert created is True
    assert queue.queue.count == 1

    rq_worker = SimpleWorker([queue.queue], connection=queue.connection)
    rq_worker.work(burst=True, with_scheduler=False)

    assert queue.queue.count == 0
    session.expire_all()
    row = session.get(SaiTask, task.id)
    assert row is not None
    assert row.status == "in_review"
    assert row.attempts == 1
    assert row.output_version == 1


def test_a_duplicate_enqueue_does_not_add_a_second_job(session: Session, engine, redis_connection) -> None:
    queue = RQTaskQueue()
    service.submit(
        session, queue, org_id=ORG, task_type="company_brief", subject="company", payload=PAYLOAD, actor="kim"
    )
    service.submit(
        session, queue, org_id=ORG, task_type="company_brief", subject="company", payload=PAYLOAD, actor="kim"
    )
    assert queue.queue.count == 1


def test_over_cap_task_is_deferred_to_a_delayed_job(
    session: Session, engine, redis_connection, monkeypatch
) -> None:
    monkeypatch.setenv("SAI_MAX_CONCURRENCY_PER_ORG", "1")
    queue = RQTaskQueue()

    busy, _ = service.enqueue(
        session, org_id=ORG, task_type="invite_draft", subject="invite", payload={"company": "甲", "instruction": "x"}, actor="kim"
    )
    session.commit()
    busy.status = "running"
    session.flush()

    waiting, created = service.submit(
        session,
        queue,
        org_id=ORG,
        task_type="invite_draft",
        subject="invite",
        payload=PAYLOAD,
        actor="kim",
    )
    assert created is True

    result = worker.execute_task(str(waiting.id), llm=FakeLLM(0), queue=queue, engine=engine)
    assert result["result"] == "deferred"
    assert queue.queue.scheduled_job_registry.count == 1

    session.expire_all()
    row = session.get(SaiTask, waiting.id)
    assert row is not None and row.status == "queued"


def test_stale_job_for_a_cancelled_task_is_skipped(session: Session, engine, redis_connection) -> None:
    queue = RQTaskQueue()
    task, _ = service.submit(
        session,
        queue,
        org_id=ORG,
        task_type="invite_draft",
        subject="invite",
        payload=PAYLOAD,
        actor="kim",
    )
    # The user cancels while the job is still sitting in Redis.
    service.cancel(session, task, actor="kim")

    rq_worker = SimpleWorker([queue.queue], connection=queue.connection)
    rq_worker.work(burst=True, with_scheduler=False)

    session.expire_all()
    row = session.get(SaiTask, task.id)
    assert row is not None
    assert row.status == "cancelled"
    assert row.attempts == 0, "a cancelled task must not be claimed"


def test_job_carries_only_the_task_id(session: Session, engine, redis_connection) -> None:
    queue = RQTaskQueue()
    task, _ = service.submit(
        session,
        queue,
        org_id=ORG,
        task_type="invite_draft",
        subject="invite",
        payload=PAYLOAD,
        actor="kim",
    )
    job_id = queue.queue.job_ids[0]
    from rq.job import Job

    job = Job.fetch(job_id, connection=queue.connection)
    assert job.args == (str(task.id),)
    assert uuid.UUID(job.args[0]) == task.id
