"""Candidate memory pipeline: extract → verify → promote (automatic learning).

Raw completed turns (``~/.omo/sessions``) are mined by an offline LLM into
*candidates*. Candidates never go straight into the curated MemoryStore: a
deterministic gate checks evidence quotes, transient-state patterns and
duplicates; only candidates that pass and have no conflicting existing memory
are promoted (``--apply``). Everything is auditable in ``~/.omo/candidates``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from sisyphus.memory.session_log import sessions_dir_from_memory
from sisyphus.memory.store import MemoryStore

EXTRACT_SYSTEM = """You extract durable long-term memories from conversation turns for a personal coding assistant.
Rules:
- Only extract facts that will still be true next month: verified lessons learned, decisions with reasons, stable project/environment constraints, user preferences, reusable patterns.
- NEVER extract progress reports or session state: completed commits/fixes, tests passed, "memory updated/cleaned", "installed/mounted/verified today", counts of tests/memories, current machine/session state, TODOs or plans. Those are transient and must be omitted.
- Ignore questions, guesses, and anything uncertain or speculative.
- Prefer lessons/decisions/patterns/preferences over project_context; for project_context only extract stable configuration or constraints (paths, required versions, integration shape).
- Every memory must include a short VERBATIM contiguous quote (<=200 chars) copied from the turn as evidence. No ellipsis ("..."), no paraphrase, no stitching.
- Title in the same language as the turn; content self-contained with cause and effect.
- Return at most 3 memories per batch.
Return JSON only: {"memories": [{"turn": 1, "type": "lesson|decision|pattern|project_context|user_preference", "title": "...", "content": "...", "tags": ["..."], "quote": "..."}]}
Return {"memories": []} if nothing is worth remembering."""


VERIFY_SYSTEM = """You are a strict evidence verifier for a memory system.
Given a candidate memory and one source turn, decide whether the source turn states or supports the candidate's key claims.
Return JSON only:
- If supported: {"supported": true, "quote": "<VERBATIM contiguous substring of the source turn (<=300 chars), copied exactly, no ellipsis>"}
- If not supported: {"supported": false, "reason": "brief reason"}
Do not invent, paraphrase, or stitch quotes; the quote must appear character-for-character in the source turn (whitespace may differ)."""

_TRANSIENT_RE = re.compile(
    r"\bPID\s*[:=]?\s*\d+|\bpid\s*[:=]?\s*\d+|正在跑|正在运行|后台任务进度|进行中|正在进行|重跑中|临时端口",
    re.I,
)
_UNCERTAIN_RE = re.compile(r"不确定|或许|也许|似乎|大概是")
_PROGRESS_RE = re.compile(
    r"完成\s*\d*\s*个|已修复|已更新|已清理|验证通过|实测通过|测试通过|已生效|已接入|已挂载|已安装|已备份|"
    r"当前会话|本次|今天|刚刚|目前|当前机器|无需重新安装|现可|仍是|pytest\s*\d+\s*passed|\d+\s*passed|"
    r"提交并验证|更新与清理|先不改|等这轮|这轮结束|待办|TODO|计划中|打算|improvements? needed|needed for the"
)
_QUESTION_RE = re.compile(r"[?？]\s*$")

MEMORY_TYPES = {"lesson", "decision", "pattern", "project_context", "user_preference"}


def candidates_dir(sessions_dir: Optional[Path] = None) -> Path:
    env = os.environ.get("SISYPHUS_CANDIDATES_DIR")
    if env:
        return Path(env).expanduser()
    base = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    return base.parent / "candidates"


def _store_path(directory: Optional[Path] = None) -> Path:
    return (Path(directory) if directory else candidates_dir()) / "candidates.json"


def load_candidates(directory: Optional[Path] = None) -> List[Dict[str, Any]]:
    path = _store_path(directory)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_candidates(candidates: List[Dict[str, Any]], directory: Optional[Path] = None) -> None:
    path = _store_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- archive turns

def iter_archive_turns(sessions_dir: Optional[Path] = None) -> Iterator[Dict[str, str]]:
    """Yield completed user+assistant turns parsed from the daily archive files."""
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    for path in sorted(sdir.glob("????-??-??.md")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for chunk in text.split("\n---\n"):
            lines = chunk.strip().splitlines()
            if not lines:
                continue
            if lines[0].startswith("# Session archive"):
                lines = lines[1:]
                while lines and not lines[0].strip():
                    lines.pop(0)
            if not lines:
                continue
            header = lines[0] if lines[0].startswith("## ") else ""
            body = "\n".join(lines[1:]).strip()
            if "**Assistant**" not in body:
                continue
            before, assistant = body.split("**Assistant**", 1)
            user = before.replace("**User**", "", 1).strip()
            assistant = assistant.strip()
            when = header[3:].split(" · ")[0].strip() if header else ""
            session_id = header.split(" · ")[1].strip() if " · " in header else ""
            if not user or not assistant:
                continue
            yield {
                "date": path.stem,
                "when": when,
                "session_id": session_id,
                "user": user,
                "assistant": assistant,
            }


def select_recent_turns(turns: Iterable[Dict[str, str]], limit: int = 20,
                        since: Optional[str] = None) -> List[Dict[str, str]]:
    picked = [t for t in turns if not since or t["date"] >= since]
    picked.sort(key=lambda t: (t["date"], t["when"]))
    if limit:
        picked = picked[-limit:]
    return picked


# ---------------------------------------------------------------- extraction

def build_extraction_messages(turns: List[Dict[str, str]]) -> List[Dict[str, str]]:
    blocks = []
    for index, turn in enumerate(turns, 1):
        blocks.append(
            f"[{index}] session={turn['session_id']} date={turn['when']}\n"
            f"User: {turn['user'][:1500]}\n"
            f"Assistant: {turn['assistant'][:1500]}"
        )
    return [
        {"role": "system", "content": EXTRACT_SYSTEM},
        {"role": "user", "content": "\n\n".join(blocks)},
    ]


def parse_extraction(text: str) -> List[Dict[str, Any]]:
    """Parse the LLM JSON response (tolerates code fences / surrounding prose)."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
    except Exception:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            return []
        try:
            data = json.loads(match.group(0))
        except Exception:
            return []
    items = data.get("memories") if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def validate_candidate(item: Dict[str, Any], turn: Dict[str, str]) -> Tuple[bool, List[str], float]:
    """Deterministic gate: evidence quote, transient/uncertain rejection, schema."""
    problems: List[str] = []
    title = str(item.get("title", "")).strip()
    content = str(item.get("content", "")).strip()
    quote = str(item.get("quote", "")).strip()
    mtype = str(item.get("type", "lesson")).strip() or "lesson"
    if mtype not in MEMORY_TYPES:
        mtype = "lesson"
    if not title or not content:
        problems.append("empty")
    if len(title) > 160:
        problems.append("title-too-long")
    if _TRANSIENT_RE.search(title + " " + content):
        problems.append("transient-state")
    if _UNCERTAIN_RE.search(title + " " + content):
        problems.append("uncertain")
    if _PROGRESS_RE.search(title + " " + content):
        problems.append("progress-report")
    if _QUESTION_RE.search(title):
        problems.append("question")
    if len(quote) < 8:
        problems.append("quote-too-short")
    elif _normalize(quote) not in _normalize(turn["user"] + "\n" + turn["assistant"]):
        problems.append("quote-not-in-turn")
    confidence = 0.0 if problems else 0.8
    return (not problems), problems, confidence


def turn_key(turn: Dict[str, str]) -> str:
    """Stable key for incremental extraction dedupe."""
    raw = f"{turn.get('session_id', '')}|{turn.get('when', '')}|{turn.get('user', '')[:200]}|{turn.get('assistant', '')[:200]}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _parse_json_object(text: str) -> Dict[str, Any]:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
    except Exception:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except Exception:
            return {}
    return data if isinstance(data, dict) else {}


def verify_candidate(item: Dict[str, Any], turn: Dict[str, str], chat) -> Tuple[bool, str, str]:
    """Second-pass LLM check: find a verbatim quote that supports the candidate, or reject it."""
    turn_text = f"User: {turn['user']}\nAssistant: {turn['assistant']}"
    messages = [
        {"role": "system", "content": VERIFY_SYSTEM},
        {"role": "user", "content": (
            "Candidate:\nTitle: " + str(item.get("title", "")) + "\nType: " + str(item.get("type", "")) +
            "\nContent: " + str(item.get("content", "")) + "\n\nSource turn:\n" + turn_text
        )},
    ]
    try:
        raw = chat(messages)
    except Exception:
        return False, "", "verifier-call-failed"
    data = _parse_json_object(raw)
    if data.get("supported") is not True:
        return False, "", str(data.get("reason") or "verifier-unsupported")
    quote = str(data.get("quote", "")).strip()
    if len(quote) < 8 or _normalize(quote) not in _normalize(turn_text):
        return False, "", "verifier-quote-not-in-turn"
    return True, quote, ""


def _new_candidate_id() -> str:
    return "cand_" + uuid.uuid4().hex[:12]


def propose_candidates(
    turns: List[Dict[str, str]],
    chat,
    *,
    directory: Optional[Path] = None,
    model: str = "",
    batch_size: int = 4,
    sleep_between: float = 0.0,
    turn_keys: Optional[List[str]] = None,
    verify: bool = True,
) -> Dict[str, Any]:
    """Run extraction over turns and append verified candidates to the candidate store."""
    existing = load_candidates(directory)
    by_key = {(c.get("type"), c.get("title")) for c in existing}
    added = rejected = duplicated = verified = 0
    processed_keys: List[str] = []
    for start in range(0, len(turns), max(1, batch_size)):
        batch = turns[start:start + max(1, batch_size)]
        try:
            raw = chat(build_extraction_messages(batch))
        except Exception as exc:
            print(f"[extract] LLM call failed for batch {start // batch_size + 1}: {exc}", file=sys.stderr)
            continue
        if turn_keys:
            processed_keys.extend(turn_keys[start:start + len(batch)])
        for item in parse_extraction(raw):
            try:
                index = int(item.get("turn", 1)) - 1
            except Exception:
                index = 0
            if index < 0 or index >= len(batch):
                index = 0
            turn = batch[index]
            ok, problems, confidence = validate_candidate(item, turn)
            if not ok and verify and set(problems) <= {"quote-not-in-turn", "quote-too-short"}:
                ok_v, quote, _ = verify_candidate(item, turn, chat)
                if ok_v:
                    item = dict(item, quote=quote)
                    ok, problems, confidence = validate_candidate(item, turn)
                    if ok:
                        verified += 1
            mtype = str(item.get("type", "lesson")).strip() or "lesson"
            if mtype not in MEMORY_TYPES:
                mtype = "lesson"
            title = str(item.get("title", "")).strip()[:160]
            key = (mtype, title)
            if key in by_key:
                duplicated += 1
                continue
            candidate = {
                "id": _new_candidate_id(),
                "type": mtype,
                "title": title,
                "content": str(item.get("content", "")).strip(),
                "tags": [str(tag) for tag in (item.get("tags") or []) if str(tag).strip()],
                "evidence": [{"session_id": turn["session_id"], "quote": str(item.get("quote", "")).strip()}],
                "confidence": confidence,
                "status": "pending" if ok else "rejected",
                "reason": ",".join(problems),
                "extractor": f"llm:{model}" if model else "llm",
                "created_at": datetime.now().astimezone().isoformat(),
                "updated_at": datetime.now().astimezone().isoformat(),
            }
            existing.append(candidate)
            by_key.add(key)
            if ok:
                added += 1
            else:
                rejected += 1
        if sleep_between:
            time.sleep(sleep_between)
    save_candidates(existing, directory)
    return {"turns": len(turns), "candidates_added": added, "rejected": rejected,
            "duplicates": duplicated, "verified": verified, "processed_keys": processed_keys}


# ---------------------------------------------------------------- promotion

def find_conflict(memory_store: MemoryStore, candidate: Dict[str, Any]) -> Optional[Any]:
    """Return an existing memory that substantially overlaps the candidate.

    Auto-promotion never overwrites or duplicates a possibly conflicting fact;
    such candidates are parked as ``conflict`` for review (self-correction needs
    evidence and a review step, not a blind write).
    """
    from sisyphus.memory.tokenize import keywords

    q = keywords(candidate.get("title", "") + " " + candidate.get("content", ""))
    if not q:
        return None
    for memory in memory_store.list():
        mk = keywords(memory.title + " " + memory.content)
        if not mk:
            continue
        overlap = q & mk
        union = q | mk
        jaccard = len(overlap) / max(1, len(union))
        if jaccard >= 0.25 or (len(overlap) >= 4 and len(q & keywords(memory.title)) >= 2):
            return memory
    return None


def promote_pending(memory_store: MemoryStore, *, directory: Optional[Path] = None,
                    min_confidence: float = 0.7, apply: bool = True) -> Dict[str, int]:
    """Promote verified pending candidates; conflicts stay out of the curated store."""
    candidates = load_candidates(directory)
    promoted = merged = conflicts = 0
    for cand in candidates:
        if cand.get("status") != "pending" or float(cand.get("confidence", 0)) < min_confidence:
            continue
        existing = memory_store.find_similar(title=cand["title"], types=[cand["type"]])
        if existing is not None:
            cand["status"] = "merged"
            cand["reason"] = f"already-exists:{existing.id}"
            cand["memory_id"] = existing.id
            cand["updated_at"] = datetime.now().astimezone().isoformat()
            merged += 1
            continue
        conflict = find_conflict(memory_store, cand)
        if conflict is not None:
            cand["status"] = "conflict"
            cand["reason"] = f"overlaps:{conflict.id}"
            cand["updated_at"] = datetime.now().astimezone().isoformat()
            conflicts += 1
            continue
        if not apply:
            continue
        evidence = [f"{e.get('session_id', '')}|{e.get('quote', '')}" for e in cand.get("evidence", [])]
        session_id = (cand.get("evidence") or [{}])[0].get("session_id", "")
        memory = memory_store.create_if_new(
            title=cand["title"], type=cand["type"], content=cand["content"],
            tags=cand.get("tags", []) + ["auto"], importance=6,
            source=cand.get("extractor", "auto_extracted"), session_id=session_id,
            evidence=evidence,
        )
        cand["status"] = "promoted"
        cand["memory_id"] = memory.id
        cand["updated_at"] = datetime.now().astimezone().isoformat()
        promoted += 1
    save_candidates(candidates, directory)
    return {"promoted": promoted, "merged": merged, "conflicts": conflicts}


def promote_candidate(candidate_id: str, memory_store: MemoryStore, *, directory: Optional[Path] = None,
                      force: bool = True) -> Dict[str, Any]:
    """Human-approved promotion of one candidate (force=True overrides the conflict park)."""
    candidates = load_candidates(directory)
    for cand in candidates:
        if cand.get("id") != candidate_id:
            continue
        existing = memory_store.find_similar(title=cand.get("title", ""), types=[cand.get("type", "")])
        if existing is not None:
            cand["status"] = "merged"
            cand["reason"] = f"already-exists:{existing.id}"
            cand["memory_id"] = existing.id
            cand["updated_at"] = datetime.now().astimezone().isoformat()
            save_candidates(candidates, directory)
            return {"ok": True, "status": "merged", "memory_id": existing.id}
        if not force:
            conflict = find_conflict(memory_store, cand)
            if conflict is not None:
                return {"ok": False, "error": f"conflict with {conflict.id}"}
        evidence = [f"{e.get('session_id', '')}|{e.get('quote', '')}" for e in cand.get("evidence", [])]
        session_id = (cand.get("evidence") or [{}])[0].get("session_id", "")
        memory = memory_store.create_if_new(
            title=cand.get("title", ""), type=cand.get("type", "lesson"), content=cand.get("content", ""),
            tags=list(cand.get("tags") or []) + ["auto"], importance=6,
            source=cand.get("extractor", "auto_extracted"), session_id=session_id, evidence=evidence,
        )
        cand["status"] = "promoted"
        cand["memory_id"] = memory.id
        cand["updated_at"] = datetime.now().astimezone().isoformat()
        save_candidates(candidates, directory)
        return {"ok": True, "status": "promoted", "memory_id": memory.id}
    return {"ok": False, "error": "candidate not found"}


def supersede_with_candidate(candidate_id: str, memory_store: MemoryStore, *, directory: Optional[Path] = None) -> Dict[str, Any]:
    """Human-approved correction: write candidate as new memory and supersede the conflicting one."""
    candidates = load_candidates(directory)
    for cand in candidates:
        if cand.get("id") != candidate_id:
            continue
        reason = str(cand.get("reason", ""))
        old = None
        if reason.startswith("overlaps:"):
            old = memory_store.get(reason[len("overlaps:"):])
        if old is None:
            old = find_conflict(memory_store, cand)
        if old is None:
            return {"ok": False, "error": "no conflicting memory found"}
        evidence = [f"{e.get('session_id', '')}|{e.get('quote', '')}" for e in cand.get("evidence", [])]
        session_id = (cand.get("evidence") or [{}])[0].get("session_id", "")
        memory = memory_store.create_if_new(
            title=cand.get("title", ""), type=cand.get("type", "lesson"), content=cand.get("content", ""),
            tags=list(cand.get("tags") or []) + ["auto"], importance=6,
            source=cand.get("extractor", "auto_extracted"), session_id=session_id, evidence=evidence,
        )
        memory_store.supersede(old.id, memory.id)
        cand["status"] = "promoted"
        cand["memory_id"] = memory.id
        cand["reason"] = f"supersedes:{old.id}"
        cand["updated_at"] = datetime.now().astimezone().isoformat()
        save_candidates(candidates, directory)
        return {"ok": True, "status": "promoted", "memory_id": memory.id, "superseded": old.id}
    return {"ok": False, "error": "candidate not found"}


def undo_candidate(candidate_id: str, memory_store: MemoryStore, *, directory: Optional[Path] = None) -> Dict[str, Any]:
    """Undo a human promotion: soft-delete the written memory and restore the old one if superseded."""
    candidates = load_candidates(directory)
    for cand in candidates:
        if cand.get("id") != candidate_id:
            continue
        if cand.get("status") != "promoted":
            return {"ok": False, "error": "candidate is not promoted"}
        memory_id = cand.get("memory_id", "")
        reason = str(cand.get("reason", ""))
        old_id = ""
        if reason.startswith("overlaps:"):
            old_id = reason[len("overlaps:"):]
        elif reason.startswith("supersedes:"):
            old_id = reason[len("supersedes:"):]
        removed = memory_store.delete(memory_id) if memory_id else False
        restored = False
        if old_id and reason.startswith("supersedes:"):
            restored = memory_store.restore_superseded(old_id)
        cand["status"] = "conflict" if old_id else "pending"
        cand["reason"] = f"overlaps:{old_id}" if old_id else ""
        cand.pop("memory_id", None)
        cand["updated_at"] = datetime.now().astimezone().isoformat()
        save_candidates(candidates, directory)
        return {
            "ok": True, "status": cand["status"],
            "removed_memory": memory_id if removed else "",
            "restored_old": old_id if restored else "",
        }
    return {"ok": False, "error": "candidate not found"}


# ---------------------------------------------------------------- CLI

def _make_llm_client():
    from sisyphus.memory.llm import LLMClient

    key = os.environ.get("SISYPHUS_LLM_API_KEY")
    base_url = os.environ.get("SISYPHUS_LLM_BASE_URL")
    model = os.environ.get("SISYPHUS_LLM_MODEL")
    if not key:
        # Local config for scheduled runs: ~/.omo/llm.json {api_key, base_url, model}
        config_path = Path.home() / ".omo" / "llm.json"
        if config_path.exists():
            try:
                data = json.loads(config_path.read_text(encoding="utf-8"))
                key = data.get("api_key") or ""
                base_url = base_url or data.get("base_url")
                model = model or data.get("model")
            except Exception:
                key = ""
    if not key:
        # Fall back to the key OpenCode already stores for the deepseek provider.
        auth = Path.home() / ".local/share/opencode/auth.json"
        try:
            key = json.loads(auth.read_text(encoding="utf-8"))["deepseek"]["key"]
        except Exception:
            key = ""
    if not key:
        raise SystemExit("No LLM API key: set SISYPHUS_LLM_API_KEY or create ~/.omo/llm.json")
    timeout = int(os.environ.get("SISYPHUS_LLM_TIMEOUT", "120"))
    client = LLMClient(api_key=key, base_url=base_url, model=model, timeout=timeout)
    return client


def make_llm_client():
    """Public wrapper around the LLM client used by extraction (env + OpenCode auth fallback)."""
    return _make_llm_client()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sisyphus candidate memory pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    ex = sub.add_parser("extract", help="mine archived turns into candidates")
    ex.add_argument("--limit", type=int, default=20, help="most recent N turns (0 = all)")
    ex.add_argument("--since", default=None, help="only turns on/after YYYY-MM-DD")
    ex.add_argument("--batch-size", type=int, default=4)
    ex.add_argument("--sleep", type=float, default=0.0)
    ex.add_argument("--incremental", action="store_true", help="skip turns already processed (state file)")
    ex.add_argument("--state-file", default=None)
    ex.add_argument("--apply", action="store_true", help="promote verified candidates to the memory store")
    ex.add_argument("--no-verify", action="store_true", help="skip the second-pass LLM quote verifier")
    ex.add_argument("--sessions-dir", default=None)
    ex.add_argument("--model", default=None)

    ls = sub.add_parser("list", help="list candidates")
    ls.add_argument("--status", default=None)

    st = sub.add_parser("set-status", help="change candidate status")
    st.add_argument("id")
    st.add_argument("status", choices=["pending", "approved", "rejected", "promoted", "merged", "conflict"])

    args = parser.parse_args(argv)
    directory = candidates_dir(Path(args.sessions_dir) if getattr(args, "sessions_dir", None) else None)

    if args.command == "extract":
        client = _make_llm_client()
        if args.model:
            client.model = args.model
        turns = select_recent_turns(iter_archive_turns(args.sessions_dir), 0, args.since)
        state_path = Path(args.state_file) if args.state_file else directory / "extract-state.json"
        processed: set = set()
        if args.incremental and state_path.exists():
            try:
                processed = set(json.loads(state_path.read_text(encoding="utf-8")).get("keys", []))
            except Exception:
                processed = set()
        if args.incremental:
            turns = [t for t in turns if turn_key(t) not in processed]
        if args.limit:
            turns = turns[-args.limit:]
        keys = [turn_key(t) for t in turns]
        result = propose_candidates(turns, client.chat, directory=directory, model=client.model,
                                    batch_size=args.batch_size, sleep_between=args.sleep,
                                    turn_keys=keys if args.incremental else None,
                                    verify=not args.no_verify)
        if args.incremental:
            new_keys = result.get("processed_keys", [])
            merged = sorted(processed | set(new_keys))
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"keys": merged[-20000:]}, ensure_ascii=False), encoding="utf-8")
            result["newly_processed"] = len(new_keys)
            result["skipped_processed"] = len(processed)
        result.pop("processed_keys", None)
        print(json.dumps(result, ensure_ascii=False))
        if args.apply:
            from sisyphus.memory.store import MemoryStore
            from sisyphus.memory.session_log import sessions_dir_from_memory
            mem_dir = Path(os.environ.get("SISYPHUS_MEMORY_DIR", Path.home() / ".omo" / "memory"))
            promoted = promote_pending(MemoryStore(base_path=mem_dir), directory=directory, apply=True)
            print(json.dumps(promoted, ensure_ascii=False))
        return 0

    if args.command == "list":
        candidates = load_candidates(directory)
        for cand in candidates:
            if args.status and cand.get("status") != args.status:
                continue
            print(f"{cand['id']}  {cand.get('status'):9s}  {cand.get('type'):16s}  {cand.get('confidence'):.1f}  {cand.get('title')}")
        return 0

    if args.command == "set-status":
        candidates = load_candidates(directory)
        for cand in candidates:
            if cand.get("id") == args.id:
                cand["status"] = args.status
                cand["updated_at"] = datetime.now().astimezone().isoformat()
                save_candidates(candidates, directory)
                print(f"{args.id} -> {args.status}")
                return 0
        print("candidate not found", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
