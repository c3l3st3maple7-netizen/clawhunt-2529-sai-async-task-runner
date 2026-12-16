"""sai_task_event unified columns + per-creator idempotency

Revision ID: 0002_event_columns
Revises: 0001_sai_task
Create Date: 2026-12-17

Two review fixes in one revision, because both are schema-level:

1. ``sai_task_event`` is a business table too, so it carries the unified column
   set: id, org_id, site_id, created_at, created_by, updated_at, deleted_at.
   The three missing columns are added; existing rows are backfilled from their
   task (site_id) and their own creation time (updated_at), then the temporary
   server default is dropped so the column is written by the application.

2. The partial unique index that enforces "one active task per input" moves from
   (org_id, input_hash) to (org_id, created_by, input_hash).  Without the
   creator a second user in the same organisation would be handed the first
   user's task id and then get 404 on it, so his own submission could never be
   read back.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_event_columns"
down_revision = "0001_sai_task"
branch_labels = None
depends_on = None

ACTIVE_INPUT_PREDICATE = "deleted_at IS NULL AND status IN ('queued','running','in_review')"


def upgrade() -> None:
    op.add_column("sai_task_event", sa.Column("site_id", sa.UUID(), nullable=True))
    op.add_column(
        "sai_task_event",
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.add_column("sai_task_event", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE sai_task_event AS event "
        "SET site_id = task.site_id, updated_at = event.created_at "
        "FROM sai_task AS task WHERE task.id = event.task_id"
    )
    op.alter_column("sai_task_event", "updated_at", server_default=None)

    op.drop_index("uq_sai_task_active_input", table_name="sai_task")
    op.create_index(
        "uq_sai_task_active_input",
        "sai_task",
        ["org_id", "created_by", "input_hash"],
        unique=True,
        postgresql_where=sa.text(ACTIVE_INPUT_PREDICATE),
    )


def downgrade() -> None:
    op.drop_index("uq_sai_task_active_input", table_name="sai_task")
    op.create_index(
        "uq_sai_task_active_input",
        "sai_task",
        ["org_id", "input_hash"],
        unique=True,
        postgresql_where=sa.text(ACTIVE_INPUT_PREDICATE),
    )
    op.drop_column("sai_task_event", "deleted_at")
    op.drop_column("sai_task_event", "updated_at")
    op.drop_column("sai_task_event", "site_id")
