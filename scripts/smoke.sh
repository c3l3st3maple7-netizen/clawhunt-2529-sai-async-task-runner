#!/bin/sh
# Real HTTP smoke test against a live uvicorn process (not the ASGI test client)
# plus a real RQ worker run.  Starts PostgreSQL 16 and Redis if DATABASE_URL /
# REDIS_URL are not already set, then cleans up.
set -eu
cd "$(dirname "$0")/.."
PORT=${SMOKE_PORT:-8099}
ORG="00000000-0000-0000-0000-000000000001"
BASE="http://127.0.0.1:$PORT"
RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)-$$
# No gateway secret in this demo: the unsigned principal stub must be opted into
# explicitly, exactly like a deployment would have to.
SAI_ENV=development
SAI_ALLOW_UNSIGNED_PRINCIPAL=true
export SAI_ENV SAI_ALLOW_UNSIGNED_PRINCIPAL
BODY=$(printf '{"task_type":"invite_draft","subject":"invite","input":{"company":"虚构会员企业甲","instruction":"写一封招商邀请函 %s"}}' "$RUN_ID")

if [ -z "${DATABASE_URL:-}" ]; then
  PG_DATA=${PG_DATA:-} sh scripts/pg_start.sh >/dev/null
  DATABASE_URL=$(cat .pgdata/dsn)
  export DATABASE_URL
fi
if [ -z "${REDIS_URL:-}" ]; then
  sh scripts/redis_start.sh >/dev/null
  REDIS_URL=$(cat .redis-data/dsn)
  export REDIS_URL
fi

cleanup() {
  kill "$SERVER" 2>/dev/null || true
  sh scripts/redis_stop.sh >/dev/null 2>&1 || true
  sh scripts/pg_stop.sh >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

python3 -m alembic upgrade head >/dev/null
python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --log-level warning &
SERVER=$!
i=0
while [ "$i" -lt 100 ]; do
  if curl -sf "$BASE/healthz" >/dev/null 2>&1; then break; fi
  i=$((i + 1))
  sleep 0.1
done

echo "# POST /api/sai/tasks — three identical requests (AC1)"
for _ in 1 2 3; do
  curl -s -X POST "$BASE/api/sai/tasks" -H 'Content-Type: application/json' \
    -H 'X-User-Id: kim' -H "X-Org-Id: $ORG" -d "$BODY"
  echo
done

TASK=$(curl -s -X POST "$BASE/api/sai/tasks" -H 'Content-Type: application/json' \
  -H 'X-User-Id: kim' -H "X-Org-Id: $ORG" -d "$BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["task_id"])')

echo "# GET before the worker runs"
curl -s "$BASE/api/sai/tasks/$TASK" -H 'X-User-Id: kim' -H "X-Org-Id: $ORG"; echo

echo "# python -m app.worker --burst"
python3 -m app.worker --burst 2>&1 | tail -2

echo "# GET after the worker ran"
curl -s "$BASE/api/sai/tasks/$TASK" -H 'X-User-Id: kim' -H "X-Org-Id: $ORG"; echo

echo "# GET the same task as another user -> 404 (AC4)"
curl -s -o /dev/null -w 'HTTP %{http_code}\n' "$BASE/api/sai/tasks/$TASK" -H 'X-User-Id: park' -H "X-Org-Id: $ORG"

SECOND=$(curl -s -X POST "$BASE/api/sai/tasks" -H 'Content-Type: application/json' \
  -H 'X-User-Id: kim' -H "X-Org-Id: $ORG" \
  -d "$(printf '%s' "$BODY" | sed 's/邀请函 /邀请函（取消用） /')" | python3 -c 'import json,sys; print(json.load(sys.stdin)["task_id"])')
echo "# POST /api/sai/tasks/$SECOND/cancel"
curl -s -X POST "$BASE/api/sai/tasks/$SECOND/cancel" -H 'X-User-Id: kim' -H "X-Org-Id: $ORG"; echo
echo "# POST the same cancel again -> 409"
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$BASE/api/sai/tasks/$SECOND/cancel" -H 'X-User-Id: kim' -H "X-Org-Id: $ORG"

echo "# POST /api/sai/tasks/$TASK/retry on an in_review task -> 409"
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$BASE/api/sai/tasks/$TASK/retry" -H 'X-User-Id: kim' -H "X-Org-Id: $ORG"

echo "# GET /healthz"
curl -s "$BASE/healthz"; echo
