"""Concurrency: idempotency under parallel enqueues and the per-org ceiling."""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import service, worker
from app.errors import ApiError
from app.handlers import HANDLERS
from app.llm import FakeLLM
from app.models import SaiTask
from app.queueing import InMemoryQueue
from tests.conftest import ORG, OTHER_ORG, PAYLOAD


def enqueue(session: Session, org=ORG, actor="kim", instruction="写一封招商邀请函") -> SaiTask:
    task, _ = service.enqueue(
        session,
        org_id=org,
        task_type="invite_draft",
        subject="invite",
        payload={"company": "虚构会员企业甲", "instruction": instruction},
        actor=actor,
    )
    session.commit()
    return task


def test_parallel_identical_enqueues_create_exactly_one_row(engine, session: Session) -> None:
    # `session` also truncates the tables, so the count below is about this test only.
    barrier = threading.Barrier(6)
    ids: list[str] = []
    errors: list[BaseException] = []

    def attempt() -> None:
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                task, _created = service.enqueue(
                    session,
                    org_id=ORG,
                    task_type="invite_draft",
                    subject="invite",
                    payload=PAYLOAD,
                    actor="kim",
                )
                session.commit()
                ids.append(str(task.id))
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=attempt) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert not errors, errors
    assert len(ids) == 6
    assert len(set(ids)) == 1, ids
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(SaiTask)) == 1


def test_org_cap_keeps_the_extra_task_queued(session: Session, queue: InMemoryQueue, engine, monkeypatch) -> None:
    monkeypatch.setenv("SAI_MAX_CONCURRENCY_PER_ORG", "2")
    running = [enqueue(session, instruction=f"draft {i}") for i in range(2)]
    for task in running:
        task.status = "running"
        task.attempts = 1
    session.commit()
    over = enqueue(session, instruction="draft over the cap")

    result = worker.execute_task(
        str(over.id), llm=FakeLLM(0), queue=queue, engine=engine, progress_sink=lambda _pct: None
    )
    assert result["result"] == "deferred"
    assert result["running"] == 2
    assert queue.delayed and queue.delayed[0][0] == str(over.id)
    session.expire_all()
    still_queued = session.get(SaiTask, over.id)
    assert still_queued is not None and still_queued.status == "queued"

    # A slot frees up: the same task now runs.
    freed = session.get(SaiTask, running[0].id)
    assert freed is not None
    freed.status = "in_review"
    session.commit()
    accepted = worker.execute_task(str(over.id), llm=FakeLLM(0), queue=queue, engine=engine)
    assert accepted["result"] == "in_review"


def test_cap_is_per_organisation(session: Session, queue: InMemoryQueue, engine, monkeypatch) -> None:
    monkeypatch.setenv("SAI_MAX_CONCURRENCY_PER_ORG", "1")
    busy = enqueue(session)
    busy.status = "running"
    session.commit()
    other_org_task = enqueue(session, org=OTHER_ORG, instruction="别的组织")
    result = worker.execute_task(str(other_org_task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    assert result["result"] == "in_review"


def test_no_more_than_the_cap_runs_at_once(session: Session, queue: InMemoryQueue, engine, monkeypatch) -> None:
    monkeypatch.setenv("SAI_MAX_CONCURRENCY_PER_ORG", "2")
    state = {"now": 0, "max": 0}
    guard = threading.Lock()

    def counting_handler(payload, llm, progress):
        with guard:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.15)
        with guard:
            state["now"] -= 1
        return {"draft": "ok"}

    original = HANDLERS["invite_draft"]
    HANDLERS["invite_draft"] = counting_handler
    try:
        tasks = [enqueue(session, instruction=f"draft {i}") for i in range(6)]
        ids = [str(task.id) for task in tasks]

        def run(task_id: str) -> None:
            worker.execute_task(task_id, llm=FakeLLM(0), queue=queue, engine=engine, deadline_seconds=30)

        threads = [threading.Thread(target=run, args=(task_id,)) for task_id in ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        # Tasks that were deferred are retried until every one of them ran.
        for _ in range(10):
            with Session(engine) as s:
                pending = [
                    str(row.id)
                    for row in s.scalars(select(SaiTask).where(SaiTask.status == "queued")).all()
                ]
            if not pending:
                break
            for task_id in pending:
                worker.execute_task(task_id, llm=FakeLLM(0), queue=queue, engine=engine, deadline_seconds=30)
    finally:
        HANDLERS["invite_draft"] = original

    with Session(engine) as s:
        statuses = s.scalars(select(SaiTask.status)).all()
    assert set(statuses) == {"in_review"}
    assert state["max"] <= 2, state
    assert state["max"] == 2, "the cap should be reached, not avoided"


def test_attempts_are_counted_per_run(session: Session, queue: InMemoryQueue, engine) -> None:
    task = enqueue(session)
    for _ in range(2):
        worker.execute_task(
            str(task.id), llm=FakeLLM(delay_seconds=0.2), queue=queue, engine=engine, deadline_seconds=0.05
        )
        session.expire_all()
        row = session.get(SaiTask, task.id)
        assert row is not None
        service.retry(session, row, actor="kim")
    session.expire_all()
    row = session.get(SaiTask, task.id)
    assert row is not None and row.attempts == 2

    row.attempts = 3
    row.status = "failed"
    session.commit()
    with pytest.raises(ApiError) as caught:
        service.retry(session, row, actor="kim")
    assert caught.value.code == "ATTEMPTS_EXHAUSTED"


def test_task_ids_are_unique_per_request(session: Session) -> None:
    seen = {str(enqueue(session, instruction=f"문안 {i}").id) for i in range(5)}
    assert len(seen) == 5
    assert uuid.UUID(next(iter(seen)))
