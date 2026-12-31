#!/bin/bash
# Run the Sisyphus auto-learning pipeline (used by launchd / cron / manual runs).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${SISYPHUS_PYTHON:-/Library/Frameworks/Python.framework/Versions/3.14/bin/python3}"
cd "$ROOT"
# Prefer ~/.omo/llm.json over possibly stale shell env (exported without printing secrets).
if [ -f "$HOME/.omo/llm.json" ]; then
  eval "$("$PY" - <<'PY'
import json, pathlib, shlex
cfg = json.loads((pathlib.Path.home() / ".omo" / "llm.json").read_text(encoding="utf-8"))
for key, field in (("SISYPHUS_LLM_API_KEY", "api_key"), ("SISYPHUS_LLM_BASE_URL", "base_url"), ("SISYPHUS_LLM_MODEL", "model")):
    value = cfg.get(field)
    if value:
        print(f"export {key}={shlex.quote(str(value))}")
PY
)"
fi
PYTHONPATH="$ROOT/src" "$PY" -m sisyphus.memory.auto_learn "$@"
