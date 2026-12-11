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


def _urls() -> tuple[str, str]:
    base = make_url(os.environ["DATABASE_URL"])
    admin = base.set(database="postgres")
    scratch = base.set(database=SCRATCH_DB)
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
    assert active["column_names"] == ["org_id", "input_hash"]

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
