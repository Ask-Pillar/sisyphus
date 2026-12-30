#!/usr/bin/env python3
"""Sisyphus retrieval eval runner.

Usage:
    python3 evals/run_eval.py --memory-dir ~/.omo/memory --top-k 5
    python3 evals/run_eval.py --dataset evals/dataset.json --report docs/reports/eval-baseline.md

Metrics: Hit@k, MRR, abstain accuracy (noanswer queries must return []),
forbidden-id rate. Runs against a temporary copy so recall stats never touch
the real store.
"""
from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sisyphus.memory.store import MemoryStore  # noqa: E402
from sisyphus.memory.refined import RefinedStore  # noqa: E402
from sisyphus.memory.retrieval import ContextRetriever  # noqa: E402


def load_cases(path: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"]


def evaluate(memory_dir: Path, cases, top_k: int):
    tmp = Path(tempfile.mkdtemp(prefix="sisyphus-eval-"))
    mem = tmp / "memory"
    shutil.copytree(memory_dir, mem)
    store = MemoryStore(base_path=mem)
    refined = RefinedStore(base_path=mem)
    retriever = ContextRetriever(store, refined, subagent=None, tree=None)

    rows = []
    latencies = []
    hit = 0
    rr_sum = 0.0
    rr_count = 0
    abstain_total = 0
    abstain_ok = 0
    forbid_total = 0
    forbid_hit = 0

    for case in cases:
        q = case["query"]
        t0 = time.perf_counter()
        results = retriever.retrieve(q, top_k=top_k, require_match=True)
        latencies.append(time.perf_counter() - t0)
        ids = [m.id for m, _ in results]
        expect = set(case.get("expect_ids") or [])
        forbid = set(case.get("forbid_ids") or [])
        kind = case.get("kind", "fact")

        row = {"id": case["id"], "kind": kind, "query": q, "returned": ids}
        if kind == "noanswer":
            abstain_total += 1
            ok = len(ids) == 0
            abstain_ok += int(ok)
            row["abstain_ok"] = ok
        else:
            found = any(i in expect for i in ids)
            hit += int(found)
            row["hit"] = found
            if found:
                rank = next(pos for pos, i in enumerate(ids, 1) if i in expect)
                rr_sum += 1.0 / rank
                rr_count += 1
                row["rank"] = rank
            else:
                row["rank"] = None
        hit_forbid = [i for i in ids if i in forbid]
        if forbid:
            forbid_total += 1
            forbid_hit += int(bool(hit_forbid))
        row["forbidden_returned"] = hit_forbid
        rows.append(row)

    shutil.rmtree(tmp, ignore_errors=True)
    fact_total = sum(1 for c in cases if c.get("kind", "fact") != "noanswer")
    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1] if latencies else 0.0
    summary = {
        "cases": len(cases),
        "fact_cases": fact_total,
        "hit_at_k": round(hit / fact_total, 4) if fact_total else 0.0,
        "mrr": round(rr_sum / fact_total, 4) if fact_total else 0.0,
        "abstain_accuracy": round(abstain_ok / abstain_total, 4) if abstain_total else None,
        "forbidden_returned_cases": forbid_hit,
        "forbidden_cases": forbid_total,
        "latency_ms_p50": round(statistics.median(latencies) * 1000, 1) if latencies else 0.0,
        "latency_ms_p95": round(p95 * 1000, 1),
        "top_k": top_k,
    }
    return summary, rows


def render_markdown(summary, rows, out_path: Path, memory_dir: Path):
    lines = [
        "# Sisyphus retrieval eval baseline",
        "",
        f"- memory dir: `{memory_dir}`",
        f"- top_k: {summary['top_k']}",
        f"- cases: {summary['cases']}（事实/偏好 {summary['fact_cases']}，应弃答 {summary['cases'] - summary['fact_cases']}）",
        "",
        "## 指标",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        f"| Hit@{summary['top_k']} | {summary['hit_at_k']:.2%} |",
        f"| MRR | {summary['mrr']:.4f} |",
        f"| 弃答正确率 | {summary['abstain_accuracy']:.2%} |" if summary['abstain_accuracy'] is not None else "| 弃答正确率 | - |",
        f"| 禁止命中率 | {summary['forbidden_returned_cases']}/{summary['forbidden_cases']} |",
        f"| 检索耗时 p50 | {summary['latency_ms_p50']} ms |",
        f"| 检索耗时 p95 | {summary['latency_ms_p95']} ms |",
        "",
        "## 明细",
        "",
        "| id | 查询 | 期望命中 | 返回 | 结果 |",
        "|---|---|---|---|---|",
    ]
    for r in rows:
        if r["kind"] == "noanswer":
            result = "弃答✓" if r["abstain_ok"] else "误答✗"
        elif r["hit"]:
            result = f"命中 rank {r['rank']}"
        else:
            result = "未命中"
        if r.get("forbidden_returned"):
            result += f"；含禁止 {','.join(r['forbidden_returned'])}"
        lines.append(f"| {r['id']} | {r['query']} | - | {', '.join(r['returned']) or '（空）'} | {result} |")
    lines.append("")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=str(ROOT / "evals" / "dataset.json"))
    ap.add_argument("--memory-dir", default=str(Path.home() / ".omo" / "memory"))
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--report", default=None)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    cases = load_cases(Path(args.dataset))
    summary, rows = evaluate(Path(args.memory_dir).expanduser(), cases, args.top_k)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.report:
        render_markdown(summary, rows, Path(args.report), Path(args.memory_dir))
        print(f"report -> {args.report}")
    if args.json:
        Path(args.json).write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
