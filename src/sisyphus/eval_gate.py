"""Regression gate over eval result summaries.

`evals/gates.json` lists, per benchmark, result files and minimum metric values
(regression floors). The gate fails (exit code 1) when a metric is missing or
falls below its floor; use it in CI or after changing retrieval/context code.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


def evaluate(repo_root: Path, gates_path: Optional[Path] = None) -> Dict[str, Any]:
    root = Path(repo_root)
    gates_file = Path(gates_path) if gates_path else root / "evals" / "gates.json"
    if not gates_file.exists():
        return {"ok": False, "checks": [], "error": f"gate config not found: {gates_file}"}
    try:
        config = json.loads(gates_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "checks": [], "error": f"invalid gate config: {exc}"}
    checks: List[Dict[str, Any]] = []
    for name, spec in config.items():
        if not isinstance(spec, dict):
            continue
        result_file = root / "evals" / str(spec.get("file", ""))
        summary: Dict[str, Any] = {}
        if result_file.exists():
            try:
                summary = json.loads(result_file.read_text(encoding="utf-8")).get("summary") or {}
            except Exception:
                summary = {}
        for metric, rule in (spec.get("metrics") or {}).items():
            minimum = rule.get("min") if isinstance(rule, dict) else rule
            value = summary.get(metric)
            ok = isinstance(value, (int, float)) and minimum is not None and value >= minimum
            checks.append({
                "name": name, "file": spec.get("file", ""), "metric": metric,
                "value": value, "min": minimum, "ok": bool(ok),
            })
    return {"ok": all(c["ok"] for c in checks) if checks else False, "checks": checks}


def format_report(result: Dict[str, Any]) -> str:
    if result.get("error"):
        return f"GATE: ERROR — {result['error']}"
    lines = []
    for c in result.get("checks", []):
        status = "PASS" if c["ok"] else "FAIL"
        value = "missing" if c["value"] is None else f"{c['value']:.4f}"
        lines.append(f"[{status}] {c['name']} · {c['metric']} = {value} (min {c['min']})")
    lines.append("GATE: " + ("PASS" if result.get("ok") else "FAIL"))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None, default_root: Optional[Path] = None) -> int:
    parser = argparse.ArgumentParser(description="Eval regression gate")
    parser.add_argument("--repo-root", default=None, help="repository root (contains evals/)")
    parser.add_argument("--gates", default=None, help="gate config JSON (default: evals/gates.json)")
    parser.add_argument("--json", action="store_true", help="print JSON result")
    args = parser.parse_args(argv)
    root = Path(args.repo_root) if args.repo_root else (default_root or Path.cwd())
    result = evaluate(root, Path(args.gates) if args.gates else None)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_report(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
