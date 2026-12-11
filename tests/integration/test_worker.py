"""AC2 — a FakeLLM that overruns the (shortened) deadline ends the task as failed/TIMEOUT.

Also covers dispatch, progress, cancellation during a run, handler errors and
the "stale job" path.
"""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import service, worker
from app.handlers import HANDLERS
from app.llm import FakeLLM
from app.models import SaiTask, SaiTaskEvent
from app.queueing import InMemoryQueue
from tests.conftest import ORG, PAYLOAD


def make_task(session: Session, queue: InMemoryQueue, payload=PAYLOAD, task_type="invite_draft") -> SaiTask:
    task, _ = service.enqueue(
        session,
        org_id=ORG,
        task_type=task_type,
        subject="invite",
        payload=payload,
        actor="kim",
    )
    session.commit()
    return task


def reload(session: Session, task_id: uuid.UUID) -> SaiTask:
    session.expire_all()
    row = session.get(SaiTask, task_id)
    assert row is not None
    return row


def test_timeout_marks_task_failed_with_timeout_code(
    session: Session, queue: InMemoryQueue, engine, frozen_deadline: None
) -> None:
    task = make_task(session, queue)
    started = time.monotonic()
    result = worker.execute_task(str(task.id), llm=FakeLLM(delay_seconds=5), queue=queue, engine=engine)
    elapsed = time.monotonic() - started

    assert result["result"] == "timeout"
    assert result["error_code"] == "TIMEOUT"
    assert elapsed < 2.0, "the deadline must interrupt the call, not wait for it"

    fresh = reload(session, task.id)
    assert fresh.status == "failed"
    assert fresh.error_code == "TIMEOUT"
    assert fresh.attempts == 1
    assert fresh.finished_at is not None
    assert fresh.output_version is None


def test_deadline_comes_from_environment_config(
    session: Session, queue: InMemoryQueue, engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SAI_TASK_DEADLINE_SECONDS", "0.05")
    task = make_task(session, queue)
    result = worker.execute_task(str(task.id), llm=FakeLLM(delay_seconds=5), queue=queue, engine=engine)
    assert result["result"] == "timeout"
    assert reload(session, task.id).status == "failed"


def test_timeout_works_in_thread_mode(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    result = worker.execute_task(
        str(task.id),
        llm=FakeLLM(delay_seconds=0.3),
        queue=queue,
        engine=engine,
        deadline_seconds=0.05,
        deadline_mode="thread",
    )
    assert result["result"] == "timeout"
    assert reload(session, task.id).error_code == "TIMEOUT"


def test_a_successful_run_moves_the_task_to_in_review(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    result = worker.execute_task(str(task.id), llm=FakeLLM(delay_seconds=0), queue=queue, engine=engine)

    assert result["result"] == "in_review"
    fresh = reload(session, task.id)
    assert fresh.status == "in_review"
    assert fresh.progress == 100
    assert fresh.output_version == 1
    assert fresh.review_level == "L1"
    assert fresh.error_code is None
    assert "虚构" in (fresh.message or "") or "draft" in (fresh.message or "")

    events = session.scalars(
        select(SaiTaskEvent).where(SaiTaskEvent.task_id == task.id).order_by(SaiTaskEvent.created_at)
    ).all()
    assert [event.to_status for event in events] == ["queued", "running", "in_review"]


def test_progress_is_reported_in_monotonic_steps(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    seen: list[int] = []
    worker.execute_task(
        str(task.id), llm=FakeLLM(delay_seconds=0), queue=queue, engine=engine, progress_sink=seen.append
    )
    assert seen == sorted(seen)
    assert seen[0] > 0 and seen[-1] <= 100
    assert len(seen) >= 3


def test_progress_is_persisted_while_the_handler_runs(session: Session, queue: InMemoryQueue, engine) -> None:
    def slow_handler(payload, llm, progress):
        progress(40)
        time.sleep(0.6)
        return {"draft": "slow"}

    original = HANDLERS["invite_draft"]
    HANDLERS["invite_draft"] = slow_handler
    try:
        task = make_task(session, queue)
        done = threading.Event()

        def run() -> None:
            worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine, deadline_seconds=30)
            done.set()

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.25)
        mid = reload(session, task.id)
        assert mid.status == "running"
        assert mid.progress == 40
        thread.join(timeout=10)
        assert done.is_set()
    finally:
        HANDLERS["invite_draft"] = original

    final = reload(session, task.id)
    assert final.status == "in_review"
    assert final.progress == 100


def test_cancel_during_a_run_wins_over_the_late_result(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    result: dict[str, object] = {}

    def run() -> None:
        result.update(
            worker.execute_task(
                str(task.id), llm=FakeLLM(delay_seconds=0.6), queue=queue, engine=engine, deadline_seconds=30
            )
        )

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.2)
    running = reload(session, task.id)
    assert running.status == "running"
    service.cancel(session, running, actor="kim")
    thread.join(timeout=10)

    fresh = reload(session, task.id)
    assert fresh.status == "cancelled"
    assert fresh.output_version is None
    assert result["result"] == "cancelled"


def test_handler_input_error_fails_the_task_with_its_code(
    session: Session, queue: InMemoryQueue, engine
) -> None:
    task = make_task(session, queue, payload={"company": ""})
    result = worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    assert result["error_code"] == "INVALID_INPUT"
    fresh = reload(session, task.id)
    assert fresh.status == "failed"
    assert fresh.error_code == "INVALID_INPUT"


def test_unexpected_handler_crash_is_contained(session: Session, queue: InMemoryQueue, engine) -> None:
    def boom(payload, llm, progress):
        raise RuntimeError("driver exploded with secret detail")

    original = HANDLERS["invite_draft"]
    HANDLERS["invite_draft"] = boom
    try:
        task = make_task(session, queue)
        result = worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    finally:
        HANDLERS["invite_draft"] = original

    assert result["error_code"] == "HANDLER_ERROR"
    fresh = reload(session, task.id)
    assert fresh.status == "failed"
    assert fresh.error_code == "HANDLER_ERROR"
    assert "secret detail" not in (fresh.message or "")


def test_unregistered_task_type_closes_the_row(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    original = HANDLERS.pop("invite_draft")
    try:
        result = worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    finally:
        HANDLERS["invite_draft"] = original

    assert result["error_code"] == "UNKNOWN_TASK_TYPE"
    fresh = reload(session, task.id)
    assert fresh.status == "failed"
    assert fresh.error_code == "UNKNOWN_TASK_TYPE"
    assert fresh.finished_at is not None


def test_second_job_for_the_same_task_is_skipped(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    again = worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    assert again == {"result": "skipped", "status": "in_review"}


def test_unknown_and_malformed_task_ids_are_ignored(session: Session, queue: InMemoryQueue, engine) -> None:
    missing = worker.execute_task(str(uuid.uuid4()), llm=FakeLLM(0), queue=queue, engine=engine)
    malformed = worker.execute_task("not-a-uuid", llm=FakeLLM(0), queue=queue, engine=engine)
    assert missing == {"result": "missing"}
    assert malformed == {"result": "missing"}


def test_failed_task_can_be_retried_and_then_succeeds(session: Session, queue: InMemoryQueue, engine) -> None:
    task = make_task(session, queue)
    worker.execute_task(
        str(task.id), llm=FakeLLM(delay_seconds=0.2), queue=queue, engine=engine, deadline_seconds=0.05
    )
    failed = reload(session, task.id)
    assert failed.status == "failed"

    service.retry(session, failed, actor="kim")
    session.expire_all()
    retried = session.get(SaiTask, task.id)
    assert retried is not None and retried.status == "queued" and retried.error_code is None

    result = worker.execute_task(str(task.id), llm=FakeLLM(0), queue=queue, engine=engine)
    assert result["result"] == "in_review"
    finished = reload(session, task.id)
    assert finished.attempts == 2
    assert finished.output_version == 1
