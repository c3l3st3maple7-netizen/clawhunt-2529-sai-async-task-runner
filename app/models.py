"""ORM model for the asynchronous AI task (the queue itself lives in Redis).

Unified platform conventions applied here: every business table carries
id(UUID), org_id, site_id, created_at, created_by, updated_at, deleted_at
(soft delete) — both sai_task and sai_task_event.  Amounts are out of scope
for this ticket.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

STATUSES = ("queued", "running", "in_review", "completed", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running", "in_review")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Base(DeclarativeBase):
    pass


class SaiTask(Base):
    __tablename__ = "sai_task"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','in_review','completed','failed','cancelled')",
            name="ck_sai_task_status",
        ),
        CheckConstraint("progress >= 0 AND progress <= 100", name="ck_sai_task_progress_range"),
        CheckConstraint("attempts >= 0", name="ck_sai_task_attempts_non_negative"),
        CheckConstraint("review_level IN ('L1','L2','L3')", name="ck_sai_task_review_level"),
        # At most one *active* task per (org, creator, input_hash): the
        # database-level half of the idempotency rule.  The creator is part of
        # the key because a user may only read tasks he started or whose subject
        # he may view; deduplicating across users would hand somebody else's
        # task id to a caller who then gets 404 on it.  Finished tasks are
        # outside the index, so the same input may be submitted again once the
        # previous task left the queued/running/in_review window.
        Index(
            "uq_sai_task_active_input",
            "org_id",
            "created_by",
            "input_hash",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND status IN ('queued','running','in_review')"),
        ),
        Index("ix_sai_task_org_status", "org_id", "status"),
        Index("ix_sai_task_org_creator", "org_id", "created_by", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    task_type: Mapped[str] = mapped_column(String(40), nullable=False)
    subject: Mapped[str] = mapped_column(String(120), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", server_default="queued")
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    output_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    review_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L1", server_default="L1")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    message: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SaiTaskEvent(Base):
    """Append-only trail of status transitions, useful for support and audits.

    Audit rows are written once and never updated in place, but they still carry
    the platform-wide column set (id, org_id, site_id, created_at, created_by,
    updated_at, deleted_at) so every business table has the same shape;
    ``updated_at`` starts equal to ``created_at`` and ``deleted_at`` stays NULL
    unless a retention job soft-deletes the trail.
    """

    __tablename__ = "sai_task_event"
    __table_args__ = (Index("ix_sai_task_event_task", "task_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    site_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sai_task.id", ondelete="CASCADE"), nullable=False
    )
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
