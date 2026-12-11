"""Domain service: idempotent enqueue, retry, cancel and visibility rules."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config
from app.errors import ApiError
from app.handlers import HANDLERS
from app.iam import Principal
from app.models import ACTIVE_STATUSES, SaiTask, SaiTaskEvent, utcnow

MAX_ATTEMPTS = 3
RETRYABLE_STATUSES = ("failed", "cancelled")
CANCELLABLE_STATUSES = ("queued", "running")


def input_hash(task_type: str, payload: Mapping[str, object]) -> str:
    """Stable digest of (task_type, input); key order and whitespace do not matter."""
    canonical = json.dumps({"task_type": task_type, "payload": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_event(
    session: Session,
    task: SaiTask,
    from_status: str | None,
    to_status: str,
    *,
    actor: str,
    detail: str | None = None,
) -> None:
    session.add(
        SaiTaskEvent(
            org_id=task.org_id,
            task_id=task.id,
            from_status=from_status,
            to_status=to_status,
            detail=detail,
            created_by=actor,
        )
    )


def find_active(session: Session, org_id: uuid.UUID, digest: str) -> SaiTask | None:
    return session.scalars(
        select(SaiTask).where(
            SaiTask.org_id == org_id,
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
    """Create a queued task unless an identical one is still active.

    Returns ``(task, created)``.  The caller commits and pushes to the queue, so
    a job never reaches Redis before its row is durable.
    """
    if task_type not in HANDLERS:
        raise ApiError(422, "UNKNOWN_TASK_TYPE", f"task_type must be one of {sorted(HANDLERS)}")
    if len(json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")) > config.max_input_bytes():
        raise ApiError(413, "INPUT_TOO_LARGE", f"input exceeds {config.max_input_bytes()} bytes")

    digest = input_hash(task_type, payload)
    existing = find_active(session, org_id, digest)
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
        # inserted the same (org, input_hash) first.
        with session.begin_nested():
            session.add(task)
        record_event(session, task, None, "queued", actor=actor)
    except IntegrityError:
        existing = find_active(session, org_id, digest)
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
    if task.status not in RETRYABLE_STATUSES:
        raise ApiError(409, "NOT_RETRYABLE", "only failed or cancelled tasks can be retried")
    if task.attempts >= MAX_ATTEMPTS:
        raise ApiError(409, "ATTEMPTS_EXHAUSTED", f"attempts are capped at {MAX_ATTEMPTS}")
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
    if task.status not in CANCELLABLE_STATUSES:
        raise ApiError(409, "NOT_CANCELLABLE", "only queued or running tasks can be cancelled")
    previous = task.status
    task.status = "cancelled"
    task.finished_at = utcnow()
    task.updated_at = utcnow()
    record_event(session, task, previous, "cancelled", actor=actor, detail="manual cancel")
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
