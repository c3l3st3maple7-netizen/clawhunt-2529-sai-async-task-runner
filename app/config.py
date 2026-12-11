"""Runtime configuration.

Every value is read from the process environment; nothing that looks like a
credential is stored in the repository.  The defaults below are local
development placeholders for the QA database and a throw-away Redis instance.
"""

from __future__ import annotations

import os

_DEFAULTS: dict[str, str] = {
    "DATABASE_URL": "postgresql+psycopg://postgres:sai_local_dev@127.0.0.1:55432/sai",
    "REDIS_URL": "redis://127.0.0.1:55579/0",
    "SAI_QUEUE_NAME": "sai",
    "SAI_MAX_CONCURRENCY_PER_ORG": "4",
    "SAI_TASK_DEADLINE_SECONDS": "180",
    "SAI_JOB_TIMEOUT_SECONDS": "240",
    "SAI_REQUEUE_DELAY_SECONDS": "2",
    "SAI_MAX_INPUT_BYTES": "65536",
    "SAI_FAKE_LLM_DELAY_SECONDS": "0",
}


def get(name: str) -> str:
    """Return the environment value, falling back to the documented default."""
    return os.environ.get(name, _DEFAULTS[name])


def database_url() -> str:
    return get("DATABASE_URL")


def redis_url() -> str:
    return get("REDIS_URL")


def queue_name() -> str:
    return get("SAI_QUEUE_NAME")


def max_concurrency_per_org() -> int:
    """Per-organisation ceiling on concurrently *running* tasks (spec: default 4)."""
    return int(get("SAI_MAX_CONCURRENCY_PER_ORG"))


def task_deadline_seconds() -> float:
    """Hard wall-clock budget for one task (spec: 180 s)."""
    return float(get("SAI_TASK_DEADLINE_SECONDS"))


def job_timeout_seconds() -> int:
    """RQ's own job timeout; kept above the task deadline so our deadline fires first."""
    return int(get("SAI_JOB_TIMEOUT_SECONDS"))


def requeue_delay_seconds() -> float:
    return float(get("SAI_REQUEUE_DELAY_SECONDS"))


def max_input_bytes() -> int:
    return int(get("SAI_MAX_INPUT_BYTES"))


def fake_llm_delay_seconds() -> float:
    return float(get("SAI_FAKE_LLM_DELAY_SECONDS"))
