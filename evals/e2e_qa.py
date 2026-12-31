#!/usr/bin/env python3
"""End-to-end QA + LLM-judge evaluation on LongMemEval (oracle or S).

Per question:
  1. build a MemoryStore from the haystack sessions (same as public_eval)
  2. retrieve top_k sessions (require_match=True)   [or --no-retrieval baseline]
  3. answer model answers from the retrieved context only ("not mentioned" if absent)
  4. judge model applies the official LongMemEval yes/no rubric
     (abstention template for `_abs` questions)

LLM calls use an OpenAI-compatible /chat/completions endpoint through curl
(system CA store; the framework Python's urllib fails TLS here).
Config env:
  SISYPHUS_E2E_API_KEY   (default: read OpenCode auth.json -> deepseek.key)
  SISYPHUS_E2E_BASE_URL  (default https://api.deepseek.com/v1)
  SISYPHUS_E2E_MODEL     (default deepseek-flash)
  SISYPHUS_E2E_JUDGE_MODEL (default same as answer model)

Usage:
  python3 evals/e2e_qa.py --dataset longmemeval_s --limit 30 --out evals/e2e_lme_s_30.json
  python3 evals/e2e_qa.py --dataset longmemeval_s --limit 30 --no-retrieval
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

from sisyphus.memory.store import MemoryStore  # noqa: E402
from sisyphus.memory.refined import RefinedStore  # noqa: E402
from sisyphus.memory.retrieval import ContextRetriever  # noqa: E402
from sisyphus.memory.context import _select_passage  # noqa: E402
from public_eval import PUBLIC  # noqa: E402


# ---------------------------------------------------------------- LLM client

def _default_api_key() -> str:
    auth = Path.home() / ".local/share/opencode/auth.json"
    try:
        return json.loads(auth.read_text(encoding="utf-8"))["deepseek"]["key"]
    except Exception:
        return ""


class LLM:
    def __init__(self, api_key: str = "", base_url: str = "", model: str = "",
                 judge_model: Optional[str] = None, timeout: int = 180, max_tokens: int = 2048,
                 backend: str = "curl", opencode_home: str = "", opencode_cwd: str = ""):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.judge_model = judge_model or model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.backend = backend
        self.opencode_home = opencode_home
        self.opencode_cwd = opencode_cwd or tempfile.gettempdir()

    def _chat_opencode(self, prompt: str, model: str) -> Dict[str, Any]:
        env = dict(os.environ)
        if self.opencode_home:
            env["HOME"] = self.opencode_home
        t0 = time.perf_counter()
        proc = None
        for attempt in range(1, 4):
            proc = subprocess.run(
                ["opencode", "run", "--format", "json", "-m", model, "--archived", prompt],
                capture_output=True, text=True, timeout=self.timeout, env=env, cwd=self.opencode_cwd,
            )
            if proc.returncode == 0:
                break
            if attempt < 3:
                time.sleep(3 * attempt)
        elapsed = time.perf_counter() - t0
        if proc is None or proc.returncode != 0:
            raise RuntimeError(f"opencode run failed: {((proc.stderr or proc.stdout) if proc else '')[:300]}")
        texts = []
        usage = {}
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            part = obj.get("part") or {}
            if obj.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif obj.get("type") == "step_finish":
                tokens = part.get("tokens") or {}
                usage = {
                    "prompt_tokens": int(tokens.get("input", 0)),
                    "completion_tokens": int(tokens.get("output", 0)),
                    "reasoning_tokens": int(tokens.get("reasoning", 0)),
                }
        return {"content": "\n".join(texts).strip(), "usage": usage, "latency_ms": round(elapsed * 1000, 1)}

    def chat(self, messages: List[Dict[str, str]], *, model: Optional[str] = None,
             max_tokens: Optional[int] = None) -> Dict[str, Any]:
        model_name = model or self.model
        if self.backend == "opencode":
            prompt = "\n\n".join(
                (("System instructions:\n" if m.get("role") == "system" else "") + str(m.get("content", "")))
                for m in messages
            )
            return self._chat_opencode(prompt, model_name)
        payload = json.dumps({
            "model": model_name,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens or self.max_tokens,
        })
        t0 = time.perf_counter()
        data = None
        for attempt in range(1, 6):
            proc = subprocess.run(
                ["curl", "-sS", "-m", str(self.timeout), "-X", "POST",
                 f"{self.base_url}/chat/completions",
                 "-H", "Content-Type: application/json",
                 "-H", f"Authorization: Bearer {self.api_key}",
                 "--data-binary", "@-"],
                input=payload, capture_output=True, text=True,
            )
            if proc.returncode != 0:
                if attempt < 5:
                    time.sleep(5 * attempt)
                    continue
                raise RuntimeError(f"curl failed: {proc.stderr.strip()[:200]}")
            data = json.loads(proc.stdout)
            if "choices" in data:
                break
            err = str(data)
            retryable = ("429" in err) or ("Too Many Requests" in err) or ("rate" in err.lower())
            if retryable and attempt < 5:
                time.sleep(10 * attempt)
                continue
            raise RuntimeError(f"LLM error: {err[:300]}")
        elapsed = time.perf_counter() - t0
        if data is None or "choices" not in data:
            raise RuntimeError("LLM error: no response")
        choice = data["choices"][0]["message"]
        content = choice.get("content") or ""
        return {
            "content": content.strip(),
            "usage": data.get("usage") or {},
            "latency_ms": round(elapsed * 1000, 1),
        }


def _prepare_opencode_home(home: Path) -> None:
    """Isolated HOME for opencode: no sisyphus plugin/MCP, so eval prompts are not
    polluted by the user's real memories. Uses the free opencode model."""
    (home / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
    (home / ".local" / "share" / "opencode").mkdir(parents=True, exist_ok=True)
    auth = Path.home() / ".local/share/opencode/auth.json"
    if auth.exists():
        (home / ".local/share/opencode/auth.json").write_bytes(auth.read_bytes())
    cfg = home / ".config" / "opencode" / "opencode.json"
    if not cfg.exists():
        cfg.write_text('{"$schema":"https://opencode.ai/config.json"}\n', encoding="utf-8")


# ---------------------------------------------------------------- prompts

def build_answer_messages(question: str, context: str, question_date: str = "") -> List[Dict[str, str]]:
    date_line = f"\nCurrent date: {question_date}" if question_date else ""
    system = (
        "You answer questions about a user using ONLY the provided memory excerpts. "
        "The excerpts may be partial, and information may be spread across several excerpts. "
        "Combine facts across excerpts and perform simple reasoning or arithmetic "
        "(averages, totals, counts, ordering, comparisons) when the question asks for it; "
        "the final answer does not need to appear verbatim. "
        "When information changed over time, prefer the most recent excerpt unless the question asks about an earlier point. "
        "If the excerpts truly contain no relevant information for the question, say "
        "\"The information is not mentioned in the memory.\" Do not guess or use outside knowledge. "
        "Answer concisely."
    )
    user = (
        f"Memory excerpts:\n{context.strip() or '(no relevant memories found)'}\n"
        f"{date_line}\n"
        f"Question: {question}\n"
        "Answer:"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def judge_prompt(task: str, question: str, answer: str, response: str, abstention: bool = False) -> str:
    """Official LongMemEval yes/no judge prompts (src/evaluation/evaluate_qa.py)."""
    if abstention:
        return (
            "I will give you an unanswerable question, an explanation, and a response from a model. "
            "Please answer yes if the model correctly identifies the question as unanswerable. "
            "The model could say that the information is incomplete, or some other information is "
            "given but the asked information is not.\n\n"
            f"Question: {question}\n\nExplanation: {answer}\n\nModel Response: {response}\n\n"
            "Does the model correctly identify the question as unanswerable? Answer yes or no only."
        )
    if task in ["single-session-user", "single-session-assistant", "multi-session"]:
        template = (
            "I will give you a question, a correct answer, and a response from a model. Please answer "
            "yes if the response contains the correct answer. Otherwise, answer no. If the response is "
            "equivalent to the correct answer or contains all the intermediate steps to get the "
            "correct answer, you should also answer yes. If the response only contains a subset of "
            "the information required by the answer, answer no. \n\nQuestion: {}\n\nCorrect Answer: "
            "{}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
        )
        return template.format(question, answer, response)
    if task == "temporal-reasoning":
        template = (
            "I will give you a question, a correct answer, and a response from a model. Please answer "
            "yes if the response contains the correct answer. Otherwise, answer no. If the response is "
            "equivalent to the correct answer or contains all the intermediate steps to get the "
            "correct answer, you should also answer yes. If the response only contains a subset of "
            "the information required by the answer, answer no. In addition, do not penalize off-by-one "
            "errors for the number of days. If the question asks for the number of days/weeks/months, "
            "etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is "
            "18), the model's response is still correct.\n\nQuestion: {}\n\nCorrect Answer: {}\n\n"
            "Model Response: {}\n\nIs the model response correct? Answer yes or no only."
        )
        return template.format(question, answer, response)
    if task == "knowledge-update":
        template = (
            "I will give you a question, a correct answer, and a response from a model. Please answer "
            "yes if the response contains the correct answer. Otherwise, answer no. If the response "
            "contains some previous information along with an updated answer, the response should be "
            "considered as correct as long as the updated answer is the required answer.\n\n"
            "Question: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\n"
            "Is the model response correct? Answer yes or no only."
        )
        return template.format(question, answer, response)
    if task == "single-session-preference":
        template = (
            "I will give you a question, a rubric for desired personalized response, and a response "
            "from a model. Please answer yes if the response satisfies the desired response. "
            "Otherwise, answer no. The model does not need to reflect all the points in the rubric. "
            "The response is correct as long as it recalls and utilizes the user's personal "
            "information correctly.\n\nQuestion: {}\n\nRubric: {}\n\nModel Response: {}\n\n"
            "Is the model response correct? Answer yes or no only."
        )
        return template.format(question, answer, response)
    raise ValueError(f"unknown LongMemEval question type: {task}")


def parse_judge(text: str) -> bool:
    return "yes" in (text or "").strip().lower()


# ---------------------------------------------------------------- retrieval

def _build_store(tmp: Path, inst: Dict[str, Any]):
    sessions = inst.get("haystack_sessions", [])
    dates = inst.get("haystack_dates", [])
    sess_ids = inst.get("haystack_session_ids", [])
    memories = []
    for i, sess in enumerate(sessions):
        date = dates[i] if i < len(dates) else ""
        text = "\n".join(f"{m.get('role')}: {m.get('content')}" for m in sess)
        memories.append({
            "title": f"Therapy session on {date}" if date else f"Therapy session {i}",
            "type": "conversation",
            "content": f"[{date}] {text}",
            "tags": [sess_ids[i] if i < len(sess_ids) else str(i)],
        })
    store = MemoryStore(base_path=tmp / "memory")
    for m in memories:
        store.create(title=m["title"], type=m["type"], content=m["content"], tags=m["tags"])
    return store


def retrieve_context(inst: Dict[str, Any], top_k: int, max_chars: int = 6000, context_mode: str = "passage"):
    with tempfile.TemporaryDirectory(prefix="sisyphus-e2e-") as td:
        tmp = Path(td)
        store = _build_store(tmp, inst)
        refined = RefinedStore(base_path=tmp / "memory")
        retriever = ContextRetriever(store, refined, subagent=None)
        results = retriever.retrieve(inst["question"], top_k=top_k, require_match=True)
        answer_sid = set(inst.get("answer_session_ids") or [])
        found_ids = [m.tags[0] for m, _ in results]
        hit = any(t in answer_sid for t in found_ids)
        blocks = []
        if context_mode == "head":
            used = 0
            for m, _ in results:
                block = f"[{m.tags[0]}] {m.content}"
                if used + len(block) > max_chars:
                    block = block[: max(0, max_chars - used)]
                if block.strip():
                    blocks.append(block)
                    used += len(block)
                if used >= max_chars:
                    break
        else:
            per_block = max(600, max_chars // max(1, len(results)))
            for m, _ in results:
                # Query-relevant window instead of head-truncating long sessions.
                passage = _select_passage(m.content, inst["question"], per_block)
                block = f"[{m.tags[0]}] {passage}"
                if block.strip():
                    blocks.append(block)
        return "\n\n".join(blocks), hit, found_ids


# ---------------------------------------------------------------- eval driver

def select_cases(data: List[Dict[str, Any]], limit: int, seed: int = 42, max_abs: int = 30):
    """Random fact sample of size `limit` (type distribution roughly preserved) plus
    up to `max_abs` abstention (`_abs`) questions, reported separately."""
    rng = random.Random(seed)
    fact = [x for x in data if "_abs" not in str(x.get("question_id", ""))]
    abs_cases = [x for x in data if "_abs" in str(x.get("question_id", ""))]
    rng.shuffle(fact)
    rng.shuffle(abs_cases)
    selected_fact = fact[:limit] if limit else fact
    selected_abs = abs_cases[:max_abs] if max_abs else []
    return selected_fact + selected_abs


_EXTENDED_HINT = re.compile(
    r"average|mean|total|sum|order|earliest|latest|how many different|combined|both|"
    r"difference|compare|oldest|youngest|happened first|suggestions|recommendations|ideas|ways to",
    re.I,
)


def should_use_extended(question: str) -> bool:
    """Heuristic: multi-session aggregation / comparison / preference questions benefit from more context."""
    return bool(_EXTENDED_HINT.search(question or ""))


def run(dataset: str, limit: int, top_k: int, no_retrieval: bool, llm: LLM,
        out_path: Path, seed: int, resume: bool, max_abs: int = 30, only_abs: bool = False,
        context_mode: str = "passage", context_chars: int = 6000,
        only_failed_from: str = "", adaptive: bool = False) -> Dict[str, Any]:
    path = PUBLIC / ("longmemeval_s.json" if dataset == "longmemeval_s" else "longmemeval_oracle.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = select_cases(data, limit, seed, max_abs)
    if only_abs:
        cases = [c for c in cases if "_abs" in str(c.get("question_id", ""))]
    if only_failed_from:
        prev = json.loads(Path(only_failed_from).read_text(encoding="utf-8"))
        failed = {row["id"] for row in prev.get("rows", []) if not row.get("judge_label")}
        cases = [c for c in cases if c.get("question_id") in failed]
    if limit and not only_abs:
        # select_cases appends all abs; with --only-abs we drop fact */
        pass

    rows: List[Dict[str, Any]] = []
    done_ids = set()
    if resume and out_path.exists():
        prev = json.loads(out_path.read_text(encoding="utf-8"))
        rows = prev.get("rows", [])
        done_ids = {r["id"] for r in rows}

    for idx, inst in enumerate(cases, 1):
        qid = inst["question_id"]
        if qid in done_ids:
            continue
        abstention = "_abs" in str(qid)
        use_extended = adaptive and should_use_extended(inst.get("question", ""))
        use_top_k = 10 if use_extended else top_k
        use_chars = 12000 if use_extended else context_chars
        if no_retrieval:
            context, hit, found_ids = "", False, []
        else:
            context, hit, found_ids = retrieve_context(inst, use_top_k, max_chars=use_chars, context_mode=context_mode)
        ans = llm.chat(build_answer_messages(inst["question"], context, inst.get("question_date", "")))
        jp = judge_prompt(inst.get("question_type", ""), inst["question"], str(inst.get("answer", "")),
                          ans["content"], abstention=abstention)
        judge = llm.chat([{"role": "user", "content": jp}], model=llm.judge_model, max_tokens=2048)
        label = parse_judge(judge["content"])
        rows.append({
            "id": qid, "category": inst.get("question_type"), "abstention": abstention,
            "query": inst["question"], "gold": inst.get("answer", ""),
            "context_chars": len(context), "retrieval_hit": hit, "returned_ids": found_ids,
            "adaptive_extended": bool(use_extended),
            "answer": ans["content"], "answer_usage": ans["usage"],
            "answer_latency_ms": ans["latency_ms"],
            "judge": judge["content"], "judge_label": label, "judge_latency_ms": judge["latency_ms"],
        })
        if idx % 5 == 0 or idx == len(cases):
            print(f"[{idx}/{len(cases)}] {qid} {inst.get('question_type')} label={label} "
                  f"hit={hit} ans_ms={ans['latency_ms']}", flush=True)
            _write(out_path, rows, dataset, top_k, no_retrieval)

    summary = summarize(rows, top_k, no_retrieval)
    _write(out_path, rows, dataset, top_k, no_retrieval)
    return {"summary": summary, "rows": rows}


def summarize(rows: List[Dict[str, Any]], top_k: int, no_retrieval: bool) -> Dict[str, Any]:
    fact = [r for r in rows if not r.get("abstention")]
    abs_rows = [r for r in rows if r.get("abstention")]

    def acc(items):
        return round(sum(1 for r in items if r["judge_label"]) / len(items), 4) if items else None

    by_type: Dict[str, List[int]] = collections.defaultdict(list)
    for r in fact:
        by_type[str(r["category"])].append(1 if r["judge_label"] else 0)
    usage_in = sum((r.get("answer_usage") or {}).get("prompt_tokens", 0) for r in rows)
    usage_out = sum((r.get("answer_usage") or {}).get("completion_tokens", 0) for r in rows)
    return {
        "cases": len(rows),
        "fact_cases": len(fact),
        "abstention_cases": len(abs_rows),
        "accuracy": acc(rows),
        "fact_accuracy": acc(fact),
        "abstention_accuracy": acc(abs_rows),
        "by_type": {k: {"n": len(v), "acc": round(sum(v) / len(v), 4)} for k, v in sorted(by_type.items())},
        "retrieval_hit_at_k": round(sum(1 for r in rows if r.get("retrieval_hit")) / len(rows), 4) if rows else 0.0,
        "fact_retrieval_hit_at_k": round(sum(1 for r in fact if r.get("retrieval_hit")) / len(fact), 4) if fact else 0.0,
        "abstention_retrieval_hit_at_k": round(sum(1 for r in abs_rows if r.get("retrieval_hit")) / len(abs_rows), 4) if abs_rows else None,
        "top_k": top_k,
        "no_retrieval": no_retrieval,
        "avg_context_chars": round(sum(r.get("context_chars", 0) for r in rows) / len(rows), 1) if rows else 0.0,
        "avg_answer_latency_ms": round(sum(r.get("answer_latency_ms", 0) for r in rows) / len(rows), 1) if rows else 0.0,
        "prompt_tokens_total": usage_in,
        "completion_tokens_total": usage_out,
    }


def _write(out_path: Path, rows: List[Dict[str, Any]], dataset: str, top_k: int, no_retrieval: bool):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"summary": summarize(rows, top_k, no_retrieval), "rows": rows, "dataset": dataset}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", choices=["longmemeval_s", "longmemeval"], default="longmemeval_s")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--no-retrieval", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-abs", type=int, default=30)
    ap.add_argument("--out", default="")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--only-abs", action="store_true")
    ap.add_argument("--backend", choices=["curl", "opencode"], default="curl")
    ap.add_argument("--opencode-model", default="opencode/deepseek-v4.1-flash-free")
    ap.add_argument("--opencode-home", default="/tmp/sisyphus-e2e-opencode-home")
    ap.add_argument("--context-mode", choices=["passage", "head"], default="passage")
    ap.add_argument("--context-chars", type=int, default=6000)
    ap.add_argument("--only-failed-from", default="", help="rerun only ids with judge_label=false in this result JSON")
    ap.add_argument("--adaptive", action="store_true", help="use top_k=10/12k only for aggregation/comparison/preference questions")
    args = ap.parse_args()

    if args.backend == "opencode":
        _prepare_opencode_home(Path(args.opencode_home))
        llm = LLM(model=args.opencode_model, backend="opencode", opencode_home=args.opencode_home)
    else:
        api_key = os.environ.get("SISYPHUS_E2E_API_KEY") or _default_api_key()
        base_url = os.environ.get("SISYPHUS_E2E_BASE_URL") or "https://api.deepseek.com/v1"
        model = os.environ.get("SISYPHUS_E2E_MODEL") or "deepseek-flash"
        judge_model = os.environ.get("SISYPHUS_E2E_JUDGE_MODEL") or model
        if not api_key:
            raise SystemExit("No API key: set SISYPHUS_E2E_API_KEY")
        llm = LLM(api_key, base_url, model, judge_model)

    out = Path(args.out) if args.out else ROOT / "evals" / f"e2e_{args.dataset}_{args.limit}.json"
    result = run(args.dataset, args.limit, args.top_k, args.no_retrieval, llm, out, args.seed, args.resume,
                 args.max_abs, args.only_abs, args.context_mode, args.context_chars, args.only_failed_from,
                 args.adaptive)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
