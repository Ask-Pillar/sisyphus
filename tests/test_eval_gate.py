"""Tests for the eval regression gate."""

import json

from sisyphus.eval_gate import evaluate, format_report


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_gate_passes_when_metrics_above_floor(tmp_path):
    _write(tmp_path / "evals" / "gates.json", {
        "private": {"file": "r.json", "metrics": {"hit_at_k": {"min": 0.9}}},
    })
    _write(tmp_path / "evals" / "r.json", {"summary": {"hit_at_k": 0.95}})
    result = evaluate(tmp_path)
    assert result["ok"] is True
    assert "GATE: PASS" in format_report(result)


def test_gate_fails_on_regression_or_missing_metric(tmp_path):
    _write(tmp_path / "evals" / "gates.json", {
        "private": {"file": "r.json", "metrics": {"hit_at_k": {"min": 0.9}, "mrr": {"min": 0.5}}},
    })
    _write(tmp_path / "evals" / "r.json", {"summary": {"hit_at_k": 0.85}})
    result = evaluate(tmp_path)
    assert result["ok"] is False
    failed = {c["metric"] for c in result["checks"] if not c["ok"]}
    assert failed == {"hit_at_k", "mrr"}
    assert "GATE: FAIL" in format_report(result)


def test_gate_reports_missing_config(tmp_path):
    result = evaluate(tmp_path)
    assert result["ok"] is False and "gate config not found" in result["error"]
