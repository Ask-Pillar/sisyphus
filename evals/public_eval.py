#!/usr/bin/env python3
"""Public benchmark retrieval eval for Sisyphus.

Two datasets, both measuring *retrieval* (not end-to-end QA, since Sisyphus has
no answer model):
  - LoCoMo (snap-research/locomo): 10 long conversations, category 1-5 QA.
    We test whether the evidence dialogue turn is retrieved (evidence ids are
    "D<session>:<turn>"; we map each dialogue turn to one memory).
  - LongMemEval oracle (xiaowu0162/LongMemEval): 500 questions, each with its
    evidence sessions in haystack; we test whether the evidence session is
    retrieved.

Usage:
    python3 evals/public_eval.py --dataset locomo --limit 200
    python3 evals/public_eval.py --dataset longmemeval --limit 100
"""
from __future__ import annotations

import argparse
import json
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

PUBLIC = ROOT / "evals" / "public"


def _build_store(tmp: Path, memories):
    store = MemoryStore(base_path=tmp / "memory")
    for m in memories:
        store.create(title=m["title"], type=m["type"], content=m["content"],
                     tags=m.get("tags", []), importance=m.get("importance", 5))
    return store


def _retrieve(retriever, query, top_k):
    return retriever.retrieve(query, top_k=top_k, require_match=True)


def _score(rows, top_k):
    abstain = [r for r in rows if r.get("abstention")]
    fact = [r for r in rows if not r.get("abstention")]
    hit = sum(1 for r in fact if r["hit"])
    mrr = sum((1.0 / r["rank"]) for r in fact if r.get("rank")) / len(fact) if fact else 0.0
    return {
        "cases": len(rows),
        "fact_cases": len(fact),
        "hit_at_k": round(hit / len(fact), 4) if fact else 0.0,
        "mrr": round(mrr, 4),
        "abstain_cases": len(abstain),
        "abstain_accuracy": round(sum(1 for r in abstain if r["hit"]) / len(abstain), 4) if abstain else None,
        "top_k": top_k,
    }


def locomo_eval(limit: int, top_k: int):
    data = json.loads((PUBLIC / "locomo10.json").read_text(encoding="utf-8"))
    rows = []
    for conv in data:
        sample_id = conv.get("sample_id", "x")
        convo = conv["conversation"]
        sessions = sorted(
            {k.split("_")[1] for k in convo if k.startswith("session_") and k.endswith("_date_time")},
            key=lambda x: int(x),
        )
        # Map dia_id -> text (one memory per dialogue turn)
        turn_map = {}
        memories = []
        for s in sessions:
            date = convo.get(f"session_{s}_date_time", "")
            for turn in convo.get(f"session_{s}", []):
                dia = turn.get("dia_id")
                if not dia:
                    continue
                text = turn.get("text", "")
                speaker = turn.get("speaker", "")
                turn_map[dia] = dia
                # Include the session date in content so temporal questions have a chance
                # (LoCoMo dates live beside the dialogue, not inside turns).
                memories.append({
                    "title": f"{dia} {speaker}",
                    "type": "conversation",
                    "content": f"[{date}] {speaker}: {text}",
                    "tags": [sample_id],
                })
        with tempfile.TemporaryDirectory(prefix="sisyphus-locomo-") as td:
            tmp = Path(td)
            store = _build_store(tmp, memories)
            refined = RefinedStore(base_path=tmp / "memory")
            retriever = ContextRetriever(store, refined, subagent=None)
            for qa in conv["qa"]:
                if limit and len(rows) >= limit:
                    break
                cat = qa.get("category")
                question = qa["question"]
                evidence = qa.get("evidence") or []
                expect = {turn_map[e] for e in evidence if e in turn_map}
                t0 = time.perf_counter()
                results = _retrieve(retriever, question, top_k)
                elapsed = time.perf_counter() - t0
                ids = [m.id for m, _ in results]
                ids = [i for i in ids]
                # Map store ids back to memory titles to match expected dia ids
                returned_titles = []
                for m, _ in results:
                    returned_titles.append(m.title.split(" ")[0])
                found = [t for t in returned_titles if any(e == t for e in evidence)]
                rank = None
                if found:
                    for pos, t in enumerate(returned_titles, 1):
                        if t in evidence:
                            rank = pos
                            break
                rows.append({
                    "dataset": "locomo", "id": qa.get("question_id", f"{sample_id}-{len(rows)}"),
                    "category": cat, "query": question, "expect": sorted(expect),
                    "returned": returned_titles, "hit": bool(found), "rank": rank,
                    "latency_ms": round(elapsed * 1000, 1),
                })
        if limit and len(rows) >= limit:
            break
    return rows


def longmemeval_eval(limit: int, top_k: int):
    data = json.loads((PUBLIC / "longmemeval_oracle.json").read_text(encoding="utf-8"))
    rows = []
    for inst in data[:limit] if limit else data:
        sessions = inst.get("haystack_sessions", [])
        dates = inst.get("haystack_dates", [])
        memories = []
        sess_index = []
        for i, sess in enumerate(sessions):
            date = dates[i] if i < len(dates) else ""
            text = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in sess)
            memories.append({"title": f"session {i}", "type": "conversation",
                             "content": text, "tags": [inst["question_id"]]})
            sess_index.append(i)
        with tempfile.TemporaryDirectory(prefix="sisyphus-lme-") as td:
            tmp = Path(td)
            store = _build_store(tmp, memories)
            refined = RefinedStore(base_path=tmp / "memory")
            retriever = ContextRetriever(store, refined, subagent=None)
            t0 = time.perf_counter()
            results = _retrieve(retriever, inst["question"], top_k)
            elapsed = time.perf_counter() - t0
            titles = [m.title for m, _ in results]
            expect = [s for s in (inst.get("answer_session_ids") or [])]
            abstention = "_abs" in str(inst.get("question_id", ""))
            if abstention:
                hit = len(titles) == 0
                rows.append({
                    "dataset": "longmemeval", "id": inst["question_id"],
                    "category": inst.get("question_type"), "query": inst["question"],
                    "expect": [], "returned": titles, "hit": hit, "rank": None,
                    "abstention": True, "latency_ms": round(elapsed * 1000, 1),
                })
                continue
            # answer_session_ids are original ids; oracle sessions are indexed by order,
            # so any returned session counts if its text contains the answer token.
            answer = str(inst.get("answer", ""))
            hit = False
            rank = None
            found_by_text = []
            for m, _ in results:
                if answer and answer.lower()[:40] and answer.lower()[:40] in m.content.lower():
                    found_by_text.append(m.title)
            any_evidence = any("has_answer" in str(s) for s in sessions)
            # fallback: any session that has has_answer flag
            if not found_by_text:
                for m, _ in results:
                    for i, sess in enumerate(sessions):
                        if any(msg.get("has_answer") for msg in sess) and m.title == f"session {i}":
                            found_by_text.append(m.title)
                            break
            hit = bool(found_by_text)
            if hit:
                for pos, t in enumerate(titles, 1):
                    if t in found_by_text:
                        rank = pos
                        break
            rows.append({
                "dataset": "longmemeval", "id": inst["question_id"], "category": inst.get("question_type"),
                "query": inst["question"], "expect": expect, "returned": titles,
                "hit": hit, "rank": rank, "latency_ms": round(elapsed * 1000, 1),
            })
    return rows


def longmemeval_s_eval(limit: int, top_k: int):
    """LongMemEval_S: full ~48-session haystack per question; measure evidence-session recall."""
    data = json.loads((PUBLIC / "longmemeval_s.json").read_text(encoding="utf-8"))
    rows = []
    for inst in (data[:limit] if limit else data):
        sessions = inst.get("haystack_sessions", [])
        dates = inst.get("haystack_dates", [])
        sess_ids = inst.get("haystack_session_ids", [])
        answer_sid = set(inst.get("answer_session_ids") or [])
        memories = []
        # map session index -> original session id
        for i, sess in enumerate(sessions):
            date = dates[i] if i < len(dates) else ""
            text = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in sess)
            memories.append({
                "title": f"Therapy session on {date}" if date else f"Therapy session {i}",
                "type": "conversation",
                "content": f"[{date}] {text}",
                "tags": [sess_ids[i] if i < len(sess_ids) else str(i)],
            })
        with tempfile.TemporaryDirectory(prefix="sisyphus-lmes-") as td:
            tmp = Path(td)
            store = _build_store(tmp, memories)
            refined = RefinedStore(base_path=tmp / "memory")
            retriever = ContextRetriever(store, refined, subagent=None)
            t0 = time.perf_counter()
            results = _retrieve(retriever, inst["question"], top_k)
            elapsed = time.perf_counter() - t0
            found_ids = [m.tags[0] for m, _ in results]
            abstention = "_abs" in str(inst.get("question_id", ""))
            if abstention:
                hit = len(found_ids) == 0
                rank = None
            else:
                hit = any(t in answer_sid for t in found_ids)
                rank = next((pos for pos, t in enumerate(found_ids, 1) if t in answer_sid), None)
            rows.append({
                "dataset": "longmemeval_s", "id": inst["question_id"],
                "category": inst.get("question_type"), "query": inst["question"],
                "expect": sorted(answer_sid), "returned": found_ids,
                "hit": hit, "rank": rank, "abstention": abstention,
                "latency_ms": round(elapsed * 1000, 1),
            })
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", choices=["locomo", "longmemeval", "longmemeval_s"], required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    if args.dataset == "locomo":
        rows = locomo_eval(args.limit, args.top_k)
    elif args.dataset == "longmemeval_s":
        rows = longmemeval_s_eval(args.limit, args.top_k)
    else:
        rows = longmemeval_eval(args.limit, args.top_k)
    summary = _score(rows, args.top_k)
    lat = [r["latency_ms"] for r in rows]
    lat.sort()
    summary["latency_ms_p50"] = round(statistics.median(lat), 1) if lat else 0.0
    summary["latency_ms_p95"] = round(lat[int(len(lat) * 0.95) - 1], 1) if lat else 0.0
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
