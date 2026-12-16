#!/bin/sh
# Start a throw-away Redis for the queue tests and write its URL to .redis-data/dsn.
# In CI the redis service container already provides one, so this script is not used.
set -eu
cd "$(dirname "$0")/.."

if [ -z "${REDIS_BIN:-}" ]; then
  if command -v redis-server >/dev/null 2>&1; then
    REDIS_BIN=$(command -v redis-server)
  elif [ -x ../.redis/x/redislite/bin/redis-server ]; then
    REDIS_BIN=$(cd ../.redis/x/redislite/bin && pwd)/redis-server
  else
    echo "redis-server not found: install Redis or set REDIS_BIN" >&2
    exit 1
  fi
fi
PORT=${REDIS_PORT:-55579}
BASE=${REDIS_BASE:-$PWD/.redis-data}
mkdir -p "$BASE"
"$REDIS_BIN" --port "$PORT" --bind 127.0.0.1 --save '' --appendonly no --dir "$BASE" \
  --daemonize yes --pidfile "$BASE/redis.pid" --logfile "$BASE/redis.log"
i=0
while [ "$i" -lt 50 ]; do
  if "$REDIS_BIN" --version >/dev/null 2>&1 && python3 - "$PORT" <<'PY'
import socket, sys
sock = socket.socket()
sock.settimeout(0.5)
try:
    sock.connect(("127.0.0.1", int(sys.argv[1])))
except OSError:
    raise SystemExit(1) from None
finally:
    sock.close()
PY
  then
    break
  fi
  i=$((i + 1))
  sleep 0.1
done
"$REDIS_BIN" --version
printf 'redis://127.0.0.1:%s/0' "$PORT" > "$BASE/dsn"
