"""Shared fixtures: a real, Alembic-migrated PostgreSQL 16 database and a real Redis.

Nothing is mocked at the infrastructure level.  ``scripts/test.sh`` starts both
locally; CI points DATABASE_URL / REDIS_URL at the service containers.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]

# No DSN literal lives in the repository: a test run takes it from the
# environment (CI service containers) or from the file scripts/pg_start.sh
# writes with a freshly generated password.
DSN_FILES = {"DATABASE_URL": ".pgdata/dsn", "REDIS_URL": ".redis-data/dsn"}


def require_dsn(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    candidate = ROOT / DSN_FILES[name]
    if candidate.exists():
        value = candidate.read_text(encoding="utf-8").strip()
        os.environ[name] = value
        return value
    raise RuntimeError(
        f"{name} is not set and {DSN_FILES[name]} does not exist; "
        "run `sh scripts/test.sh` (it starts PostgreSQL 16 and Redis) or export the two URLs"
    )


os.environ.setdefault("SAI_FAKE_LLM_DELAY_SECONDS", "0")

from app.db import reset_engine  # noqa: E402
from app.queueing import InMemoryQueue  # noqa: E402

ORG = uuid.UUID(int=1)
OTHER_ORG = uuid.UUID(int=2)
SITE = uuid.UUID(int=3)

PAYLOAD: dict[str, object] = {
    "company": "虚构会员企业甲",
    "instruction": "写一封招商邀请函",
}


def alembic_config():
    # Imported lazily so the offline suite needs nothing but pytest.
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    require_dsn("DATABASE_URL")
    # Start from an empty schema so the migration itself is exercised.
    bootstrap = create_engine(os.environ["DATABASE_URL"])
    with bootstrap.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    bootstrap.dispose()

    from alembic import command

    command.upgrade(alembic_config(), "head")

    eng = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True, pool_size=10, max_overflow=10)
    yield eng
    eng.dispose()


@pytest.fixture()
def session(engine: Engine) -> Iterator[Session]:
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE sai_task, sai_task_event CASCADE"))
    reset_engine()
    with Session(engine) as sess:
        yield sess


@pytest.fixture()
def queue() -> InMemoryQueue:
    return InMemoryQueue()


@pytest.fixture()
def redis_connection():
    import redis

    require_dsn("REDIS_URL")
    client = redis.Redis.from_url(os.environ["REDIS_URL"])
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


@pytest.fixture()
def frozen_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spec's "shorten the deadline in test config" knob."""
    monkeypatch.setenv("SAI_TASK_DEADLINE_SECONDS", "0.05")


@pytest.fixture()
def settings_snapshot() -> Iterator[None]:
    before = {key: os.environ.get(key) for key in list(os.environ) if key.startswith("SAI_")}
    yield
    for key in [key for key in os.environ if key.startswith("SAI_")]:
        if key not in before:
            os.environ.pop(key, None)
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value



