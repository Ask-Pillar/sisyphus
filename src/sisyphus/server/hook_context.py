"""Stateless-friendly hook entrypoint for OpenCode context injection.

Usage (from OpenCode plugin or shell):
    echo '{"session_id":"s1","query":"...","cwd":"..."}' | python3 -m sisyphus.server.hook_context

Outputs a single JSON object on stdout:
    {"context": "<sisyphus_context>...</sisyphus_context>" or "", "turn": N, "cached": bool}

Per-session trigger/backoff state is kept in <memory_dir>/cache/turn_state.json
so repeated model calls inside one tool-driven turn reuse the cached block instead
of re-running retrieval or advancing the turn counter.
"""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

logger = logging.getLogger(__name__)

STATE_TTL_SECONDS = 7 * 24 * 3600


def _memory_dir() -> Path:
    env = os.environ.get("SISYPHUS_MEMORY_DIR")
    return Path(env).expanduser() if env else Path.home() / ".omo" / "memory"


@contextmanager
def _locked_state(cache_dir: Path) -> Iterator[Dict[str, Any]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / "turn_state.lock"
    state_path = cache_dir / "turn_state.json"

    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state: Dict[str, Any] = {}
        if state_path.exists():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except Exception:
                state = {}

        now = time.time()
        sessions = state.get("sessions")
        if not isinstance(sessions, dict):
            sessions = {}
        sessions = {
            sid: s for sid, s in sessions.items()
            if isinstance(s, dict) and now - float(s.get("updated_ts", 0)) < STATE_TTL_SECONDS
        }
        state["sessions"] = sessions

        yield state

        tmp_path = cache_dir / f".turn_state.{os.getpid()}.tmp"
        tmp_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp_path), str(state_path))
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(lock_fd)


def compute_hook_context(
    session_id: str,
    query: str,
    cwd: Optional[str] = None,
    max_chars: int = 3500,
    store_dir: Optional[Path] = None,
    prev_user_message: Optional[str] = None,
    messages: Optional[list] = None,
    sessions_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Compute (or fetch cached) context block for a given session turn.

    When OpenCode supplies ``messages``, completed turns are first archived
    (idempotently) to the raw session log so later sessions can search them.
    """
    from sisyphus.memory.store import MemoryStore
    from sisyphus.memory.context import AgentMemory

    mem_dir = Path(store_dir) if store_dir else _memory_dir()
    cache_dir = mem_dir / "cache"
    query = (query or "").strip()
    q_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()

    archived = 0
    if messages:
        try:
            from sisyphus.memory.session_log import archive_messages, sessions_dir_from_memory

            target_sessions = Path(sessions_dir) if sessions_dir else sessions_dir_from_memory(mem_dir)
            archived = int(archive_messages(messages, session_id=session_id, sessions_dir=target_sessions).get("archived", 0))
        except Exception as exc:
            logger.warning("session archive failed: %s", exc)

    with _locked_state(cache_dir) as state:
        sess = state["sessions"].get(session_id, {})
        turn = int(sess.get("turn", 0))
        last_msg = sess.get("last_message", "")
        misses = int(sess.get("consecutive_misses", 0))
        backoff_until = int(sess.get("backoff_until", 0))

        # Idempotent within the same user prompt (tool continuations / retries).
        if query and sess.get("last_query_hash") == q_hash and "last_block" in sess:
            return {
                "context": sess.get("last_block", ""),
                "turn": turn,
                "cached": True,
                "archived": archived,
                "consecutive_misses": misses,
                "backoff_until": backoff_until,
            }

        next_turn = max(1, turn + 1)
        effective_last = last_msg if last_msg else (prev_user_message or "")

        store = MemoryStore(base_path=mem_dir)
        agent = AgentMemory(store, cwd=Path(cwd) if cwd else None)
        block = agent.before_turn(
            query,
            max_chars=max_chars,
            turn=next_turn,
            last_message=effective_last if effective_last else None,
            tools_hint=True,
            consecutive_misses=misses,
            backoff_until=backoff_until,
        )

        state["sessions"][session_id] = {
            "turn": next_turn,
            "last_message": query,
            "last_query_hash": q_hash,
            "last_block": block,
            "consecutive_misses": agent._consecutive_misses,
            "backoff_until": agent._backoff_until,
            "updated_ts": time.time(),
        }
        return {
            "context": block,
            "turn": next_turn,
            "cached": False,
            "archived": archived,
            "consecutive_misses": agent._consecutive_misses,
            "backoff_until": agent._backoff_until,
        }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Sisyphus context hook")
    parser.add_argument("--session", "-s", default=None)
    parser.add_argument("--query", "-q", default=None)
    parser.add_argument("--cwd", default=None)
    parser.add_argument("--max-chars", type=int, default=3500)
    args = parser.parse_args(argv)

    payload: Dict[str, Any] = {}
    if not sys.stdin.isatty():
        raw = sys.stdin.read()
        if raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = {}

    session_id = args.session or payload.get("session_id") or "default"
    query = args.query if args.query is not None else payload.get("query", "")
    cwd = args.cwd or payload.get("cwd")
    max_chars = args.max_chars if args.max_chars != 3500 else int(payload.get("max_chars", 3500))
    prev_msg = payload.get("prev_user_message")
    messages = payload.get("messages")
    sessions_dir = payload.get("sessions_dir")

    try:
        result = compute_hook_context(
            session_id=session_id,
            query=query,
            cwd=cwd,
            max_chars=max_chars,
            prev_user_message=prev_msg,
            messages=messages if isinstance(messages, list) else None,
            sessions_dir=Path(sessions_dir) if isinstance(sessions_dir, str) and sessions_dir else None,
        )
    except Exception as exc:
        logger.warning("hook_context failed: %s", exc)
        result = {"context": "", "turn": 0, "cached": False, "error": str(exc)}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
