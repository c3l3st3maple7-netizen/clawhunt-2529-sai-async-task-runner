#!/bin/sh
# Full backend gate: real PostgreSQL 16 (TCP + SCRAM) + real Redis, then
# alembic -> ruff -> mypy -> pytest.
# In CI the service containers are already running: export DATABASE_URL and
# REDIS_URL and the local clusters are not started.
set -eu
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}

if [ -z "${DATABASE_URL:-}" ]; then
  sh scripts/pg_start.sh
  DATABASE_URL=$(cat .pgdata/dsn)
  export DATABASE_URL
  trap 'sh scripts/pg_stop.sh >/dev/null 2>&1 || true' EXIT INT TERM
fi
if [ -z "${REDIS_URL:-}" ]; then
  sh scripts/redis_start.sh
  REDIS_URL=$(cat .redis-data/dsn)
  export REDIS_URL
  trap 'sh scripts/redis_stop.sh >/dev/null 2>&1 || true; sh scripts/pg_stop.sh >/dev/null 2>&1 || true' EXIT INT TERM
fi

echo "== alembic upgrade head"
"$PY" -m alembic upgrade head
echo "== alembic check"
"$PY" -m alembic check
echo "== ruff"
"$PY" -m ruff check --force-exclude app tests migrations scripts
echo "== mypy"
"$PY" -m mypy app tests migrations scripts
echo "== pytest"
"$PY" -m pytest "$@"
