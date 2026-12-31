"""One-shot auto-learning pipeline: backfill archives → incremental extraction → optional promotion.

Designed to be run periodically (cron/launchd):
    python3 -m sisyphus.memory.auto_learn --sleep 2
It archives new OpenCode/DSH sessions, extracts candidates from unseen turns into
~/.omo/candidates, and (with --apply) promotes candidates that pass the deterministic gate.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from sisyphus.memory.candidates import (
    _make_llm_client,
    candidates_dir as default_candidates_dir,
    iter_archive_turns,
    propose_candidates,
    promote_pending,
    select_recent_turns,
    turn_key,
)
from sisyphus.memory.session_log import (
    backfill_dsh_sessions,
    backfill_opencode_db,
    sessions_dir_from_memory,
)
from sisyphus.memory.store import MemoryStore


def _memory_dir() -> Path:
    return Path(os.environ.get("SISYPHUS_MEMORY_DIR", Path.home() / ".omo" / "memory")).expanduser()


def run(
    *,
    sessions_dir: Optional[Path] = None,
    candidates_dir: Optional[Path] = None,
    memory_dir: Optional[Path] = None,
    dsh_root: Optional[Path] = None,
    include_opencode: bool = False,
    include_dsh: bool = False,
    limit: int = 0,
    batch_size: int = 4,
    sleep_between: float = 0.0,
    apply: bool = False,
    chat: Optional[Callable[[List[Dict[str, str]]], str]] = None,
    model: str = "auto",
    verify: bool = True,
) -> Dict[str, Any]:
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    cdir = Path(candidates_dir).expanduser() if candidates_dir else default_candidates_dir(sdir)
    mdir = Path(memory_dir).expanduser() if memory_dir else _memory_dir()
    summary: Dict[str, Any] = {"backfill": {}, "extract": {}, "promote": {}}
    if include_opencode:
        try:
            summary["backfill"]["opencode"] = backfill_opencode_db(sessions_dir=sdir)
        except Exception as exc:
            summary["backfill"]["opencode"] = {"error": str(exc)}
    if include_dsh:
        try:
            summary["backfill"]["dsh"] = backfill_dsh_sessions(sessions_dir=sdir, dsh_root=dsh_root)
        except Exception as exc:
            summary["backfill"]["dsh"] = {"error": str(exc)}

    turns = select_recent_turns(iter_archive_turns(sdir), limit=0, since=None)
    state_path = cdir / "extract-state.json"
    processed: set = set()
    if state_path.exists():
        try:
            processed = set(json.loads(state_path.read_text(encoding="utf-8")).get("keys", []))
        except Exception:
            processed = set()
    turns = [t for t in turns if turn_key(t) not in processed]
    if limit:
        turns = turns[-limit:]
    keys = [turn_key(t) for t in turns]
    if not turns:
        summary["extract"] = {"turns": 0, "note": "no new turns"}
    else:
        if chat is None:
            try:
                client = _make_llm_client()
                chat = client.chat
                model = client.model
            except SystemExit as exc:
                summary["extract"] = {"error": str(exc), "turns": len(turns)}
        if chat is not None:
            result = propose_candidates(
                turns, chat, directory=cdir, model=model,
                batch_size=batch_size, sleep_between=sleep_between, turn_keys=keys,
                verify=verify,
            )
            new_keys = result.get("processed_keys", [])
            merged = sorted(processed | set(new_keys))
            cdir.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"keys": merged[-20000:]}, ensure_ascii=False), encoding="utf-8")
            result.pop("processed_keys", None)
            result["newly_processed"] = len(new_keys)
            summary["extract"] = result

    if apply:
        try:
            store = MemoryStore(base_path=mdir)
            summary["promote"] = promote_pending(store, directory=cdir, apply=True)
        except Exception as exc:
            summary["promote"] = {"error": str(exc)}
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sisyphus auto-learning pipeline")
    parser.add_argument("--sessions-dir", default=None)
    parser.add_argument("--candidates-dir", default=None)
    parser.add_argument("--memory-dir", default=None)
    parser.add_argument("--dsh-root", default=None)
    parser.add_argument("--skip-opencode", action="store_true")
    parser.add_argument("--skip-dsh", action="store_true")
    parser.add_argument("--limit", type=int, default=0, help="max new turns per run (0 = all)")
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--sleep", type=float, default=2.0, help="seconds between LLM batches")
    parser.add_argument("--apply", action="store_true", help="promote gate-passing pending candidates")
    parser.add_argument("--no-verify", action="store_true", help="skip the second-pass LLM quote verifier")
    parser.add_argument("--model", default="auto")
    args = parser.parse_args(argv)
    summary = run(
        sessions_dir=Path(args.sessions_dir) if args.sessions_dir else None,
        candidates_dir=Path(args.candidates_dir) if args.candidates_dir else None,
        memory_dir=Path(args.memory_dir) if args.memory_dir else None,
        dsh_root=Path(args.dsh_root) if args.dsh_root else None,
        include_opencode=not args.skip_opencode,
        include_dsh=not args.skip_dsh,
        limit=args.limit, batch_size=args.batch_size, sleep_between=args.sleep,
        apply=args.apply, model=args.model, verify=not args.no_verify,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
