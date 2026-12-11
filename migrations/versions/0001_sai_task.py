"""sai_task and sai_task_event

Revision ID: 0001_sai_task
Revises:
Create Date: 2026-12-11

Schema for the 招商 AI async task executor.  The partial unique index is the
database-level half of the idempotency rule: at most one *active* task per
(org_id, input_hash).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_sai_task"
down_revision = None
branch_labels = None
depends_on = None

ACTIVE_INPUT_PREDICATE = "deleted_at IS NULL AND status IN ('queued','running','in_review')"


def upgrade() -> None:
    op.create_table(
        "sai_task",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("site_id", sa.UUID(), nullable=True),
        sa.Column("task_type", sa.String(length=40), nullable=False),
        sa.Column("subject", sa.String(length=120), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="queued", nullable=False),
        sa.Column("progress", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error_code", sa.String(length=32), nullable=True),
        sa.Column("output_version", sa.Integer(), nullable=True),
        sa.Column("review_level", sa.String(length=8), server_default="L1", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued','running','in_review','completed','failed','cancelled')",
            name="ck_sai_task_status",
        ),
        sa.CheckConstraint("progress >= 0 AND progress <= 100", name="ck_sai_task_progress_range"),
        sa.CheckConstraint("attempts >= 0", name="ck_sai_task_attempts_non_negative"),
        sa.CheckConstraint("review_level IN ('L1','L2','L3')", name="ck_sai_task_review_level"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sai_task_org_creator", "sai_task", ["org_id", "created_by", "created_at"])
    op.create_index("ix_sai_task_org_status", "sai_task", ["org_id", "status"])
    op.create_index(
        "uq_sai_task_active_input",
        "sai_task",
        ["org_id", "input_hash"],
        unique=True,
        postgresql_where=sa.text(ACTIVE_INPUT_PREDICATE),
    )

    op.create_table(
        "sai_task_event",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("org_id", sa.UUID(), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("from_status", sa.String(length=16), nullable=True),
        sa.Column("to_status", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["sai_task.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sai_task_event_task", "sai_task_event", ["task_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_sai_task_event_task", table_name="sai_task_event")
    op.drop_table("sai_task_event")
    op.drop_index(
        "uq_sai_task_active_input",
        table_name="sai_task",
        postgresql_where=sa.text(ACTIVE_INPUT_PREDICATE),
    )
    op.drop_index("ix_sai_task_org_status", table_name="sai_task")
    op.drop_index("ix_sai_task_org_creator", table_name="sai_task")
    op.drop_table("sai_task")
