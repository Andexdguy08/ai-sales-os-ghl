#!/usr/bin/env bash
# Start the AI Sales OS demo. Usage: ./run.sh [--reset]
# PORT (default 8091), HOST (default 127.0.0.1). With no credentials it runs fully mocked/simulated.
set -euo pipefail
cd "$(dirname "$0")"
PY=python3
[ -x .venv/bin/python ] && PY=.venv/bin/python
if [ "${1:-}" = "--reset" ]; then
  "$PY" -m app.seed
fi
exec "$PY" -m uvicorn app.main:app --host "${HOST:-127.0.0.1}" --port "${PORT:-8091}" --log-level "${LOG_LEVEL:-warning}"
