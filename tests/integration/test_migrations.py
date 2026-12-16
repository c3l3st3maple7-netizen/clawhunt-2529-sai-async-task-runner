"""Migrations: the schema is produced by Alembic, not by create_all.

A throw-away database is created so the round trip cannot damage the test data.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert, inspect, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
SCRATCH_DB = "sai_migration_check"
UPGRADE_PATH_DB = "sai_migration_upgrade_path"


def _urls(*, database: str = SCRATCH_DB) -> tuple[str, str]:
    base = make_url(os.environ["DATABASE_URL"])
    admin = base.set(database="postgres")
    scratch = base.set(database=database)
    return admin.render_as_string(hide_password=False), scratch.render_as_string(hide_password=False)


def alembic(*args: str, database_url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": database_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.fixture(scope="module")
def scratch_database():
    admin_url, scratch_url = _urls()
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{SCRATCH_DB}"'))
    admin.dispose()
    yield scratch_url
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture(scope="module")
def migrated(scratch_database: str) -> str:
    result = alembic("upgrade", "head", database_url=scratch_database)
    assert result.returncode == 0, result.stdout + result.stderr
    return scratch_database


def test_upgrade_creates_the_documented_schema(migrated: str) -> None:
    engine = create_engine(migrated)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"sai_task", "sai_task_event", "alembic_version"} <= tables

    columns = {column["name"] for column in inspector.get_columns("sai_task")}
    assert {
        "id",
        "org_id",
        "site_id",
        "task_type",
        "subject",
        "input_hash",
        "payload",
        "status",
        "progress",
        "error_code",
        "output_version",
        "review_level",
        "attempts",
        "created_by",
        "created_at",
        "updated_at",
        "deleted_at",
        "started_at",
        "finished_at",
    } <= columns

    indexes = {index["name"]: index for index in inspector.get_indexes("sai_task")}
    active = indexes["uq_sai_task_active_input"]
    assert active["unique"] is True
    assert active["column_names"] == ["org_id", "created_by", "input_hash"]

    event_columns = {column["name"] for column in inspector.get_columns("sai_task_event")}
    assert {
        "id",
        "org_id",
        "site_id",
        "task_id",
        "from_status",
        "to_status",
        "detail",
        "created_by",
        "created_at",
        "updated_at",
        "deleted_at",
    } <= event_columns

    with engine.connect() as conn:
        predicate = conn.execute(
            text("SELECT pg_get_expr(indpred, indrelid) FROM pg_index WHERE indexrelid = 'uq_sai_task_active_input'::regclass")
        ).scalar_one()
    assert "status" in predicate and "deleted_at" in predicate
    engine.dispose()


def test_alembic_check_reports_no_drift(migrated: str) -> None:
    result = alembic("check", database_url=migrated)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No new upgrade operations detected" in result.stdout + result.stderr


def test_upgrading_an_existing_0001_database_backfills_the_event_rows() -> None:
    """A database that already ran 0001 upgrades cleanly and keeps its audit trail."""
    admin_url, scratch_url = _urls(database=UPGRADE_PATH_DB)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{UPGRADE_PATH_DB}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{UPGRADE_PATH_DB}"'))
    admin.dispose()
    try:
        first = alembic("upgrade", "0001_sai_task", database_url=scratch_url)
        assert first.returncode == 0, first.stdout + first.stderr

        engine = create_engine(scratch_url)
        site = "33333333-3333-3333-3333-333333333333"
        task = "44444444-4444-4444-4444-444444444444"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sai_task (id, org_id, site_id, task_type, subject, input_hash, payload, status,"
                    " progress, review_level, attempts, created_by, created_at, updated_at)"
                    " VALUES (:task, :org, :site, 'invite_draft', 'invite', repeat('b', 64), '{}'::jsonb,"
                    " 'queued', 0, 'L1', 0, 'kim', now(), now())"
                ),
                {"task": task, "org": "22222222-2222-2222-2222-222222222222", "site": site},
            )
            conn.execute(
                text(
                    "INSERT INTO sai_task_event (id, org_id, task_id, from_status, to_status, created_by, created_at)"
                    " VALUES (gen_random_uuid(), :org, :task, NULL, 'queued', 'kim', now())"
                ),
                {"task": task, "org": "22222222-2222-2222-2222-222222222222"},
            )
        engine.dispose()

        up = alembic("upgrade", "head", database_url=scratch_url)
        assert up.returncode == 0, up.stdout + up.stderr

        engine = create_engine(scratch_url)
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT site_id, created_at, updated_at, deleted_at FROM sai_task_event")
            ).one()
        engine.dispose()
        assert str(row.site_id) == site, "site_id must follow the task it belongs to"
        assert row.updated_at == row.created_at
        assert row.deleted_at is None

        check = alembic("check", database_url=scratch_url)
        assert check.returncode == 0, check.stdout + check.stderr
        assert "No new upgrade operations detected" in check.stdout + check.stderr
    finally:
        admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{UPGRADE_PATH_DB}" WITH (FORCE)'))
        admin.dispose()


def test_downgrade_and_upgrade_round_trip(migrated: str) -> None:
    down = alembic("downgrade", "base", database_url=migrated)
    assert down.returncode == 0, down.stdout + down.stderr
    engine = create_engine(migrated)
    assert "sai_task" not in inspect(engine).get_table_names()
    engine.dispose()

    up = alembic("upgrade", "head", database_url=migrated)
    assert up.returncode == 0, up.stdout + up.stderr
    engine = create_engine(migrated)
    assert "sai_task" in inspect(engine).get_table_names()
    engine.dispose()


def test_constraints_are_enforced_by_the_database(migrated: str) -> None:
    from sqlalchemy.exc import IntegrityError

    engine = create_engine(migrated)
    from app.models import SaiTask

    with engine.begin() as conn:
        conn.execute(text("TRUNCATE sai_task CASCADE"))
    with engine.connect() as conn, pytest.raises(IntegrityError):
        conn.execute(
            insert(SaiTask).values(
                id="11111111-1111-1111-1111-111111111111",
                org_id="22222222-2222-2222-2222-222222222222",
                task_type="invite_draft",
                subject="invite",
                input_hash="x" * 64,
                payload={},
                status="queued",
                progress=101,  # out of range
                review_level="L1",
                attempts=0,
                created_by="kim",
            )
        )
    engine.dispose()
