"""Runtime configuration.

Nothing secret lives in the repository: DATABASE_URL, REDIS_URL and the
gateway HMAC secret are read from the process environment, and a missing
required value fails fast instead of falling back to a built-in default.
Local development obtains its throw-away DSN from the scripts, which generate a
random password per run and write it to a git-ignored file.
"""

from __future__ import annotations

import os

DEFAULTS: dict[str, str] = {
    "SAI_QUEUE_NAME": "sai",
    "SAI_MAX_CONCURRENCY_PER_ORG": "4",
    "SAI_TASK_DEADLINE_SECONDS": "180",
    "SAI_JOB_TIMEOUT_SECONDS": "240",
    "SAI_REQUEUE_DELAY_SECONDS": "2",
    "SAI_MAX_INPUT_BYTES": "65536",
    "SAI_FAKE_LLM_DELAY_SECONDS": "0",
    "SAI_PRINCIPAL_MAX_SKEW_SECONDS": "300",
}


class ConfigurationError(RuntimeError):
    """A required environment variable is missing."""


def get(name: str) -> str:
    """Return the environment value, falling back to a non-secret default."""
    try:
        return os.environ[name]
    except KeyError:
        try:
            return DEFAULTS[name]
        except KeyError as exc:
            raise ConfigurationError(f"{name} must be set in the environment") from exc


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


def gateway_hmac_secret() -> bytes | None:
    """Shared secret the API gateway signs principal headers with.

    Missing means requests cannot be authenticated at all unless the operator
    explicitly opts into the unsigned integration stub — see
    ``allow_unsigned_principal``.
    """
    value = os.environ.get("SAI_GATEWAY_HMAC_SECRET")
    if not value:
        return None
    return value.encode("utf-8")


def environment() -> str:
    """Deployment environment. Defaults to ``production`` on purpose.

    The unsigned principal stub is only honoured outside production, so a process
    that never said which environment it runs in is treated as production.
    """
    return os.environ.get("SAI_ENV", "production").strip().lower()


def is_production() -> bool:
    return environment() == "production"


def allow_unsigned_principal() -> bool:
    """Explicit opt-in for the pre-IAM header stub (``SAI_ALLOW_UNSIGNED_PRINCIPAL``).

    Defaults to false: an operator who forgets the HMAC secret gets a service that
    refuses principals, not one that trusts any caller.
    """
    return os.environ.get("SAI_ALLOW_UNSIGNED_PRINCIPAL", "").strip().lower() in {"1", "true", "yes"}


def principal_max_skew_seconds() -> int:
    return int(get("SAI_PRINCIPAL_MAX_SKEW_SECONDS"))
