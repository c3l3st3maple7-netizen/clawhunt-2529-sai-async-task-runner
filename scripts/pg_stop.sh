#!/bin/sh
# Stop the local PostgreSQL cluster started by pg_start.sh.
set -eu
cd "$(dirname "$0")/.."
if [ -z "${PG_BIN:-}" ]; then
  if command -v pg_ctl >/dev/null 2>&1; then
    PG_BIN=$(dirname "$(command -v pg_ctl)")
  elif [ -x ../.pg16/root/bin/pg_ctl ]; then
    PG_BIN=$(cd ../.pg16/root/bin && pwd)
  else
    exit 0
  fi
fi
PG_LIB=${PG_LIB:-$(dirname "$PG_BIN")/lib}
BASE=${PG_BASE:-$PWD/.pgdata}
DATA=${PG_DATA:-$BASE/data}
export LD_LIBRARY_PATH="$PG_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
"$PG_BIN/pg_ctl" -D "$DATA" -m fast -w -t 20 stop >/dev/null 2>&1 || true
