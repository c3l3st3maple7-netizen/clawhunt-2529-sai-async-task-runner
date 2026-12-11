#!/bin/sh
# Stop the local Redis started by redis_start.sh.
set -eu
cd "$(dirname "$0")/.."
BASE=${REDIS_BASE:-$PWD/.redis-data}
if [ -s "$BASE/redis.pid" ]; then
  kill "$(cat "$BASE/redis.pid")" 2>/dev/null || true
  rm -f "$BASE/redis.pid"
fi
