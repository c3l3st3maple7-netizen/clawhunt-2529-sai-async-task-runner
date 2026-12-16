"""Domain service: idempotent enqueue, retry, cancel and visibility rules."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config, rules
from app.errors import ApiError
from app.handlers import HANDLERS
from app.iam import Principal
from app.models import SaiTask, SaiTaskEvent, utcnow

ACTIVE_STATUSES = rules.ACTIVE_STATUSES
MAX_ATTEMPTS = rules.MAX_ATTEMPTS
RETRYABLE_STATUSES = rules.RETRYABLE_STATUSES
CANCELLABLE_STATUSES = rules.CANCELLABLE_STATUSES


def input_hash(task_type: str, payload: Mapping[str, object]) -> str:
    """Kept as a module alias so callers do not need to know about app.rules."""
    return rules.input_hash(task_type, payload)


def record_event(
    session: Session,
    task: SaiTask,
    from_status: str | None,
    to_status: str,
    *,
    actor: str,
    detail: str | None = None,
) -> None:
    now = utcnow()
    session.add(
        SaiTaskEvent(
            org_id=task.org_id,
            site_id=task.site_id,
            task_id=task.id,
            from_status=from_status,
            to_status=to_status,
            detail=detail,
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
    )


def find_active(session: Session, org_id: uuid.UUID, actor: str, digest: str) -> SaiTask | None:
    """The caller's own active task for this input.

    The idempotency key includes the creator: a task that the caller may not
    read (somebody else's run in the same organisation) must never be returned
    as the answer to the caller's enqueue, because the following GET would be a
    404 and the caller could never see his own result.  A caller who is allowed
    to *view* the subject of a colleague's task still gets his own task; the
    read scope is not a shortcut into another user's idempotency slot.
    """
    return session.scalars(
        select(SaiTask).where(
            SaiTask.org_id == org_id,
            SaiTask.created_by == actor,
            SaiTask.input_hash == digest,
            SaiTask.status.in_(ACTIVE_STATUSES),
            SaiTask.deleted_at.is_(None),
        )
    ).first()


def enqueue(
    session: Session,
    *,
    org_id: uuid.UUID,
    task_type: str,
    subject: str,
    payload: Mapping[str, object],
    actor: str,
    site_id: uuid.UUID | None = None,
) -> tuple[SaiTask, bool]:
    """Create a queued task unless an identical one of the caller is still active.

    Returns ``(task, created)``.  The caller commits and pushes to the queue, so
    a job never reaches Redis before its row is durable.
    """
    if task_type not in HANDLERS:
        raise ApiError(422, "UNKNOWN_TASK_TYPE", f"task_type must be one of {sorted(HANDLERS)}")
    if len(json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")) > config.max_input_bytes():
        raise ApiError(413, "INPUT_TOO_LARGE", f"input exceeds {config.max_input_bytes()} bytes")

    digest = input_hash(task_type, payload)
    existing = find_active(session, org_id, actor, digest)
    if existing is not None:
        return existing, False

    task = SaiTask(
        org_id=org_id,
        site_id=site_id,
        task_type=task_type,
        subject=subject,
        input_hash=digest,
        payload=dict(payload),
        status="queued",
        progress=0,
        attempts=0,
        created_by=actor,
    )
    try:
        # A savepoint keeps the outer transaction usable if a concurrent request
        # inserted the same (org, creator, input_hash) first.
        with session.begin_nested():
            session.add(task)
        record_event(session, task, None, "queued", actor=actor)
    except IntegrityError:
        existing = find_active(session, org_id, actor, digest)
        if existing is None:  # pragma: no cover - only if the row vanished mid-flight
            raise
        return existing, False
    return task, True


def submit(
    session: Session,
    queue,
    *,
    org_id: uuid.UUID,
    task_type: str,
    subject: str,
    payload: Mapping[str, object],
    actor: str,
    site_id: uuid.UUID | None = None,
) -> tuple[SaiTask, bool]:
    """enqueue + commit + push (only a newly created task is queued)."""
    task, created = enqueue(
        session,
        org_id=org_id,
        task_type=task_type,
        subject=subject,
        payload=payload,
        actor=actor,
        site_id=site_id,
    )
    session.commit()
    if created:
        queue.push(str(task.id))
    return task, created


def retry(session: Session, task: SaiTask, actor: str) -> SaiTask:
    allowed, code = rules.retry_decision(task.status, task.attempts)
    if not allowed:
        message = "only failed or cancelled tasks can be retried" if code == "NOT_RETRYABLE" else f"attempts are capped at {MAX_ATTEMPTS}"
        raise ApiError(409, code or "NOT_RETRYABLE", message)
    previous = task.status
    task.status = "queued"
    task.error_code = None
    task.progress = 0
    task.finished_at = None
    task.updated_at = utcnow()
    try:
        with session.begin_nested():
            session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise ApiError(
            409,
            "ACTIVE_TASK_EXISTS",
            "another task with the same input is still active; wait for it or cancel it",
        ) from exc
    record_event(session, task, previous, "queued", actor=actor, detail="manual retry")
    session.commit()
    return task


def cancel(session: Session, task: SaiTask, actor: str) -> SaiTask:
    allowed, code = rules.cancel_decision(task.status)
    if not allowed:
        raise ApiError(409, code or "NOT_CANCELLABLE", "only queued or running tasks can be cancelled")
    previous = task.status
    task.status = "cancelled"
    task.finished_at = utcnow()
    task.updated_at = utcnow()
    record_event(session, task, previous, "cancelled", actor=actor, detail="manual cancel")
    session.commit()
    return task


def review(session: Session, task: SaiTask, *, decision: str, actor: str, note: str | None = None) -> SaiTask:
    """Close an ``in_review`` task.

    The requirement puts ``in_review`` inside the idempotency window on purpose —
    a draft waiting for a human must not be produced twice.  The window therefore
    has to end with a review decision, otherwise the same input could never be
    submitted again; this is that transition.  Reviewing content is another
    ticket's job; only the state change lives here.
    """
    if task.status != "in_review":
        raise ApiError(409, "NOT_IN_REVIEW", "only tasks in review can be decided")
    previous = task.status
    if decision == "approve":
        task.status = "completed"
    elif decision == "reject":
        task.status = "failed"
        task.error_code = "REVIEW_REJECTED"
    else:  # pragma: no cover - validated by the API schema
        raise ApiError(422, "INVALID_DECISION", "decision must be approve or reject")
    task.finished_at = utcnow()
    task.updated_at = utcnow()
    record_event(session, task, previous, task.status, actor=actor, detail=note or decision)
    session.commit()
    return task


def get_visible(session: Session, principal: Principal, task_id: uuid.UUID) -> SaiTask:
    """404 covers both "does not exist" and "not yours" so ids cannot be probed."""
    task = session.get(SaiTask, task_id)
    if (
        task is None
        or task.deleted_at is not None
        or task.org_id != principal.org_id
        or not principal.may_view(task.created_by, task.subject)
    ):
        raise ApiError(404, "NOT_FOUND", "task not found")
    return task


def get_owned(session: Session, principal: Principal, task_id: uuid.UUID) -> SaiTask:
    """Read plus the right to change it: only the user who enqueued the task.

    A caller whose subject scope lets them *see* the task may not cancel or
    retry somebody else's run.  Such a caller is treated as unauthorised for the
    mutation and gets the same 404 as any other unauthorised caller, so the
    response never tells an id-guesser that the task exists (spec AC4).
    """
    task = get_visible(session, principal, task_id)
    if task.created_by != principal.user_id:
        raise ApiError(404, "NOT_FOUND", "task not found")
    return task


def task_view(task: SaiTask) -> dict[str, object]:
    return {
        "id": str(task.id),
        "task_type": task.task_type,
        "subject": task.subject,
        "status": task.status,
        "progress": task.progress,
        "error_code": task.error_code,
        "output_version": task.output_version,
        "review_level": task.review_level,
        "attempts": task.attempts,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
    }
