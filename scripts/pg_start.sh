#!/bin/sh
# Start a self-contained PostgreSQL 16 cluster on 127.0.0.1 with SCRAM password auth
# over TCP and write its DSN to .pgdata/dsn.
# Set PG_BIN/PG_PORT/PG_DB if the defaults do not fit; CI provides a service container
# instead, so this script is only used for local runs.
set -eu
cd "$(dirname "$0")/.."

if [ -z "${PG_BIN:-}" ]; then
  if command -v pg_ctl >/dev/null 2>&1; then
    PG_BIN=$(dirname "$(command -v pg_ctl)")
  elif [ -x ../.pg16/root/bin/pg_ctl ]; then
    PG_BIN=$(cd ../.pg16/root/bin && pwd)
  else
    echo "pg_ctl not found: install PostgreSQL 16 or set PG_BIN" >&2
    exit 1
  fi
fi
PG_LIB=${PG_LIB:-$(dirname "$PG_BIN")/lib}
PORT=${PG_PORT:-55432}
DB=${PG_DB:-sai}
USER_=${PG_USER:-postgres}
PASS=${PG_PASSWORD:-sai_local_dev}
BASE=${PG_BASE:-$PWD/.pgdata}
DATA=${PG_DATA:-$BASE/data}
TEMPLATE=${PG_TEMPLATE:-../.pgt/data}

export LD_LIBRARY_PATH="$PG_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
mkdir -p "$BASE/sock" "$BASE/run"
if [ ! -s "$DATA/PG_VERSION" ]; then
  rm -rf "$DATA"
  printf '%s' "$PASS" > "$BASE/run/pw"
  if ! "$PG_BIN/initdb" -D "$DATA" -U "$USER_" --auth-host=scram-sha-256 \
      --auth-local=scram-sha-256 --pwfile="$BASE/run/pw" -E UTF8 --locale=C >"$BASE/initdb.log" 2>&1; then
    # Sandboxes without a passwd entry for the current uid cannot run initdb;
    # fall back to a pristine cluster template and set the password after start.
    [ -d "$TEMPLATE" ] || { echo "initdb failed and no template at $TEMPLATE" >&2; cat "$BASE/initdb.log" >&2; exit 1; }
    cp -a "$TEMPLATE" "$DATA"
  fi
  rm -f "$BASE/run/pw"
fi
rm -f "$DATA/postmaster.pid"
"$PG_BIN/pg_ctl" -D "$DATA" -o "-p $PORT -k $BASE/sock -c listen_addresses=127.0.0.1 \
  -c fsync=off -c max_connections=100 -c password_encryption=scram-sha-256" \
  -l "$BASE/server.log" -w -t 60 start >/dev/null

# Local socket connections are trusted (`local ... trust`), which lets the script
# set the TCP password without knowing the previous one.  No psql binary is
# assumed: psycopg is already a project dependency.
python3 - "$BASE/sock" "$PORT" "$USER_" "$PASS" "$DB" <<'PY'
import sys

import psycopg
from psycopg import sql

sock_dir, port, user, password, db = sys.argv[1:6]
with psycopg.connect(host=sock_dir, port=int(port), user=user, dbname="postgres", autocommit=True) as conn:
    conn.execute(sql.SQL("ALTER USER {} PASSWORD {}").format(sql.Identifier(user), sql.Literal(password)))
    exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,)).fetchone()
    if not exists:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
with psycopg.connect(host="127.0.0.1", port=int(port), user=user, password=password, dbname=db) as conn:
    print(conn.execute("SELECT version()").fetchone()[0])
PY
printf 'postgresql+psycopg://%s:%s@127.0.0.1:%s/%s' "$USER_" "$PASS" "$PORT" "$DB" > "$BASE/dsn"
