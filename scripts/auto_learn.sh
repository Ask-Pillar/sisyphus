#!/bin/bash
# Run the Sisyphus auto-learning pipeline (used by launchd / cron).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${SISYPHUS_PYTHON:-/Library/Frameworks/Python.framework/Versions/3.14/bin/python3}"
cd "$ROOT"
PYTHONPATH="$ROOT/src" "$PY" -m sisyphus.memory.auto_learn "$@"
