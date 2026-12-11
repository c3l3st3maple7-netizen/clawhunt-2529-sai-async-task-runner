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
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://postgres:sai_local_dev@127.0.0.1:55432/sai")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:55579/0")
os.environ.setdefault("SAI_FAKE_LLM_DELAY_SECONDS", "0")

from app import config  # noqa: E402
from app.db import reset_engine  # noqa: E402
from app.queueing import InMemoryQueue  # noqa: E402

ORG = uuid.UUID(int=1)
OTHER_ORG = uuid.UUID(int=2)
SITE = uuid.UUID(int=3)

PAYLOAD: dict[str, object] = {
    "company": "虚构会员企业甲",
    "instruction": "写一封招商邀请函",
}


def alembic_config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    # Start from an empty schema so the migration itself is exercised.
    bootstrap = create_engine(os.environ["DATABASE_URL"])
    with bootstrap.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    bootstrap.dispose()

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


def build_config() -> str:
    return config.database_url()
