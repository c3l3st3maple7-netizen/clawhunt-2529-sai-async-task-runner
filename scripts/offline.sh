#!/bin/sh
# Offline gate: no PostgreSQL, no Redis, no network. Everything here must pass on
# a machine that only has Python 3.11+ and this checkout.
set -eu
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}

echo "== offline unit tests (rules, deadline, identity, offline flow)"
"$PY" -m pytest tests/offline -q
echo "== deterministic offline demonstration"
"$PY" scripts/offline_demo.py
