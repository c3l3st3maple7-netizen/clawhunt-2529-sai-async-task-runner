"""The idempotency window: pinned to the spec, enforced by the database.

The window is exactly the three active statuses the requirement names
(queued / running / in_review).  These tests make a drift expensive: if somebody
edits the index predicate or the rule tuple, one of them fails in CI.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import rules, service
from app.models import SaiTask, utcnow
from app.queueing import InMemoryQueue
from tests.conftest import ORG, PAYLOAD

INDEX_NAME = "uq_sai_task_active_input"


def active_statuses_in_predicate(session: Session) -> set[str]:
    predicate = session.execute(
        text(
            "SELECT pg_get_expr(indpred, indrelid) FROM pg_index "
            "WHERE indexrelid = CAST(:index AS regclass)"
        ),
        {"index": INDEX_NAME},
    ).scalar_one()
    return {status for status in rules.ACTIVE_STATUSES if status in predicate}


def test_index_predicate_covers_exactly_the_active_statuses(session: Session) -> None:
    assert active_statuses_in_predicate(session) == set(rules.ACTIVE_STATUSES)
    assert "deleted_at IS NULL" in session.execute(
        text("SELECT pg_get_expr(indpred, indrelid) FROM pg_index WHERE indexrelid = CAST(:index AS regclass)"),
        {"index": INDEX_NAME},
    ).scalar_one()


def test_two_active_rows_for_one_input_are_rejected_by_the_database(session: Session) -> None:
    def insert_row(status: str) -> None:
        session.execute(
            insert(SaiTask).values(
                id=uuid.uuid4(),
                org_id=ORG,
                task_type="invite_draft",
                subject="invite",
                input_hash="a" * 64,
                payload={},
                status=status,
                progress=0,
                review_level="L1",
                attempts=0,
                created_by="kim",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.commit()

    insert_row("queued")
    for status in ("running", "in_review"):
        with pytest.raises(IntegrityError):
            insert_row(status)
        session.rollback()


def test_a_completed_row_does_not_block_the_next_enqueue(session: Session, queue: InMemoryQueue) -> None:
    first, _ = service.enqueue(
        session, org_id=ORG, task_type="invite_draft", subject="invite", payload=PAYLOAD, actor="kim"
    )
    session.commit()
    first.status = "completed"
    session.commit()

    again, created = service.enqueue(
        session, org_id=ORG, task_type="invite_draft", subject="invite", payload=PAYLOAD, actor="kim"
    )
    session.commit()
    assert created is True
    assert again.id != first.id


def test_the_spec_window_is_what_the_service_filters_on(session: Session, queue: InMemoryQueue) -> None:
    task, _ = service.enqueue(
        session, org_id=ORG, task_type="invite_draft", subject="invite", payload=PAYLOAD, actor="kim"
    )
    session.commit()
    for status, deduped in (("queued", True), ("running", True), ("in_review", True), ("failed", False), ("cancelled", False), ("completed", False)):
        task.status = status
        session.commit()
        _, created = service.enqueue(
            session, org_id=ORG, task_type="invite_draft", subject="invite", payload=PAYLOAD, actor="kim"
        )
        session.rollback()
        assert created is (not deduped), status
