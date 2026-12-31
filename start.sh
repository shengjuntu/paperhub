#!/usr/bin/env sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export PYTHONUTF8=1
if [ -x "$ROOT/.venv/bin/python" ]; then
  exec "$ROOT/.venv/bin/python" "$ROOT/scripts/launch.py" "$@"
fi
exec "${PAPERHUB_PYTHON:-python3}" "$ROOT/scripts/launch.py" "$@"
