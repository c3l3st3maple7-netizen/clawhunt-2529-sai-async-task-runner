"""AC2 inside a real RQ worker: RQ forks a child per job, and the deadline fires there.

RQ's default ``Worker`` executes each job in a forked child process, and the job
function runs on that child's **main thread**.  That is why the SIGALRM strategy
in app/deadline.py works in production: this test proves it end to end instead of
arguing about it.
"""

from __future__ import annotations

import time

from rq import SimpleWorker, Worker
from sqlalchemy.orm import Session

from app import service
from app.models import SaiTask
from app.queueing import RQTaskQueue
from tests.conftest import ORG

PAYLOAD = {"company": "虚构会员企业甲", "instruction": "写一封招商邀请函"}


def _enqueue(queue: RQTaskQueue, session: Session):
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
    return task


def test_deadline_fires_inside_a_forked_rq_worker(session: Session, engine, redis_connection, monkeypatch) -> None:
    monkeypatch.setenv("SAI_FAKE_LLM_DELAY_SECONDS", "30")
    monkeypatch.setenv("SAI_TASK_DEADLINE_SECONDS", "0.2")
    queue = RQTaskQueue()
    task = _enqueue(queue, session)

    started = time.monotonic()
    worker = Worker([queue.queue], connection=queue.connection)
    worker.work(burst=True, with_scheduler=False)
    elapsed = time.monotonic() - started

    session.expire_all()
    row = session.get(SaiTask, task.id)
    assert row is not None
    assert row.status == "failed", row.status
    assert row.error_code == "TIMEOUT"
    assert elapsed < 15, "the worker must cut the call at the deadline, not wait for the model"


def test_forked_worker_completes_a_fast_task(session: Session, engine, redis_connection, monkeypatch) -> None:
    monkeypatch.setenv("SAI_FAKE_LLM_DELAY_SECONDS", "0")
    monkeypatch.setenv("SAI_TASK_DEADLINE_SECONDS", "30")
    queue = RQTaskQueue()
    task = _enqueue(queue, session)

    Worker([queue.queue], connection=queue.connection).work(burst=True, with_scheduler=False)

    session.expire_all()
    row = session.get(SaiTask, task.id)
    assert row is not None
    assert row.status == "in_review"
    assert row.output_version == 1


def test_inline_worker_still_enforces_the_deadline(session: Session, engine, redis_connection, monkeypatch) -> None:
    monkeypatch.setenv("SAI_FAKE_LLM_DELAY_SECONDS", "30")
    monkeypatch.setenv("SAI_TASK_DEADLINE_SECONDS", "0.2")
    queue = RQTaskQueue()
    task = _enqueue(queue, session)

    SimpleWorker([queue.queue], connection=queue.connection).work(burst=True, with_scheduler=False)

    session.expire_all()
    row = session.get(SaiTask, task.id)
    assert row is not None
    assert row.error_code == "TIMEOUT"
