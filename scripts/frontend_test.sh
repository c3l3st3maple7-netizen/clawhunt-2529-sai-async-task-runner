#!/bin/sh
# Front-end unit tests for pollSaiTask (Vitest, Node 20+).
set -eu
cd "$(dirname "$0")/../frontend"
if [ ! -d node_modules ]; then
  npm ci --no-audit --no-fund >/dev/null
fi
npx vitest run --reporter=verbose
