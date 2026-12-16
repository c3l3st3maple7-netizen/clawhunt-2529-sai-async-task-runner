"""AC1 — the same input enqueued three times produces exactly one task.

Also covers the boundaries around that rule: key order, a different task type,
a finished task freeing the input again, another tenant, and input validation.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import service
from app.errors import ApiError
from app.models import SaiTask, SaiTaskEvent
from app.queueing import InMemoryQueue
from tests.conftest import ORG, OTHER_ORG, PAYLOAD, SITE


def enqueue(session: Session, queue: InMemoryQueue, *, payload=PAYLOAD, org=ORG, actor="kim", task_type="invite_draft"):
    """The API entry point: enqueue + commit + push."""
    return service.submit(
        session,
        queue,
        org_id=org,
        task_type=task_type,
        subject="invite",
        payload=payload,
        actor=actor,
    )


def count_tasks(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(SaiTask)) or 0


def test_three_identical_enqueues_return_the_same_task_id(session: Session, queue: InMemoryQueue) -> None:
    ids = []
    created_flags = []
    for _ in range(3):
        task, created = enqueue(session, queue)
        ids.append(str(task.id))
        created_flags.append(created)
    session.commit()

    assert len(set(ids)) == 1, ids
    assert created_flags == [True, False, False]
    assert count_tasks(session) == 1
    assert queue.pushed == [ids[0]], "only the first enqueue may queue a job"


def test_input_key_order_and_spacing_do_not_create_a_second_task(session: Session, queue: InMemoryQueue) -> None:
    first, _ = enqueue(session, queue, payload={"company": "虚构会员企业甲", "instruction": "写一封招商邀请函"})
    second, created = enqueue(session, queue, payload={"instruction": "写一封招商邀请函", "company": "虚构会员企业甲"})
    assert created is False
    assert first.id == second.id
    assert count_tasks(session) == 1


def test_different_input_or_task_type_creates_a_new_task(session: Session, queue: InMemoryQueue) -> None:
    base, _ = enqueue(session, queue)
    other_input, created_input = enqueue(session, queue, payload={**PAYLOAD, "instruction": "再写一封"})
    other_type, created_type = enqueue(session, queue, task_type="company_brief")
    assert created_input is True and created_type is True
    assert len({base.id, other_input.id, other_type.id}) == 3
    assert count_tasks(session) == 3


def test_finished_task_releases_the_input_for_a_new_enqueue(session: Session, queue: InMemoryQueue) -> None:
    first, _ = enqueue(session, queue)
    first.status = "completed"
    session.flush()
    again, created = enqueue(session, queue)
    assert created is True
    assert again.id != first.id
    assert count_tasks(session) == 2


def test_soft_deleted_task_is_outside_the_idempotency_window(session: Session, queue: InMemoryQueue) -> None:
    from app.models import utcnow

    first, _ = enqueue(session, queue)
    first.deleted_at = utcnow()
    session.flush()
    again, created = enqueue(session, queue)
    assert created is True
    assert again.id != first.id


def test_another_user_in_the_same_org_gets_his_own_task(session: Session, queue: InMemoryQueue) -> None:
    mine, _ = enqueue(session, queue, actor="kim")
    theirs, created = enqueue(session, queue, actor="park")
    assert created is True
    assert mine.id != theirs.id
    assert count_tasks(session) == 2
    assert queue.pushed == [str(mine.id), str(theirs.id)]


def test_another_org_gets_its_own_task_for_the_same_input(session: Session, queue: InMemoryQueue) -> None:
    mine, _ = enqueue(session, queue)
    theirs, created = enqueue(session, queue, org=OTHER_ORG)
    assert created is True
    assert mine.id != theirs.id
    assert count_tasks(session) == 2


def test_unknown_task_type_is_rejected(session: Session, queue: InMemoryQueue) -> None:
    with pytest.raises(ApiError) as caught:
        enqueue(session, queue, task_type="sonnet_rewrite")
    assert caught.value.status == 422
    assert caught.value.code == "UNKNOWN_TASK_TYPE"
    assert count_tasks(session) == 0


def test_oversized_input_is_rejected(session: Session, queue: InMemoryQueue, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_MAX_INPUT_BYTES", "64")
    with pytest.raises(ApiError) as caught:
        enqueue(session, queue, payload={"company": "虚构会员企业甲", "instruction": "长" * 200})
    assert caught.value.status == 413
    assert caught.value.code == "INPUT_TOO_LARGE"


def test_enqueue_alone_does_not_push_before_the_row_is_committed(session: Session, queue: InMemoryQueue) -> None:
    task, created = service.enqueue(
        session,
        org_id=ORG,
        task_type="invite_draft",
        subject="invite",
        payload=PAYLOAD,
        actor="kim",
    )
    assert created is True
    assert queue.pushed == [], "the job must not reach Redis before the row is durable"
    session.commit()
    assert queue.pushed == []


def test_every_transition_is_recorded(session: Session, queue: InMemoryQueue) -> None:
    task, _ = enqueue(session, queue)
    session.commit()
    events = session.scalars(select(SaiTaskEvent).where(SaiTaskEvent.task_id == task.id)).all()
    assert [(event.from_status, event.to_status) for event in events] == [(None, "queued")]


def test_audit_rows_carry_the_unified_columns(session: Session, queue: InMemoryQueue) -> None:
    """sai_task_event has the same seven conventions as every business table."""
    task, _ = service.enqueue(
        session,
        org_id=ORG,
        task_type="invite_draft",
        subject="invite",
        payload=PAYLOAD,
        actor="kim",
        site_id=SITE,
    )
    session.commit()
    event = session.scalars(select(SaiTaskEvent).where(SaiTaskEvent.task_id == task.id)).one()
    assert isinstance(event.id, uuid.UUID)
    assert event.org_id == ORG
    assert event.site_id == SITE, "site_id follows the task the event belongs to"
    assert event.created_by == "kim"
    assert event.created_at is not None and event.updated_at == event.created_at
    assert event.deleted_at is None


def test_task_belongs_to_the_calling_org_and_user(session: Session, queue: InMemoryQueue) -> None:
    task, _ = enqueue(session, queue, actor="kim")
    assert task.org_id == ORG
    assert task.created_by == "kim"
    assert task.status == "queued"
    assert task.progress == 0
    assert task.attempts == 0
    assert isinstance(task.id, uuid.UUID)
    assert task.review_level == "L1"
