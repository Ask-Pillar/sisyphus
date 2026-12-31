"""Raw session archive for completed OpenCode turns.

Completed user/assistant turns are appended to daily Markdown files under
``~/.omo/sessions/YYYY-MM-DD.md`` (or ``SISYPHUS_SESSIONS_DIR``). Archiving is
idempotent: message ids already written are recorded in
``<sessions_dir>/.archive-state.json`` so hook retries and tool-driven
continuations never duplicate entries.

This is the "evidence" layer that complements the curated MemoryStore: the
curated store holds verified long-lived lessons, while the archive keeps the
verbatim conversation for later lookup (see ``search_sessions``).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sisyphus.memory.tokenize import terms

MAX_MESSAGE_CHARS = 3000
MAX_STATE_ENTRIES = 5000
MAX_CONTENT_CHARS = 1500
_BLOCK_SEPARATOR = "\n---\n"
_STATE_FILENAME = ".archive-state.json"
_LOCK_FILENAME = ".archive.lock"


def sessions_dir_from_memory(memory_dir: Optional[Path] = None) -> Path:
    """Resolve the session archive dir: env override, else memory_dir/../sessions."""
    env = os.environ.get("SISYPHUS_SESSIONS_DIR")
    if env:
        return Path(env).expanduser()
    if memory_dir is not None:
        return Path(memory_dir).expanduser().parent / "sessions"
    mem_env = os.environ.get("SISYPHUS_MEMORY_DIR")
    base = Path(mem_env).expanduser() if mem_env else Path.home() / ".omo" / "memory"
    return base.parent / "sessions"


def _is_synthetic(msg: Dict[str, Any]) -> bool:
    return msg.get("synthetic") is True or msg.get("type") == "synthetic"


def _role(msg: Dict[str, Any]) -> str:
    role = msg.get("role")
    if role in ("user", "assistant"):
        return role
    mtype = msg.get("type")
    if mtype in ("user", "assistant"):
        return mtype
    return ""


def message_text(msg: Dict[str, Any]) -> str:
    """Extract only visible text parts (never reasoning/tool/synthetic payloads)."""
    if _is_synthetic(msg):
        return ""
    text = msg.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    parts: List[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type", "text") in ("text", ""):
                    value = part.get("text")
                    if isinstance(value, str):
                        parts.append(value)
    elif isinstance(content, dict):
        inner = content.get("text")
        if isinstance(inner, str):
            parts.append(inner)
        inner_parts = content.get("parts")
        if isinstance(inner_parts, list):
            for part in inner_parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
    joined = "\n".join(part.strip() for part in parts if part and part.strip())
    return joined.strip()


def _message_timestamp(msg: Dict[str, Any]) -> Optional[float]:
    value = None
    when = msg.get("time")
    if isinstance(when, dict):
        value = when.get("created")
    elif isinstance(when, (int, float)):
        value = when
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds /= 1000.0
        return seconds
    return None


def completed_turns(messages: Any) -> List[Dict[str, Any]]:
    """Collect user/assistant turns that have finished.

    A turn completes when an ``idle`` marker arrives after an assistant reply,
    when the assistant reports ``finish == "stop"``, or when the next user
    message begins a new turn.
    """
    if not isinstance(messages, list):
        return []
    turns: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    def flush() -> None:
        nonlocal current
        if current is not None and current["assistant"]:
            turns.append(current)
        current = None

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        if mtype == "idle" or msg.get("idle") is True:
            flush()
            continue
        if _is_synthetic(msg):
            continue
        role = _role(msg)
        if role == "user":
            text = message_text(msg)
            if not text:
                continue
            flush()
            current = {
                "user_id": str(msg.get("id") or ""),
                "user": text,
                "assistant": [],
                "assistant_id": "",
                "ts": _message_timestamp(msg),
            }
        elif role == "assistant" and current is not None:
            text = message_text(msg)
            if text:
                current["assistant"].append(text)
                if not current["assistant_id"] and msg.get("id"):
                    current["assistant_id"] = str(msg.get("id"))
            if msg.get("finish") in ("stop", "end_turn") and current["assistant"]:
                flush()
    return turns


def _entry_key(turn: Dict[str, Any], session_id: str) -> str:
    if turn.get("user_id"):
        return f"{session_id}:{turn['user_id']}:{turn.get('assistant_id', '')}"
    raw = session_id + "|" + turn["user"][:400] + "|" + "\n".join(turn["assistant"])[:400]
    return f"{session_id}:{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]}"


def _format_turn(turn: Dict[str, Any], session_id: str, ts: float) -> str:
    when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    header = f"## {when}" + (f" · {session_id}" if session_id else "")
    user_text = turn["user"][:MAX_MESSAGE_CHARS]
    assistant_text = "\n".join(turn["assistant"])[:MAX_MESSAGE_CHARS]
    return f"{header}\n\n**User**\n\n{user_text}\n\n**Assistant**\n\n{assistant_text}"


def _load_state(state_path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        entries = data.get("entries")
        if isinstance(entries, dict):
            cleaned = {
                str(key): float(value)
                for key, value in entries.items()
                if isinstance(value, (int, float))
            }
            return {"entries": cleaned}
    except Exception:
        pass
    return {"entries": {}}


@contextmanager
def _locked(sessions_dir: Path) -> Iterator[None]:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    lock_path = sessions_dir / _LOCK_FILENAME
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


def archive_messages(
    messages: Any,
    session_id: str = "",
    sessions_dir: Optional[Path] = None,
    state_path: Optional[Path] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Archive completed turns idempotently; returns counts and touched files."""
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    turns = completed_turns(messages)
    result: Dict[str, Any] = {"archived": 0, "skipped": 0, "total": len(turns), "files": []}
    if not turns:
        return result

    state_file = Path(state_path) if state_path else sdir / _STATE_FILENAME
    with _locked(sdir):
        state = _load_state(state_file)
        entries: Dict[str, float] = state["entries"]
        fallback_ts = float(now) if now is not None else time.time()
        touched: List[str] = []
        for turn in turns:
            key = _entry_key(turn, session_id)
            if key in entries:
                result["skipped"] += 1
                continue
            ts = turn.get("ts")
            if not isinstance(ts, (int, float)):
                ts = fallback_ts
            day = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
            path = sdir / f"{day}.md"
            block = _format_turn(turn, session_id, float(ts))
            if path.exists():
                content = path.read_text(encoding="utf-8")
                chunk = (_BLOCK_SEPARATOR + block + "\n") if content else (block + "\n")
                path.write_text(content + chunk, encoding="utf-8")
            else:
                path.write_text(f"# Session archive · {day}\n\n{block}\n", encoding="utf-8")
            entries[key] = float(ts)
            result["archived"] += 1
            if str(path) not in touched:
                touched.append(str(path))

        if result["archived"]:
            if len(entries) > MAX_STATE_ENTRIES:
                newest = sorted(entries.items(), key=lambda item: item[1], reverse=True)[:MAX_STATE_ENTRIES]
                entries = dict(newest)
            tmp_path = state_file.with_name(f".{state_file.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps({"entries": entries}, ensure_ascii=False), encoding="utf-8")
            os.replace(str(tmp_path), str(state_file))
        result["files"] = sorted(touched)
    return result


def _iter_blocks(sessions_dir: Path) -> Iterator[Tuple[str, str]]:
    files = sorted(sessions_dir.glob("????-??-??.md"), reverse=True)
    for path in files:
        date = path.stem
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        for chunk in text.split(_BLOCK_SEPARATOR):
            lines = chunk.strip().splitlines()
            if lines and lines[0].startswith("# Session archive"):
                lines = lines[1:]
                while lines and not lines[0].strip():
                    lines.pop(0)
            body = "\n".join(lines).strip()
            if body:
                yield date, body


def _snippet(chunk: str, query_terms: List[str], width: int = 220) -> str:
    text = re.sub(r"\s+", " ", chunk).strip()
    if not query_terms:
        return text[:width]
    lower = text.lower()
    positions = [lower.find(term) for term in query_terms if lower.find(term) >= 0]
    pos = min(positions) if positions else 0
    start = max(0, pos - width // 3)
    end = min(len(text), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end] + suffix


def search_sessions(
    query: str = "",
    limit: int = 5,
    days: Optional[int] = None,
    sessions_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Search archived turns; returns newest-first when query is empty."""
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    if not sdir.exists():
        return []
    try:
        limit = int(limit)
    except Exception:
        limit = 5
    limit = max(1, min(50, limit))
    cutoff: Optional[str] = None
    if days is not None:
        try:
            cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")
        except Exception:
            cutoff = None

    raw_query = (query or "").strip()
    q_terms = list(dict.fromkeys(terms(raw_query))) if raw_query else []
    q_lower = raw_query.lower()
    scored: List[Tuple[float, str, str]] = []

    for date, chunk in _iter_blocks(sdir):
        if cutoff is not None and date < cutoff:
            continue
        lower = chunk.lower()
        if q_terms:
            hits = [term for term in q_terms if term in lower]
            if not hits:
                continue
            score = len(hits) / max(1, len(q_terms))
            if q_lower and q_lower in lower:
                score += 0.5
            score += min(0.3, lower.count(q_terms[0]) * 0.05)
        else:
            score = 0.0
        scored.append((score, date, chunk))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    results: List[Dict[str, Any]] = []
    for score, date, chunk in scored[:limit]:
        header = chunk.splitlines()[0] if chunk else ""
        results.append(
            {
                "date": date,
                "header": header,
                "score": round(score, 4),
                "snippet": _snippet(chunk, q_terms),
                "content": chunk[:MAX_CONTENT_CHARS],
            }
        )
    return results


def _content_text(content: Any) -> str:
    """Extract visible text from an OpenCode inline content array."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type", "text") in ("text", ""):
            value = part.get("text")
            if isinstance(value, str):
                parts.append(value)
    return "\n".join(item for item in parts if item and item.strip()).strip()


def backfill_opencode_db(
    db_path: Optional[Path] = None,
    sessions_dir: Optional[Path] = None,
    include_children: bool = False,
    max_sessions: Optional[int] = None,
    directory_prefix: Optional[str] = None,
    include_temp: bool = False,
) -> Dict[str, Any]:
    """Backfill historical OpenCode sessions (opencode.db) into the raw archive.

    Reads session_v2 + session_message + session_part read-only and converts each
    session into the message list expected by archive_messages(). Idempotent:
    already-archived turns are skipped via the normal archive state file.
    """
    import sqlite3

    db = Path(db_path).expanduser() if db_path else Path.home() / ".local/share/opencode/opencode.db"
    if not db.exists():
        raise FileNotFoundError(f"opencode db not found: {db}")
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conditions = []
        params: List[Any] = []
        if not include_children:
            conditions.append("s.parent_id IS NULL")
        if directory_prefix:
            conditions.append("s.directory LIKE ?")
            params.append(directory_prefix + "%")
        if not include_temp:
            conditions.append("s.directory NOT LIKE '%/T/opencode/%'")
            conditions.append("s.directory NOT LIKE '/private/tmp/%'")
            conditions.append("s.directory NOT LIKE '/tmp/%'")
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        sessions = conn.execute(
            f"SELECT s.id, s.title, s.parent_id FROM session_v2 s {where} ORDER BY s.time_created",
            params,
        ).fetchall()
        if max_sessions:
            sessions = sessions[-max_sessions:]
        totals: Dict[str, Any] = {"sessions": 0, "archived_turns": 0, "files": set()}
        for session in sessions:
            sid = session["id"]
            messages = conn.execute(
                "SELECT id, type, seq, time_created, data FROM session_message WHERE session_id = ? ORDER BY seq",
                (sid,),
            ).fetchall()
            parts_by_message: Dict[str, List[sqlite3.Row]] = {}
            for part in conn.execute(
                "SELECT message_id, type, data FROM session_part WHERE session_id = ? ORDER BY message_id, ordinal",
                (sid,),
            ):
                parts_by_message.setdefault(part["message_id"], []).append(part)

            converted: List[Dict[str, Any]] = []
            for message in messages:
                try:
                    data = json.loads(message["data"] or "{}")
                except Exception:
                    data = {}
                mtype = message["type"]
                ts = (data.get("time") or {}).get("created") or message["time_created"]
                if mtype == "user":
                    text = data.get("text") if isinstance(data.get("text"), str) else _content_text(data.get("content"))
                    if isinstance(text, str) and text.strip():
                        converted.append({"id": message["id"], "role": "user", "type": "user",
                                          "text": text, "time": {"created": ts}})
                elif mtype == "assistant":
                    texts: List[str] = []
                    inline = _content_text(data.get("content"))
                    if inline:
                        texts.append(inline)
                    for part in parts_by_message.get(message["id"], []):
                        if part["type"] != "text":
                            continue
                        try:
                            pd = json.loads(part["data"] or "{}")
                        except Exception:
                            pd = {}
                        if isinstance(pd.get("text"), str) and pd["text"].strip():
                            texts.append(pd["text"])
                    converted.append({
                        "id": message["id"], "role": "assistant", "type": "assistant",
                        "text": "\n".join(texts).strip(), "finish": data.get("finish"),
                        "time": {"created": ts},
                    })
                elif mtype == "idle":
                    converted.append({"type": "idle", "time": {"created": ts}})
            result = archive_messages(converted, session_id=sid, sessions_dir=sdir)
            totals["sessions"] += 1
            totals["archived_turns"] += int(result.get("archived", 0))
            totals["files"].update(result.get("files", []))
        totals["files"] = sorted(totals["files"])
        return totals
    finally:
        conn.close()


def find_session_turns(sessions_dir: Optional[Path], session_id: str, limit: int = 60) -> List[Dict[str, str]]:
    """Return archived turns for one session id (most recent last)."""
    from sisyphus.memory.candidates import iter_archive_turns

    turns = [t for t in iter_archive_turns(sessions_dir) if t.get("session_id") == session_id]
    return turns[-limit:] if limit else turns


def prune_archive_sessions(sessions_dir: Optional[Path], session_ids: Any) -> Dict[str, Any]:
    """Remove archived turns belonging to the given session ids (e.g. temp test sessions)."""
    ids = {str(s) for s in session_ids}
    if not ids:
        return {"removed_turns": 0, "files": []}
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    removed = 0
    touched: List[str] = []
    for path in sorted(sdir.glob("????-??-??.md")):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        header = ""
        if lines and lines[0].startswith("# Session archive"):
            header = lines[0]
            rest = "\n".join(lines[1:]).strip()
        else:
            rest = text.strip()
        chunks = rest.split("\n---\n") if rest else []
        kept = []
        file_removed = 0
        for chunk in chunks:
            chunk_lines = [line for line in chunk.splitlines() if line.strip()]
            chunk_header = next((line for line in chunk_lines if line.startswith("## ")), "")
            sid = chunk_header.split(" · ")[1].strip() if " · " in chunk_header else ""
            if sid in ids:
                file_removed += 1
            else:
                kept.append(chunk.strip())
        if not file_removed:
            continue
        removed += file_removed
        if kept:
            new_text = ((header + "\n") if header else "") + "\n---\n".join(kept) + "\n"
            path.write_text(new_text, encoding="utf-8")
            touched.append(str(path))
        else:
            path.unlink()
    state_file = sdir / _STATE_FILENAME
    if state_file.exists():
        state = _load_state(state_file)
        state["entries"] = {
            key: value for key, value in state["entries"].items()
            if not any(key.startswith(sid + ":") for sid in ids)
        }
        state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return {"removed_turns": removed, "files": sorted(touched)}


def _read_dsh_session(path: Path) -> str:
    """Decode a DSH session.v4.jsonl.zstd file (Python 3.14 stdlib zstd or zstandard)."""
    try:
        from compression import zstd  # Python 3.14+
        return zstd.decompress(path.read_bytes()).decode("utf-8", "ignore")
    except ImportError:
        try:
            import zstandard  # optional fallback
            return zstandard.ZstdDecompressor().decompress(path.read_bytes()).decode("utf-8", "ignore")
        except Exception as exc:
            raise RuntimeError("zstd support is required to read DSH sessions") from exc


def backfill_dsh_sessions(sessions_dir: Optional[Path] = None, dsh_root: Optional[Path] = None,
                          max_sessions: Optional[int] = None) -> Dict[str, Any]:
    """Import DSH desktop sessions (~/.dsh/sessions/*/*/session.v4.jsonl.zstd) into the archive.

    Only visible user/assistant text is kept (reasoning/tool events are skipped); turns are
    closed at turn/end, and archive_messages() dedupes by message ids, so reruns are idempotent.
    """
    sdir = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory()
    root = Path(dsh_root).expanduser() if dsh_root else Path.home() / ".dsh" / "sessions"
    files = sorted(root.glob("*/*/session.v4.jsonl.zstd"))
    if max_sessions:
        files = files[-max_sessions:]
    totals: Dict[str, Any] = {"sessions": 0, "archived_turns": 0, "files": set(), "skipped": 0}
    for path in files:
        try:
            text = _read_dsh_session(path)
        except Exception:
            totals["skipped"] += 1
            continue
        session_id = path.parent.name
        messages: List[Dict[str, Any]] = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except Exception:
                continue
            etype = event.get("type")
            data = event.get("data") or {}
            ts = event.get("time")
            if etype == "session":
                session_id = str(event.get("id") or session_id)
            elif etype == "user/message":
                body = _content_text(data.get("content"))
                if body:
                    messages.append({
                        "id": str(data.get("id") or f"dsh-{event.get('seq')}"), "role": "user",
                        "content": [{"type": "text", "text": body}], "time": {"created": ts},
                    })
            elif etype == "assistant/message":
                message = data.get("message") or {}
                body = _content_text(message.get("content"))
                if body:
                    messages.append({
                        "id": f"dsh-{session_id}-{event.get('seq')}", "role": "assistant",
                        "content": [{"type": "text", "text": body}], "time": {"created": ts},
                    })
            elif etype == "turn/end":
                messages.append({"type": "idle", "time": {"created": ts}})
        if messages:
            messages.append({"type": "idle"})
        result = archive_messages(messages, session_id=session_id, sessions_dir=sdir)
        totals["sessions"] += 1
        totals["archived_turns"] += int(result.get("archived", 0))
        totals["files"].update(result.get("files", []))
    totals["files"] = sorted(totals["files"])
    return totals


def main(argv: Optional[List[str]] = None) -> int:
    """Tiny CLI: `ingest` (JSON messages on stdin) or `search <query>`."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Sisyphus raw session archive")
    parser.add_argument("command", choices=["ingest", "search", "backfill-opencode", "backfill-dsh", "prune"])
    parser.add_argument("query", nargs="?", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--sessions-dir", default=None)
    parser.add_argument("--db", default=None)
    parser.add_argument("--include-children", action="store_true")
    parser.add_argument("--include-temp", action="store_true", help="also import sessions from temp test dirs")
    parser.add_argument("--max-sessions", type=int, default=None)
    parser.add_argument("--directory", default=None, help="only sessions under this directory prefix")
    parser.add_argument("--prune-session", action="append", default=[], help="session id to prune (repeatable)")
    parser.add_argument("--dsh-root", default=None, help="DSH sessions root (default ~/.dsh/sessions)")
    args = parser.parse_args(argv)

    sdir = Path(args.sessions_dir).expanduser() if args.sessions_dir else None
    if args.command == "backfill-opencode":
        totals = backfill_opencode_db(db_path=Path(args.db) if args.db else None,
                                      sessions_dir=sdir,
                                      include_children=args.include_children,
                                      max_sessions=args.max_sessions,
                                      directory_prefix=args.directory,
                                      include_temp=args.include_temp)
        sys.stdout.write(json.dumps(totals, ensure_ascii=False) + "\n")
        return 0
    if args.command == "backfill-dsh":
        totals = backfill_dsh_sessions(sessions_dir=sdir,
                                       dsh_root=Path(args.dsh_root) if args.dsh_root else None,
                                       max_sessions=args.max_sessions)
        sys.stdout.write(json.dumps(totals, ensure_ascii=False) + "\n")
        return 0
    if args.command == "prune":
        result = prune_archive_sessions(sdir, args.prune_session)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    if args.command == "ingest":
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except Exception:
            payload = {}
        messages = payload.get("messages", payload if isinstance(payload, list) else [])
        session_id = args.session or str(payload.get("session_id", "")) if isinstance(payload, dict) else args.session
        result = archive_messages(messages, session_id=session_id, sessions_dir=sdir)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0
    results = search_sessions(args.query, limit=args.limit, days=args.days, sessions_dir=sdir)
    sys.stdout.write(json.dumps({"results": results, "count": len(results)}, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
