"""Human-facing companion web UI for the Sisyphus memory system.

MCP is the model-facing protocol (stdio); this module is the human-facing
counterpart: a zero-dependency localhost dashboard that reads the same files
(MemoryStore, session archive, candidates, eval results) and lets you browse
memories, search the raw session archive, and review candidate memories.

Usage:
    python3 -m sisyphus.server.webapp --port 8765
Then open http://127.0.0.1:8765/
"""
from __future__ import annotations

import argparse
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from sisyphus.eval_gate import evaluate as evaluate_gates
from sisyphus.memory.store import MemoryStore
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.session_log import find_session_turns, search_sessions, sessions_dir_from_memory
from sisyphus.memory.candidates import (
    candidates_dir as default_candidates_dir,
    load_candidates,
    promote_candidate,
    save_candidates,
    supersede_with_candidate,
    undo_candidate,
)
from sisyphus.memory.tokenize import keywords


def _memory_dir(memory_dir: Optional[Path] = None) -> Path:
    if memory_dir is not None:
        return Path(memory_dir).expanduser()
    return Path(os.environ.get("SISYPHUS_MEMORY_DIR", Path.home() / ".omo" / "memory")).expanduser()


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _archive_stats(sessions_dir: Path) -> Dict[str, Any]:
    state_file = sessions_dir / ".archive-state.json"
    turns = 0
    if state_file.exists():
        try:
            turns = len(json.loads(state_file.read_text(encoding="utf-8")).get("entries", {}))
        except Exception:
            turns = 0
    days = len(list(sessions_dir.glob("????-??-??.md"))) if sessions_dir.exists() else 0
    return {"turns": turns, "days": days}


def _daily_archive(sessions_dir: Path, days: int = 14) -> List[Dict[str, Any]]:
    today = date.today()
    out = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        path = sessions_dir / f"{day.strftime('%Y-%m-%d')}.md"
        turns = 0
        if path.exists():
            turns = sum(1 for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.startswith("## "))
        out.append({"date": day.strftime("%m-%d"), "count": turns})
    return out


def _daily_memories(memories: List[Any], days: int = 14) -> List[Dict[str, Any]]:
    today = date.today()
    counts: Dict[str, int] = {}
    for memory in memories:
        created = getattr(memory, "created_at", "") or ""
        try:
            day = datetime.fromisoformat(created.replace("Z", "+00:00")).date()
        except Exception:
            continue
        counts[day.strftime("%Y-%m-%d")] = counts.get(day.strftime("%Y-%m-%d"), 0) + 1
    out = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        out.append({"date": day.strftime("%m-%d"), "count": counts.get(day.strftime("%Y-%m-%d"), 0)})
    return out

RADAR_AXES = [
    ("multi-session", "多会话"),
    ("temporal-reasoning", "时间推理"),
    ("knowledge-update", "知识更新"),
    ("single-session-user", "单会话·用户"),
    ("single-session-assistant", "单会话·助手"),
    ("single-session-preference", "偏好"),
]


def _eval_rows(repo_root: Path, filename: str) -> List[Dict[str, Any]]:
    path = repo_root / "evals" / filename
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    rows = data.get("rows") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else []


def _eval_by_type(rows: List[Dict[str, Any]], value_key: str) -> Dict[str, float]:
    valid = {key for key, _ in RADAR_AXES}
    agg: Dict[str, List[int]] = {}
    for row in rows:
        if row.get("abstention"):
            continue
        category = row.get("category")
        if category not in valid:
            continue
        value = row.get(value_key)
        if value is None:
            continue
        agg.setdefault(category, []).append(1 if value else 0)
    return {key: round(sum(values) / len(values) * 100, 1) for key, values in agg.items() if values}


def _load_evals(repo_root: Path) -> List[Dict[str, Any]]:
    evals_dir = repo_root / "evals"
    results = []
    if evals_dir.is_dir():
        for path in sorted(evals_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict) and isinstance(data.get("summary"), dict):
                mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
                results.append({"file": path.name, "summary": data["summary"], "mtime": mtime})
    return results


def _snapshot_count(memory_dir: Path) -> int:
    root = memory_dir.parent / "snapshots"
    return len([p for p in root.iterdir() if p.is_dir()]) if root.exists() else 0


class State:
    def __init__(self, memory_dir: Path, sessions_dir: Path, cadir: Path, repo_root: Path):
        self.memory_dir = memory_dir
        self.sessions_dir = sessions_dir
        self.candidates_dir = cadir
        self.repo_root = repo_root
        self.store = MemoryStore(base_path=memory_dir)
        self.refined = RefinedStore(base_path=memory_dir)

    def overview(self) -> Dict[str, Any]:
        raw = self.store.list()
        refined = self.refined.list_refined()
        all_memories = raw + refined
        active = sum(1 for m in all_memories if m.status == "active")
        by_type: Dict[str, int] = {}
        for m in all_memories:
            for t in (m.types or []):
                by_type[t] = by_type.get(t, 0) + 1
        candidates = load_candidates(self.candidates_dir)
        by_status: Dict[str, int] = {}
        for cand in candidates:
            status = cand.get("status", "pending")
            by_status[status] = by_status.get(status, 0) + 1
        recent = sorted(all_memories, key=lambda m: m.updated_at or m.created_at or "", reverse=True)[:8]
        recent_short = [
            {"id": m.id, "title": m.title, "types": m.types, "importance": m.importance,
             "updated_at": m.updated_at, "status": m.status,
             "preview": (m.content or "").replace("\n", " ")[:140]}
            for m in recent
        ]
        return {
            "memories": {"total": len(all_memories), "raw": len(raw), "refined": len(refined), "active": active},
            "by_type": by_type,
            "daily_archive": _daily_archive(self.sessions_dir),
            "daily_memories": _daily_memories(all_memories),
            "recent_memories": recent_short,
            "archive": _archive_stats(self.sessions_dir),
            "candidates": {"total": len(candidates), "by_status": by_status},
            "snapshots": _snapshot_count(self.memory_dir),
            "evals": _load_evals(self.repo_root),
            "effect": self.effect(),
        }


    def effect(self) -> Dict[str, Any]:
        """Plain-language effect scorecard derived from the latest eval results."""
        evals = {e["file"]: e.get("summary") or {} for e in _load_evals(self.repo_root)}

        def val(name, *keys):
            summary = evals.get(name) or {}
            for key in keys:
                v = summary.get(key)
                if isinstance(v, (int, float)):
                    return float(v)
            return None

        specs = [
            ("retrieval", "找得到", "LongMemEval S 500 题：正确证据 session 进 Top-5 的比例",
             "public_results_longmemeval_s_500.json", ("hit_at_k",), 0.25, 0.90),
            ("answer", "答得对", "端到端 60 题：根据检索上下文回答，官方 judge 判定的正确率",
             "e2e_lme_s_fact60_adaptive_v1prompt.json", ("fact_accuracy",), 0.35, 0.70),
            ("abstain", "不乱说", "30 道弃答题：正确回答“未提及”的比例",
             "e2e_lme_s_abs30_adaptive_v1prompt.json", ("abstention_accuracy",), 0.20, 0.95),
            ("paraphrase", "换个说法也能找到", "LoCoMo 1,986 题改写提问：证据轮次进 Top-5 的比例",
             "public_results_locomo_1986.json", ("hit_at_k",), 0.20, 0.70),
        ]
        dims = []
        weighted = 0.0
        weight_sum = 0.0
        for key, label, hint, filename, keys, weight, target in specs:
            value = val(filename, *keys)
            if value is None:
                continue
            pct = round(value * 100, 1)
            status = "good" if pct >= 80 else ("ok" if pct >= 60 else "bad")
            dims.append({
                "key": key, "label": label, "hint": hint, "value": pct,
                "target": round(target * 100), "status": status, "weight": weight, "file": filename,
            })
            weighted += pct * weight
            weight_sum += weight
        score = round(weighted / weight_sum, 1) if weight_sum else None
        if score is None:
            grade = "未评测"
        elif score >= 80:
            grade = "强"
        elif score >= 65:
            grade = "中上"
        elif score >= 50:
            grade = "中等"
        else:
            grade = "起步"
        lme_rows = _eval_rows(self.repo_root, "public_results_longmemeval_s_500.json")
        e2e_rows = _eval_rows(self.repo_root, "e2e_lme_s_fact60_adaptive_v1prompt.json")
        retrieval_by_type = _eval_by_type(lme_rows, "hit")
        e2e_by_type = _eval_by_type(e2e_rows, "judge_label")
        radar = {
            "axes": [{"key": key, "label": label} for key, label in RADAR_AXES],
            "retrieval": [retrieval_by_type.get(key, 0) for key, _ in RADAR_AXES],
            "e2e": [e2e_by_type.get(key, 0) for key, _ in RADAR_AXES],
        }
        dim_values = {d["key"]: d["value"] for d in dims}
        base = 0.0
        for key, weight in (("retrieval", 0.25), ("abstain", 0.20), ("paraphrase", 0.20)):
            if key in dim_values:
                base += dim_values[key] * weight
        history = []
        for item in _load_evals(self.repo_root):
            fa = (item.get("summary") or {}).get("fact_accuracy")
            if isinstance(fa, (int, float)):
                history.append({
                    "file": item["file"], "mtime": item.get("mtime", ""),
                    "e2e": round(fa * 100, 1), "score": round(base + 0.35 * fa * 100, 1),
                })
        history.sort(key=lambda h: str(h.get("mtime", "")))
        gap = None
        if score is not None and score < 80:
            missing = round(80 - score, 1)
            options = []
            for d in dims:
                if d["value"] >= 100:
                    continue
                need = round(d["value"] + missing / d["weight"], 1) if d["weight"] else None
                if need is not None and need <= 100:
                    options.append({"label": d["label"], "current": d["value"], "needed": need, "target": d["target"]})
            options.sort(key=lambda o: o["needed"])
            gap = {"target": 80, "missing": missing, "options": options[:3]}
        return {
            "score": score,
            "grade": grade,
            "dimensions": dims,
            "radar": radar,
            "score_history": history,
            "gap_to_80": gap,
            "gate": evaluate_gates(self.repo_root),
            "untested": [
                {"label": "自动学习", "hint": "候选层 + 验证门已实现；真实会话上尚未产出经过验证的候选"},
                {"label": "自我纠错", "hint": "supersede / TTL / 快照已实现；尚未在真实冲突上自动演练"},
            ],
        }

    def memories(self, query: str = "", type_filter: str = "") -> List[Dict[str, Any]]:
        memories = self.store.list() + self.refined.list_refined()
        if type_filter:
            memories = [m for m in memories if type_filter in (m.types or [])]
        if query.strip():
            terms = keywords(query)
            memories = [m for m in memories
                        if terms & keywords(f"{m.title} {m.content} {' '.join(m.tags or [])}")]
        memories.sort(key=lambda m: m.updated_at or m.created_at or "", reverse=True)
        out = []
        for m in memories:
            content = (m.content or "").replace("\n", " ")
            out.append({
                "id": m.id, "title": m.title, "types": m.types, "importance": m.importance,
                "tags": m.tags[:6], "status": m.status, "source": m.source,
                "updated_at": m.updated_at, "created_at": m.created_at,
                "preview": content[:180], "evidence_count": len(m.evidence or []),
            })
        return out



    def candidates(self) -> List[Dict[str, Any]]:
        """Candidates enriched with the conflicting memory (if any) for side-by-side review."""
        items = load_candidates(self.candidates_dir)
        for cand in items:
            reason = str(cand.get("reason", ""))
            target_id = ""
            if reason.startswith("overlaps:"):
                target_id = reason[len("overlaps:"):]
            elif reason.startswith("supersedes:"):
                target_id = reason[len("supersedes:"):]
            if target_id:
                memory = self.store.get(target_id) or self.refined.get(target_id)
                if memory is not None:
                    cand["conflict_memory"] = {
                        "id": memory.id, "title": memory.title, "content": memory.content,
                        "types": memory.types, "importance": memory.importance,
                        "status": memory.status, "updated_at": memory.updated_at,
                        "tags": memory.tags,
                    }
        return items

    def graph(self) -> Dict[str, Any]:
        memories = self.store.list() + self.refined.list_refined()
        by_id = {m.id: m for m in memories}
        nodes = [{
            "id": m.id, "title": (m.title or "")[:48], "type": (m.types or [""])[0],
            "importance": m.importance, "status": m.status,
        } for m in memories]
        edges: List[Dict[str, Any]] = []
        seen = set()
        def add(a, b, kind, **extra):
            if a not in by_id or b not in by_id or a == b:
                return
            key = tuple(sorted((a, b)))
            if key in seen:
                return
            seen.add(key)
            edges.append({"source": a, "target": b, "kind": kind, **extra})
        for m in memories:
            for target in (m.evidence or []):
                add(m.id, target, "evidence")
            for link in (m.links or []):
                add(m.id, link, "link")
            if m.supersedes:
                add(m.id, m.supersedes, "supersede")
        tag_map: Dict[str, List[str]] = {}
        for m in memories:
            for tag in (m.tags or []):
                tag_map.setdefault(tag, []).append(m.id)
        for tag, ids in tag_map.items():
            if 2 <= len(ids) <= 8:
                for i in range(len(ids)):
                    for j in range(i + 1, len(ids)):
                        if len(edges) >= 500:
                            break
                        add(ids[i], ids[j], "tag", tag=tag)
        return {"nodes": nodes, "edges": edges}

    def memory(self, mem_id: str) -> Optional[Dict[str, Any]]:
        m = self.store.get(mem_id) or self.refined.get(mem_id)
        if m is None:
            return None
        return {
            "id": m.id, "title": m.title, "types": m.types, "content": m.content,
            "tags": m.tags, "importance": m.importance, "status": m.status,
            "source": m.source, "session_id": m.session_id, "evidence": m.evidence,
            "created_at": m.created_at, "updated_at": m.updated_at,
            "valid_from": m.valid_from, "valid_to": m.valid_to,
            "supersedes": m.supersedes, "superseded_by": m.superseded_by,
            "confidence": m.confidence, "last_verified_at": m.last_verified_at,
            "ttl_days": m.ttl_days, "links": m.links,
        }


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep stdout clean; log to stderr
            print("[webapp]", self.address_string(), fmt % args, file=os.sys.stderr)

        def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: Any, status: int = 200):
            self._send(status, _json_bytes(payload))

        def _get(self):
            url = urlparse(self.path)
            path = url.path
            query = parse_qs(url.query)
            if path == "/" or path == "/index.html":
                return self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/overview":
                return self._json(state.overview())
            if path == "/api/memories":
                q = (query.get("q") or [""])[0]
                t = (query.get("type") or [""])[0]
                return self._json({"memories": state.memories(q, t)})
            if path.startswith("/api/memory/"):
                mem_id = path[len("/api/memory/"):]
                item = state.memory(mem_id)
                if item is None:
                    return self._json({"error": "not found"}, 404)
                return self._json(item)
            if path == "/api/candidates":
                return self._json({"candidates": state.candidates()})
            if path == "/api/archive":
                q = (query.get("q") or [""])[0]
                days = query.get("days")
                try:
                    days_i = int(days[0]) if days else None
                except Exception:
                    days_i = None
                return self._json({"results": search_sessions(q, limit=20, days=days_i, sessions_dir=state.sessions_dir)})
            if path == "/api/evals":
                return self._json({"evals": _load_evals(state.repo_root)})
            if path == "/api/graph":
                return self._json(state.graph())
            if path == "/api/session":
                sid = (query.get("id") or [""])[0]
                turns = find_session_turns(state.sessions_dir, sid, limit=60) if sid else []
                return self._json({"session_id": sid, "turns": turns})
            return self._json({"error": "not found"}, 404)

        def _post(self):
            url = urlparse(self.path)
            path = url.path
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length > 65536:
                return self._json({"error": "body too large"}, 413)
            if length:
                self.rfile.read(length)
            m = re.match(r"^/api/candidates/([^/]+)/(promote|reject|supersede|undo)$", path)
            if m:
                candidate_id, action = m.group(1), m.group(2)
                if action == "undo":
                    result = undo_candidate(candidate_id, state.store, directory=state.candidates_dir)
                    return self._json(result, 200 if result.get("ok") else 409)
                if action == "supersede":
                    result = supersede_with_candidate(candidate_id, state.store, directory=state.candidates_dir)
                    return self._json(result, 200 if result.get("ok") else 409)
                if action == "reject":
                    candidates = load_candidates(state.candidates_dir)
                    for cand in candidates:
                        if cand.get("id") == candidate_id:
                            cand["status"] = "rejected"
                            save_candidates(candidates, state.candidates_dir)
                            return self._json({"ok": True, "status": "rejected"})
                    return self._json({"ok": False, "error": "not found"}, 404)
                result = promote_candidate(candidate_id, state.store, directory=state.candidates_dir)
                return self._json(result, 200 if result.get("ok") else 409)
            return self._json({"error": "not found"}, 404)

        def do_GET(self):  # noqa: N802
            try:
                return self._get()
            except Exception as exc:
                import traceback
                traceback.print_exc()
                self._json({"ok": False, "error": str(exc)}, 500)

        def do_POST(self):  # noqa: N802
            try:
                return self._post()
            except Exception as exc:
                import traceback
                traceback.print_exc()
                self._json({"ok": False, "error": str(exc)}, 500)

    return Handler


def create_server(port: int = 8765, host: str = "127.0.0.1", memory_dir: Optional[Path] = None,
                  sessions_dir: Optional[Path] = None, cadir: Optional[Path] = None,
                  repo_root: Optional[Path] = None) -> ThreadingHTTPServer:
    mem = _memory_dir(memory_dir)
    sessions = Path(sessions_dir).expanduser() if sessions_dir else sessions_dir_from_memory(mem)
    candidates = Path(cadir).expanduser() if cadir else default_candidates_dir(sessions)
    state = State(mem, sessions, candidates, Path(repo_root) if repo_root else _repo_root())
    server = ThreadingHTTPServer((host, port), make_handler(state))
    return server


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sisyphus local memory dashboard")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--memory-dir", default=None)
    parser.add_argument("--sessions-dir", default=None)
    parser.add_argument("--candidates-dir", default=None)
    args = parser.parse_args(argv)
    server = create_server(args.port, args.host,
                           Path(args.memory_dir) if args.memory_dir else None,
                           Path(args.sessions_dir) if args.sessions_dir else None,
                           Path(args.candidates_dir) if args.candidates_dir else None)
    print(f"Sisyphus dashboard: http://{args.host}:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sisyphus 记忆系统</title>
<style>
:root{--bg:#0b0e14;--panel:#12161f;--panel2:#171c27;--border:#222a38;--fg:#e6e9ef;--muted:#8b93a5;--accent:#6ea8fe;--purple:#b98cff;--green:#3fb950;--amber:#d29922;--red:#f85149}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB",sans-serif;font-size:13px;line-height:1.5;-webkit-font-smoothing:antialiased}
.app{display:flex;min-height:100vh}
.sidebar{width:212px;flex:0 0 212px;border-right:1px solid var(--border);background:var(--panel);padding:16px 10px;display:flex;flex-direction:column;gap:4px;position:sticky;top:0;height:100vh}
.brand{display:flex;gap:10px;align-items:center;padding:4px 8px 16px}
.logo{width:30px;height:30px;border-radius:8px;background:linear-gradient(135deg,#6ea8fe,#b98cff);display:flex;align-items:center;justify-content:center;font-weight:700;color:#0b0e14;font-size:15px}
.brand .name{font-size:14px;font-weight:600;letter-spacing:.2px}
.brand .tag{font-size:11px;color:var(--muted)}
.nav-item{display:flex;align-items:center;gap:9px;width:100%;padding:8px 10px;border-radius:8px;border:0;background:transparent;color:var(--muted);font-size:13px;cursor:pointer;text-align:left}
.nav-item:hover{color:var(--fg);background:var(--panel2)}
.nav-item.active{color:var(--fg);background:var(--panel2);box-shadow:inset 2px 0 0 var(--accent)}
.nav-item .ico{width:16px;text-align:center;opacity:.9}
.nav-badge{margin-left:auto;background:rgba(210,153,34,.18);color:var(--amber);border-radius:10px;font-size:11px;padding:0 6px;line-height:17px}
.side-foot{margin-top:auto;padding:10px 8px;color:var(--muted);font-size:11px;border-top:1px solid var(--border)}
.main{flex:1;min-width:0}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:16px 24px;border-bottom:1px solid var(--border);background:rgba(11,14,20,.85);position:sticky;top:0;z-index:4;backdrop-filter:blur(8px)}
.topbar h1{font-size:17px;font-weight:650}
.topbar p{font-size:12px;color:var(--muted);margin-top:2px}
.content{padding:20px 24px 60px;max-width:1180px}
.effect-top{display:flex;gap:22px;align-items:center;flex-wrap:wrap}
.effect-ring{width:140px;height:140px;border-radius:50%;display:flex;align-items:center;justify-content:center;flex:0 0 auto}
.effect-inner{width:108px;height:108px;border-radius:50%;background:var(--panel);display:flex;flex-direction:column;align-items:center;justify-content:center}
.effect-inner .num{font-size:30px;font-weight:700;line-height:1}
.effect-inner .lbl{font-size:11px;color:var(--muted);margin-top:4px}
.effect-dims{flex:1;min-width:260px;display:flex;flex-direction:column;gap:10px}
.dim-head{display:flex;justify-content:space-between;font-size:12px;gap:8px}
.dim-label{font-weight:550}
.dim-val{color:var(--muted);white-space:nowrap}
.dim-track{height:7px;border-radius:4px;background:var(--panel2);overflow:hidden;margin-top:3px;position:relative}
.dim-fill{height:100%;border-radius:4px}
.dim-target{position:absolute;top:-2px;bottom:-2px;width:2px;background:rgba(255,255,255,.35)}
.dim-hint{font-size:11px;color:var(--muted);margin-top:2px}
.effect-note{font-size:11.5px;color:var(--muted);margin-top:10px}
.effect-untested{margin-top:8px;font-size:11.5px;color:var(--muted)}
.kpi-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.kpi{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:12px 14px}
.kpi-label{font-size:11.5px;color:var(--muted)}
.kpi-value{font-size:22px;font-weight:650;margin-top:2px;letter-spacing:-.3px}
.kpi-value.ok{color:var(--green)} .kpi-value.warn{color:var(--amber)}
.kpi-hint{font-size:11px;color:var(--muted);margin-top:3px}
.charts{display:grid;grid-template-columns:1fr 1.4fr;gap:12px;margin-bottom:14px}
@media(max-width:860px){.charts{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:14px 16px;margin-bottom:14px}
.panel-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.panel h3{font-size:13px;font-weight:600}
button.link{background:none;border:0;color:var(--accent);cursor:pointer;font-size:12px;padding:0}
.donut-wrap{display:flex;align-items:center;gap:20px;flex-wrap:wrap}
.donut{width:130px;height:130px;border-radius:50%;position:relative;flex:0 0 auto}
.donut-hole{position:absolute;inset:16px;border-radius:50%;background:var(--panel);display:flex;flex-direction:column;align-items:center;justify-content:center}
.donut-hole b{font-size:19px} .donut-hole span{font-size:10px;color:var(--muted)}
.legend{display:flex;flex-direction:column;gap:4px;min-width:150px}
.legend-row{display:flex;align-items:center;gap:6px;font-size:12px}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.legend-name{flex:1} .legend-val{color:var(--muted)}
.bars{display:flex;align-items:flex-end;gap:4px;height:110px;padding-top:6px}
.bar-day{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;min-width:0}
.bar-track{height:80px;width:100%;display:flex;align-items:flex-end;justify-content:center;gap:1px}
.bar{width:40%;border-radius:2px 2px 0 0;min-height:1px;background:var(--accent);opacity:.85}
.bar.mem{background:var(--purple)}
.bar-label{font-size:9px;color:var(--muted);white-space:nowrap}
.bar-legend{display:flex;gap:12px;font-size:11px;color:var(--muted);margin-top:4px}
.eval-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px}
.eval-card{border:1px solid var(--border);background:var(--panel2);border-radius:8px;padding:10px 12px}
.eval-card .eval-name{font-size:11.5px;color:var(--muted);margin-bottom:4px}
.eval-card .eval-main{font-size:19px;font-weight:650}
.eval-card .eval-main span{font-size:11px;color:var(--muted);font-weight:400;margin-left:4px}
.eval-card .eval-sub{font-size:11px;color:var(--muted);margin-top:3px}
.mem-row{display:flex;gap:10px;padding:9px 0;border-bottom:1px solid var(--border);cursor:pointer}
.mem-row:last-child{border-bottom:0}
.mem-row:hover .mem-title{color:var(--accent)}
.mem-row .mem-title{font-weight:550;font-size:13px}
.mem-row .mem-meta{font-size:11px;color:var(--muted);margin-top:2px}
.mem-row .mem-preview{font-size:12px;color:var(--muted);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
input,select{background:var(--panel2);border:1px solid var(--border);color:var(--fg);border-radius:8px;padding:8px 11px;font-size:12.5px;outline:none}
input:focus,select:focus{border-color:var(--accent)}
input{flex:1;min-width:200px}
.btn{background:var(--panel2);border:1px solid var(--border);color:var(--fg);border-radius:8px;padding:7px 12px;cursor:pointer;font-size:12px}
.btn:hover{border-color:var(--accent)}
.btn.primary{background:rgba(110,168,254,.15);border-color:rgba(110,168,254,.5);color:var(--accent)}
.btn.ok{color:var(--green)} .btn.bad{color:var(--red)}
.badge{display:inline-flex;align-items:center;font-size:10.5px;line-height:17px;padding:0 6px;border-radius:5px;background:var(--panel2);color:var(--muted);white-space:nowrap}
.badge.type{background:rgba(110,168,254,.12);color:var(--accent)}
.badge.green{background:rgba(63,185,80,.14);color:var(--green)}
.badge.amber{background:rgba(210,153,34,.14);color:var(--amber)}
.badge.red{background:rgba(248,81,73,.14);color:var(--red)}
.badge.purple{background:rgba(185,140,255,.14);color:var(--purple)}
.mem-card{display:flex;gap:10px;background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:11px 13px;margin-bottom:8px;cursor:pointer}
.mem-card:hover{border-color:var(--accent)}
.mem-card .bar-left{width:3px;border-radius:2px;background:var(--accent);flex:0 0 3px}
.mem-card .mc-main{flex:1;min-width:0}
.mem-card .mc-head{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.mem-card .mc-title{font-weight:600;font-size:13.5px}
.mem-card .mc-preview{font-size:12px;color:var(--muted);margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mem-card .mc-meta{font-size:11px;color:var(--muted);margin-top:5px;display:flex;gap:10px;flex-wrap:wrap}
.stars{color:var(--amber);font-size:11px;letter-spacing:1px}
.empty{color:var(--muted);text-align:center;padding:28px 10px;font-size:12.5px}
.drawer-backdrop{position:fixed;inset:0;background:rgba(4,6,10,.6);z-index:20}
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(620px,94vw);background:var(--panel);border-left:1px solid var(--border);z-index:21;display:flex;flex-direction:column;box-shadow:-20px 0 50px rgba(0,0,0,.45)}
.drawer-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;padding:14px 16px;border-bottom:1px solid var(--border)}
.drawer-body{padding:14px 16px;overflow:auto}
.hidden{display:none!important}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#1f2430;border:1px solid var(--border);color:var(--fg);padding:10px 16px;border-radius:10px;box-shadow:0 8px 30px rgba(0,0,0,.5);font-size:12.5px;z-index:60;max-width:80vw}
.kv{display:grid;grid-template-columns:110px 1fr;gap:4px 12px;font-size:12px;margin:10px 0}
.kv .k{color:var(--muted)} .kv .v{word-break:break-word}
.pre{background:var(--panel2);border:1px solid var(--border);border-radius:8px;padding:10px 12px;white-space:pre-wrap;word-break:break-word;font-size:12px;max-height:45vh;overflow:auto}
blockquote{border-left:3px solid var(--border);padding:6px 10px;margin:6px 0;color:var(--muted);background:var(--panel2);border-radius:0 6px 6px 0;font-size:12px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.chip{background:var(--panel2);border:1px solid var(--border);color:var(--muted);border-radius:20px;padding:4px 11px;font-size:11.5px;cursor:pointer}
.chip.active{color:var(--fg);border-color:var(--accent);background:rgba(110,168,254,.12)}
.compare{display:grid;grid-template-columns:1fr auto 1fr;gap:10px;margin:8px 0 10px}
@media(max-width:900px){.compare{grid-template-columns:1fr}.cmp-vs{display:none}}
.cmp-col{background:var(--panel2);border:1px solid var(--border);border-radius:8px;padding:10px 12px;min-width:0}
.cmp-col.new{border-color:rgba(110,168,254,.35)}
.cmp-col.old{border-color:rgba(210,153,34,.35)}
.cmp-label{font-size:11px;color:var(--muted);margin-bottom:4px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.cmp-title{font-weight:600;font-size:12.5px;margin-bottom:4px}
.cmp-content{font-size:12px;white-space:pre-wrap;max-height:150px;overflow:auto;color:var(--fg)}
.cmp-meta{font-size:11px;color:var(--muted);margin-top:6px}
.cmp-vs{align-self:center;color:var(--muted);font-size:11px}
.decide{margin-top:8px;border-top:1px solid var(--border);padding-top:8px;display:flex;flex-direction:column;gap:6px}
.decide-title{font-size:12px;font-weight:600}
.decide-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.decide-hint{font-size:11.5px;color:var(--muted);flex:1;min-width:220px}
.cand-card{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:12px 14px;margin-bottom:10px}
.cand-top{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:6px}
.cand-title{font-weight:600}
.cand-content{font-size:12.5px;color:var(--fg);margin-bottom:8px;white-space:pre-wrap}
.cand-actions{display:flex;gap:8px;margin-top:8px}
.eval-panel{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:14px 16px;margin-bottom:12px}
.eval-panel h3{font-size:13px;margin-bottom:8px}
.metric-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:6px 14px;font-size:12px}
.metric-grid .m{display:flex;justify-content:space-between;gap:8px;border-bottom:1px solid var(--border);padding:4px 0}
.metric-grid .m span:first-child{color:var(--muted)}
.bytype{margin-top:8px;font-size:11.5px}
.bytype .row{display:flex;align-items:center;gap:8px;margin:3px 0}
.bytype .name{width:150px;color:var(--muted)}
.bytype .track{flex:1;height:6px;border-radius:3px;background:var(--panel2);overflow:hidden}
.bytype .fill{height:100%;background:var(--accent);border-radius:3px}
.bytype .val{width:70px;text-align:right;color:var(--muted)}
mark{background:rgba(210,153,34,.35);color:var(--fg);border-radius:2px;padding:0 1px}
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="brand"><div class="logo">S</div><div><div class="name">Sisyphus</div><div class="tag">记忆系统控制台</div></div></div>
    <button class="nav-item active" data-page="overview"><span class="ico">◈</span>概览</button>
    <button class="nav-item" data-page="memories"><span class="ico">▤</span>记忆</button>
    <button class="nav-item" data-page="graph"><span class="ico">◎</span>关系图谱</button>
    <button class="nav-item" data-page="candidates"><span class="ico">◍</span>候选审核<span class="nav-badge hidden" id="cand-badge"></span></button>
    <button class="nav-item" data-page="archive"><span class="ico">◫</span>会话归档</button>
    <button class="nav-item" data-page="evals"><span class="ico">◔</span>评测</button>
    <div class="side-foot">本地 127.0.0.1 · 只读浏览<br>数据来自 ~/.omo 与 evals/</div>
  </aside>
  <div class="main">
    <header class="topbar">
      <div><h1 id="page-title">概览</h1><p id="page-sub">记忆系统整体状态与最近活动</p></div>
      <button class="btn" id="refresh">刷新</button>
    </header>
    <main class="content" id="content"><div class="empty">加载中…</div></main>
  </div>
</div>
<div class="drawer-backdrop hidden" id="drawer-backdrop"></div>
<aside class="drawer hidden" id="drawer">
  <div class="drawer-head"><div><div style="font-weight:650;font-size:14px" id="drawer-title"></div><div class="muted" style="font-size:11px;margin-top:2px" id="drawer-sub"></div></div><button class="btn" id="drawer-close">关闭</button></div>
  <div class="drawer-body" id="drawer-body"></div>
</aside>
<div id="toast" class="toast hidden"></div>
<script>
const $ = (s, el) => (el || document).querySelector(s);
const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const TYPES = {
  lesson: ["教训", "#d29922"], decision: ["决策", "#3fb950"], pattern: ["模式", "#58a6ff"],
  project_context: ["项目", "#79c0ff"], user_preference: ["偏好", "#d2a8ff"], note: ["笔记", "#8b949e"],
  idea: ["想法", "#ffa657"], conversation: ["对话", "#a371f7"], reflection: ["反思", "#f85149"],
  compressed: ["压缩", "#7d8590"], fix: ["修复", "#f778ba"]
};
const STATUS_LABELS = {all: "全部", pending: "待审核", conflict: "冲突", promoted: "已写入", merged: "已合并", rejected: "已拒绝"};
const REASON_LABELS = {
  "quote-not-in-turn": "引文未逐字命中原文",
  "progress-report": "进度/计划类内容",
  "transient-state": "包含易变状态",
  "uncertain": "含不确定措辞",
  "question": "标题是疑问句",
  "quote-too-short": "引文过短",
  "empty": "标题或内容为空",
  "title-too-long": "标题过长"
};
function reasonLabel(reason) {
  if (!reason) return "";
  if (reason.startsWith("overlaps:")) return "与现有记忆 " + reason.slice(9) + " 高度重叠";
  if (reason.startsWith("supersedes:")) return "已替换旧记忆 " + reason.slice(11);
  if (reason.startsWith("already-exists:")) return "已存在相同记忆 " + reason.slice(15);
  return reason.split(",").map(r => REASON_LABELS[r] || r).join("、");
}
const EVAL_LABELS = {
  "baseline-results.json": "私有检索集 (30)",
  "public_results_locomo_1986.json": "LoCoMo 检索 (1986)",
  "public_results_longmemeval_s_500.json": "LongMemEval S 检索 (500)",
  "e2e_lme_s_60.json": "端到端 · head · deepseek (60)",
  "e2e_lme_s_60_nomem.json": "端到端 · 无记忆基线",
  "e2e_lme_s_fact60_head_nv.json": "端到端 · head · NVIDIA (60)",
  "e2e_lme_s_fact60_passage_nv.json": "端到端 · passage 单窗口 (60)",
  "e2e_lme_s_fact60_passage_mw_nv.json": "端到端 · passage 多窗口 (60)",
  "e2e_lme_s_fact60_adaptive_v1prompt.json": "端到端 · 自适应上下文 (60)",
  "e2e_lme_s_abs30_adaptive_v1prompt.json": "弃答 30/30 · 自适应上下文",
  "e2e_lme_s_abs30_nv.json": "弃答 30/30 · passage",
  "e2e_lme_s_abs30.json": "弃答 部分 (15/30)"
};
const EVAL_ORDER = ["baseline-results.json", "public_results_locomo_1986.json", "public_results_longmemeval_s_500.json",
  "e2e_lme_s_fact60_adaptive_v1prompt.json", "e2e_lme_s_fact60_passage_mw_nv.json", "e2e_lme_s_fact60_passage_nv.json", "e2e_lme_s_fact60_head_nv.json",
  "e2e_lme_s_60_nomem.json", "e2e_lme_s_abs30_nv.json"];

let current = "overview";
let overviewData = null;
let candFilter = "all";
let memQuery = "";
let memType = "";

async function api(path, opts) {
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}
function typeBadge(t) { const x = TYPES[t] || [t, "#8b949e"]; return '<span class="badge type" style="color:' + x[1] + ';background:' + x[1] + '22">' + esc(x[0]) + ' · ' + esc(t) + '</span>'; }
function stars(n) { n = Number(n || 0); return '<span class="stars">' + "★".repeat(Math.max(0, Math.min(10, n))) + "</span>"; }
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }

function setPage(page) {
  current = page;
  $$(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.page === page));
  const meta = {
    overview: ["概览", "记忆系统整体状态与最近活动"],
    memories: ["记忆", "搜索、筛选、查看完整内容与证据"],
    graph: ["关系图谱", "记忆之间的证据 / 标签 / 取代关系（点击节点查看详情）"],
    candidates: ["候选审核", "自动抽取的候选记忆，人工确认后才写入精选库"],
    archive: ["会话归档", "原始对话轮次全文搜索"],
    evals: ["评测", "各项基准与端到端评测结果"]
  }[page];
  $("#page-title").textContent = meta[0];
  $("#page-sub").textContent = meta[1];
  $("#content").innerHTML = '<div class="empty">加载中…</div>';
  if (page === "overview") loadOverview();
  else if (page === "memories") loadMemoriesPage();
  else if (page === "graph") loadGraphPage();
  else if (page === "candidates") loadCandidatesPage();
  else if (page === "archive") loadArchivePage();
  else if (page === "evals") loadEvalsPage();
}
$$(".nav-item").forEach(b => b.addEventListener("click", () => setPage(b.dataset.page)));
$("#refresh").addEventListener("click", () => setPage(current));

async function ensureOverview() {
  if (!overviewData) overviewData = await api("/api/overview");
  return overviewData;
}

function kpi(label, value, hint, cls) {
  return '<div class="kpi"><div class="kpi-label">' + esc(label) + '</div><div class="kpi-value ' + (cls || "") + '">' + esc(value) +
    '</div><div class="kpi-hint">' + esc(hint || "") + '</div></div>';
}

function typeDonut(byType) {
  const entries = Object.entries(byType || {}).sort((a, b) => b[1] - a[1]);
  const total = entries.reduce((s, x) => s + x[1], 0) || 1;
  let acc = 0;
  const parts = entries.map(([t, n]) => {
    const color = (TYPES[t] || [])[1] || "#8b949e";
    const from = acc / total * 100, to = (acc + n) / total * 100;
    acc += n;
    return color + " " + from + "% " + to + "%";
  });
  const bg = entries.length ? "conic-gradient(" + parts.join(",") + ")" : "#222a38";
  const legend = entries.map(([t, n]) =>
    '<div class="legend-row"><span class="dot" style="background:' + ((TYPES[t] || [])[1] || "#8b949e") + '"></span>' +
    '<span class="legend-name">' + esc((TYPES[t] || [t])[0]) + ' <span style="color:var(--muted)">' + esc(t) + '</span></span>' +
    '<span class="legend-val">' + n + '</span></div>').join("");
  return '<div class="panel"><div class="panel-head"><h3>记忆类型分布</h3></div>' +
    '<div class="donut-wrap"><div class="donut" style="background:' + bg + '"><div class="donut-hole"><b>' + total + '</b><span>条记忆</span></div></div>' +
    '<div class="legend">' + legend + '</div></div></div>';
}

function dailyBars(arch, mems) {
  const max = Math.max(1, ...arch.map(x => x.count), ...mems.map(x => x.count));
  const cols = arch.map((x, i) => {
    const m = mems[i] ? mems[i].count : 0;
    const h1 = Math.round(x.count / max * 80), h2 = Math.round(m / max * 80);
    return '<div class="bar-day" title="' + esc(x.date) + '：归档 ' + x.count + ' 轮 / 新增 ' + m + ' 条">' +
      '<div class="bar-track"><div class="bar" style="height:' + h1 + 'px"></div><div class="bar mem" style="height:' + h2 + 'px"></div></div>' +
      '<div class="bar-label">' + esc(x.date) + '</div></div>';
  }).join("");
  return '<div class="panel"><div class="panel-head"><h3>近 14 天：归档轮次 / 新增记忆</h3></div><div class="bars">' + cols + '</div>' +
    '<div class="bar-legend"><span><span class="dot" style="background:var(--accent)"></span> 归档轮次</span>' +
    '<span><span class="dot" style="background:var(--purple)"></span> 新增记忆</span></div></div>';
}

function fmtMetric(key, value) {
  if (value == null) return "—";
  if (typeof value === "number") {
    if (/(accuracy|hit|rate)/i.test(key)) return (value * 100).toFixed(1) + "%";
    if (/latency/i.test(key)) return Math.round(value * 10) / 10 + " ms";
    return String(Math.round(value * 10000) / 10000);
  }
  return JSON.stringify(value);
}
function metricMain(summary) {
  if (typeof summary.fact_accuracy === "number") {
    return [fmtMetric("fact_accuracy", summary.fact_accuracy), "事实题准确率", "hit@5 " + fmtMetric("fact_retrieval_hit_at_k", summary.fact_retrieval_hit_at_k)];
  }
  if (typeof summary.hit_at_k === "number") {
    return [fmtMetric("hit_at_k", summary.hit_at_k), "Hit@" + (summary.top_k || 5), "MRR " + fmtMetric("mrr", summary.mrr)];
  }
  if (typeof summary.abstention_accuracy === "number") {
    return [fmtMetric("abstention_accuracy", summary.abstention_accuracy), "弃答准确率", "共 " + (summary.abstention_cases || summary.cases || 0) + " 题"];
  }
  return ["—", "", ""];
}
function evalHighlights(evals) {
  const byName = {};
  evals.forEach(e => byName[e.file] = e);
  const ordered = EVAL_ORDER.filter(n => byName[n]).map(n => byName[n]).concat(evals.filter(e => !EVAL_ORDER.includes(e.file)));
  return ordered.slice(0, 6).map(e => {
    const [main, mainLabel, sub] = metricMain(e.summary || {});
    return '<div class="eval-card"><div class="eval-name">' + esc(EVAL_LABELS[e.file] || e.file) + '</div>' +
      '<div class="eval-main">' + esc(main) + ' <span>' + esc(mainLabel) + '</span></div>' +
      '<div class="eval-sub">' + esc(sub) + '</div></div>';
  }).join("");
}

function memRow(m) {
  return '<div class="mem-row" data-id="' + esc(m.id) + '"><div style="flex:1;min-width:0">' +
    '<div style="display:flex;gap:6px;align-items:center">' + (m.types || []).map(typeBadge).join("") +
    '<span class="mem-title">' + esc(m.title) + '</span></div>' +
    '<div class="mem-preview">' + esc(m.preview || "") + '</div>' +
    '<div class="mem-meta">' + esc(m.id) + ' · 更新 ' + esc(m.updated_at || "") + '</div></div></div>';
}
function bindMemRows(scope) {
  $$(".mem-row", scope || document).forEach(r => r.addEventListener("click", () => openMemory(r.dataset.id)));
  $$(".mem-card", scope || document).forEach(r => r.addEventListener("click", () => openMemory(r.dataset.id)));
}

async function loadOverview() {
  let o;
  try { o = await api("/api/overview"); overviewData = o; }
  catch (e) { $("#content").innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>'; return; }
  const c = o.memories, a = o.archive, cd = o.candidates;
  const bs = cd.by_status || {};
  const pending = bs.pending || 0, conflict = bs.conflict || 0;
  const badge = $("#cand-badge");
  if (pending + conflict > 0) { badge.textContent = pending + conflict; badge.classList.remove("hidden"); } else { badge.classList.add("hidden"); }
  let html = renderEffect(o.effect) + '<div class="kpi-row">' +
    kpi("总记忆", c.total, c.raw + " raw · " + c.refined + " refined") +
    kpi("活跃记忆", c.active, "status = active", "ok") +
    kpi("会话归档", a.turns, a.days + " 个日期文件") +
    kpi("候选记忆", cd.total, pending + " 待审核 · " + conflict + " 冲突", (pending + conflict) ? "warn" : "") +
    kpi("快照", o.snapshots, "~/.omo/snapshots") +
    kpi("评测", (o.evals || []).length, "evals/*.json") + '</div>';
  html += '<div class="charts">' + typeDonut(o.by_type) + dailyBars(o.daily_archive || [], o.daily_memories || []) + '</div>';
  html += '<div class="panel"><div class="panel-head"><h3>最新评测</h3><button class="link" id="to-evals">全部 →</button></div><div class="eval-cards">' + evalHighlights(o.evals || []) + '</div></div>';
  html += trendChart(o.evals || []);
  html += '<div class="panel"><div class="panel-head"><h3>最近更新</h3><button class="link" id="to-memories">全部 →</button></div>' +
    ((o.recent_memories || []).map(memRow).join("") || '<div class="empty">暂无记忆</div>') + '</div>';
  $("#content").innerHTML = html;
  bindMemRows();
  $("#to-evals").addEventListener("click", () => setPage("evals"));
  $("#to-memories").addEventListener("click", () => setPage("memories"));
}

async function loadMemoriesPage() {
  let o;
  try { o = await ensureOverview(); } catch (e) { $("#content").innerHTML = '<div class="empty">' + esc(e.message) + '</div>'; return; }
  const types = Object.keys(o.by_type || {}).sort();
  $("#content").innerHTML =
    '<div class="toolbar"><input id="mem-q" placeholder="搜索标题 / 内容 / 标签…">' +
    '<select id="mem-type"><option value="">全部类型</option>' +
    types.map(t => '<option value="' + esc(t) + '">' + esc((TYPES[t] || [t])[0]) + ' · ' + esc(t) + '</option>').join("") +
    '</select><span class="muted" id="mem-count" style="font-size:12px"></span></div><div id="mem-list"></div>';
  $("#mem-q").addEventListener("input", debounce(() => { memQuery = $("#mem-q").value; loadMemoryRows(); }, 200));
  $("#mem-type").addEventListener("change", () => { memType = $("#mem-type").value; loadMemoryRows(); });
  loadMemoryRows();
}
async function loadMemoryRows() {
  let data;
  try { data = await api("/api/memories?q=" + encodeURIComponent(memQuery) + "&type=" + encodeURIComponent(memType)); }
  catch (e) { return; }
  const list = data.memories || [];
  $("#mem-count").textContent = list.length + " 条";
  $("#mem-list").innerHTML = list.length ? list.map(m => {
    const t = (m.types || [])[0] || "note";
    const color = (TYPES[t] || [])[1] || "#8b949e";
    return '<div class="mem-card" data-id="' + esc(m.id) + '"><div class="bar-left" style="background:' + color + '"></div><div class="mc-main">' +
      '<div class="mc-head">' + (m.types || []).map(typeBadge).join("") + '<span class="mc-title">' + esc(m.title) + '</span>' + stars(m.importance) +
      (m.status && m.status !== "active" ? ' <span class="badge amber">' + esc(m.status) + '</span>' : "") + '</div>' +
      '<div class="mc-preview">' + esc(m.preview || "") + '</div>' +
      '<div class="mc-meta"><span>' + esc(m.id) + '</span>' + (m.tags || []).map(t => '<span>#' + esc(t) + '</span>').join("") +
      '<span>更新 ' + esc(m.updated_at || "") + '</span>' + (m.source ? '<span>来源 ' + esc(m.source) + '</span>' : "") + '</div>' +
      '</div></div>';
  }).join("") : '<div class="empty">没有匹配的记忆</div>';
  bindMemRows($("#mem-list"));
}

async function openMemory(id) {
  let m;
  try { m = await api("/api/memory/" + encodeURIComponent(id)); } catch (e) { return; }
  $("#drawer-title").textContent = m.title || m.id;
  $("#drawer-sub").textContent = m.id;
  const kv = [["类型", (m.types || []).map(typeBadge).join(" ") || "—"], ["状态", esc(m.status)],
    ["重要性", stars(m.importance)], ["来源", esc(m.source || "—")], ["会话", esc(m.session_id || "—")],
    ["创建", esc(m.created_at || "—")], ["更新", esc(m.updated_at || "—")]];
  if (m.valid_from || m.valid_to) kv.push(["有效期", esc(m.valid_from || "…") + " → " + esc(m.valid_to || "…")]);
  if (m.supersedes) kv.push(["取代", esc(m.supersedes)]);
  if (m.superseded_by) kv.push(["被取代", esc(m.superseded_by)]);
  if (m.ttl_days) kv.push(["TTL", esc(m.ttl_days) + " 天"]);
  if (m.tags && m.tags.length) kv.push(["标签", m.tags.map(t => '<span class="badge">#' + esc(t) + '</span>').join(" ")]);
  let body = '<div class="kv">' + kv.map(x => '<div class="k">' + x[0] + '</div><div class="v">' + x[1] + '</div>').join("") + '</div>';
  if (m.evidence && m.evidence.length) body += '<div style="font-size:12px;font-weight:600;margin:12px 0 6px">证据</div>' + m.evidence.map(e => /^mem_[a-f0-9]+$/.test(String(e)) ? '<button class="btn" style="margin:2px 4px 2px 0" data-mem="' + esc(e) + '">' + esc(e) + '</button>' : '<blockquote>' + esc(e) + '</blockquote>').join("");
  body += '<div style="font-size:12px;font-weight:600;margin:12px 0 6px">内容</div><div class="pre">' + esc(m.content || "") + '</div>';
  if (m.links && m.links.length) body += '<div style="font-size:12px;font-weight:600;margin:12px 0 6px">链接</div>' + m.links.map(l => '<span class="badge">' + esc(l) + '</span>').join(" ");
  const sid = m.session_id || (m.evidence || []).map(e => String(e).split("|")[0]).find(s => s && s.length > 8 && !s.startsWith("mem_"));
  if (sid) body += '<div style="margin-top:12px"><button class="btn primary" id="btn-session">查看来源会话 ' + esc(sid) + '</button></div><div id="session-view"></div>';
  else body += '<div style="margin-top:12px"><button class="btn" id="btn-arch-search">在归档中查找相关对话</button></div><div id="session-view"></div>';
  $("#drawer-body").innerHTML = body;
  $$("#drawer-body button[data-mem]").forEach(b => b.addEventListener("click", () => openMemory(b.dataset.mem)));
  if (sid) { const sb = $("#btn-session"); if (sb) sb.addEventListener("click", () => loadSessionInto(sid)); }
  else { const ab = $("#btn-arch-search"); if (ab) ab.addEventListener("click", () => loadArchiveInto(m.title || m.id)); }
  $("#drawer").classList.remove("hidden");
  $("#drawer-backdrop").classList.remove("hidden");
}
async function loadArchiveInto(q) {
  const el = $("#session-view");
  if (!el) return;
  el.innerHTML = '<div class="empty">搜索归档中…</div>';
  try {
    const data = await api("/api/archive?q=" + encodeURIComponent(q));
    const results = data.results || [];
    el.innerHTML = '<div style="font-size:12px;font-weight:600;margin:14px 0 6px">归档中的相关对话（' + results.length + '）</div>' +
      (results.length ? results.map(r => '<div class="panel" style="margin:8px 0;padding:10px 12px"><div class="muted" style="font-size:11px;margin-bottom:6px">' + esc(r.date + " " + (r.header || "")) + '</div><div class="pre" style="max-height:240px">' + esc(r.content || "") + '</div></div>').join("") : '<div class="empty">归档中没有找到相关对话</div>');
  } catch (e) { el.innerHTML = '<div class="empty">' + esc(e.message) + '</div>'; }
}
async function loadSessionInto(sid) {
  const el = $("#session-view");
  if (!el) return;
  el.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const data = await api("/api/session?id=" + encodeURIComponent(sid));
    const turns = data.turns || [];
    el.innerHTML = '<div style="font-size:12px;font-weight:600;margin:14px 0 6px">来源会话 ' + esc(sid) + '（' + turns.length + ' 轮）</div>' +
      (turns.length ? turns.map(t => '<div class="panel" style="margin:8px 0;padding:10px 12px"><div class="muted" style="font-size:11px;margin-bottom:6px">' + esc((t.date || "") + " " + (t.when || "")) + '</div>' +
        '<div style="font-size:12px;font-weight:600;margin-bottom:4px">User</div><div class="pre" style="max-height:none">' + esc(t.user) + '</div>' +
        '<div style="font-size:12px;font-weight:600;margin:8px 0 4px">Assistant</div><div class="pre" style="max-height:none">' + esc(t.assistant) + '</div></div>').join("")
        : '<div class="empty">没有找到该会话的归档</div>');
  } catch (e) { el.innerHTML = '<div class="empty">' + esc(e.message) + '</div>'; }
}
function closeDrawer() { $("#drawer").classList.add("hidden"); $("#drawer-backdrop").classList.add("hidden"); }
$("#drawer-close").addEventListener("click", closeDrawer);
$("#drawer-backdrop").addEventListener("click", closeDrawer);
document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });

async function loadCandidatesPage() {
  let data;
  try { data = await api("/api/candidates"); } catch (e) { return; }
  const cands = data.candidates || [];
  const statuses = ["all", "pending", "conflict", "promoted", "rejected", "merged"];
  const counts = {};
  cands.forEach(c => { const s = c.status || "pending"; counts[s] = (counts[s] || 0) + 1; });
  $("#content").innerHTML =
    '<div class="chips">' + statuses.map(s => '<span class="chip ' + (candFilter === s ? "active" : "") + '" data-status="' + s + '">' +
      (STATUS_LABELS[s] || s) + ' ' + (s === "all" ? cands.length : (counts[s] || 0)) + '</span>').join("") + '</div><div id="cand-list"></div>';
  $$(".chip", $("#content")).forEach(ch => ch.addEventListener("click", () => { candFilter = ch.dataset.status; loadCandidatesPage(); }));
  renderCandidateList(cands);
}
function statusBadge(s) {
  const cls = {promoted: "green", rejected: "red", conflict: "amber", pending: "purple", merged: "green"}[s] || "";
  return '<span class="badge ' + cls + '">' + esc(STATUS_LABELS[s] || s) + '</span>';
}
function toast(msg) {
  const t = $("#toast");
  if (!t) return;
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(window._toast);
  window._toast = setTimeout(() => t.classList.add("hidden"), 6000);
}
function renderCandidateCard(c) {
  const st = c.status || "pending";
  const evidence = (c.evidence || []).map(e => '<blockquote>' + esc(e.quote) + '<div style="font-size:10.5px;margin-top:2px">session ' + esc(e.session_id) + '</div></blockquote>').join("");
  const conflictId = (c.reason || "").startsWith("overlaps:") ? c.reason.slice(9) : "";
  const cm = c.conflict_memory;
  const head = '<div class="cand-top">' + statusBadge(st) + typeBadge(c.type || "note") +
    '<span class="cand-title">' + esc(c.title) + '</span><span class="badge">置信度 ' + esc(c.confidence) + '</span></div>';
  if (st === "conflict" && cm) {
    return '<div class="cand-card">' + head +
      '<div class="compare">' +
      '<div class="cmp-col new"><div class="cmp-label">🆕 新候选（来自会话证据）</div>' +
      '<div class="cmp-title">' + esc(c.title) + '</div><div class="cmp-content">' + esc(c.content) + '</div>' + evidence + '</div>' +
      '<div class="cmp-vs">对比</div>' +
      '<div class="cmp-col old"><div class="cmp-label">📌 现有记忆 <span class="badge">' + esc(cm.id) + '</span></div>' +
      '<div class="cmp-title">' + esc(cm.title) + '</div><div class="cmp-content">' + esc(cm.content) + '</div>' +
      '<div class="cmp-meta">类型 ' + esc((cm.types || []).join(", ")) + ' · 重要性 ' + esc(cm.importance) + ' · 更新 ' + esc(cm.updated_at || "") + '</div>' +
      '<div style="margin-top:6px"><button class="btn" data-view="' + esc(cm.id) + '">查看完整记忆</button></div></div>' +
      '</div>' +
      '<div class="decide"><div class="decide-title">怎么处理？</div>' +
      '<div class="decide-row"><button class="btn ok" data-act="supersede" data-id="' + esc(c.id) + '">用新候选替换旧记忆</button>' +
      '<span class="decide-hint">写入新记忆；旧记忆 <code>' + esc(cm.id) + '</code> 标为 superseded，保留历史但不再参与检索。</span></div>' +
      '<div class="decide-row"><button class="btn" data-act="promote" data-id="' + esc(c.id) + '">两个都保留（仍要新增）</button>' +
      '<span class="decide-hint">新增一条 active 记忆，旧记忆保持 active；两条都会出现在检索里，可能重复。</span></div>' +
      '<div class="decide-row"><button class="btn bad" data-act="reject" data-id="' + esc(c.id) + '">拒绝新候选</button>' +
      '<span class="decide-hint">不写入任何记忆，旧记忆保持不变。</span></div></div></div>';
  }
  if (st === "pending") {
    return '<div class="cand-card">' + head + '<div class="cand-content">' + esc(c.content) + '</div>' + evidence +
      '<div class="decide"><div class="decide-row"><button class="btn ok" data-act="promote" data-id="' + esc(c.id) + '">通过并写入</button>' +
      '<span class="decide-hint">写入精选记忆库；之后会参与检索与自动注入。</span></div>' +
      '<div class="decide-row"><button class="btn bad" data-act="reject" data-id="' + esc(c.id) + '">拒绝</button>' +
      '<span class="decide-hint">不写入，只保留在候选记录里。</span></div></div></div>';
  }
  if (st === "promoted" || st === "merged") {
    const mid = c.memory_id || "";
    let extra = "";
    if (st === "merged") extra = "已合并到现有记忆" + (mid ? " " + mid : "") + "（未新增重复记忆）";
    else if (c.reason && c.reason.startsWith("supersedes:")) extra = "旧记忆 " + esc(c.reason.slice(11)) + " 已标 superseded（保留历史，不再参与检索）";
    else if (cm) extra = "旧记忆 " + esc(cm.id) + " 仍保持 active（两条并存）";
    else extra = "新记忆已写入精选库，可被检索";
    return '<div class="cand-card">' + head + '<div class="cand-content">' + esc(c.content) + '</div>' +
      (c.reason ? '<div class="muted" style="font-size:11px;margin-bottom:6px">记录：' + esc(reasonLabel(c.reason)) + '</div>' : "") +
      '<div class="decide"><div class="decide-row">' +
      (mid ? '<button class="btn" data-view="' + esc(mid) + '">查看记忆 ' + esc(mid) + '</button>' : "") +
      (st === "promoted" ? '<button class="btn bad" data-act="undo" data-id="' + esc(c.id) + '">撤销写入</button>' : "") +
      '<span class="decide-hint">' + extra + '</span></div></div></div>';
  }
  if (st === "rejected") {
    return '<div class="cand-card">' + head + '<div class="cand-content">' + esc(c.content) + '</div>' +
      (c.reason ? '<div class="muted" style="font-size:11px;margin-bottom:6px">拒绝原因：' + esc(reasonLabel(c.reason)) + '</div>' : "") + evidence +
      '<div class="decide"><div class="decide-row"><button class="btn ok" data-act="promote" data-id="' + esc(c.id) + '">重新通过并写入</button>' +
      '<span class="decide-hint">验证门拒绝过这条；仅当你人工确认内容属实且长期有效时使用。</span></div></div></div>';
  }
  const conflictLink = conflictId ? '<button class="btn" data-view="' + esc(conflictId) + '">查看冲突记忆</button>' : "";
  return '<div class="cand-card">' + head + '<div class="cand-content">' + esc(c.content) + '</div>' +
    (c.reason ? '<div class="muted" style="font-size:11px;margin-bottom:6px">原因：' + esc(reasonLabel(c.reason)) + '</div>' : "") + evidence +
    (conflictLink ? '<div style="margin-top:6px">' + conflictLink + '</div>' : '') + '</div>';
}
function renderCandidateList(cands) {
  const shown = cands.filter(c => candFilter === "all" || (c.status || "pending") === candFilter);
  $("#cand-list").innerHTML = shown.length ? shown.map(renderCandidateCard).join("") : '<div class="empty">当前没有候选记忆</div>';
  $$("#cand-list button[data-act]").forEach(b => b.addEventListener("click", async () => {
    const act = b.dataset.act;
    if (act === "undo" && !confirm("撤销这次写入？新记忆会被软删除，旧记忆状态会恢复。")) return;
    try {
      const res = await api("/api/candidates/" + encodeURIComponent(b.dataset.id) + "/" + act, {method: "POST"});
      if (act === "undo") toast("已撤销写入" + (res.removed_memory ? "（已删除 " + res.removed_memory + "）" : "") + (res.restored_old ? "，旧记忆 " + res.restored_old + " 已恢复 active" : ""));
      else if (act === "supersede") toast("已写入新记忆 " + res.memory_id + "，并替换旧记忆 " + res.superseded + "（旧记忆不再参与检索）");
      else if (act === "promote") toast(res.status === "merged" ? ("已合并到现有记忆 " + res.memory_id) : ("已写入新记忆 " + res.memory_id + "（旧记忆未被替换）"));
      else toast("已拒绝候选，未写入记忆");
      candFilter = "all"; overviewData = null; loadCandidatesPage();
    } catch (e) { alert(e.message); }
  }));
  $$("#cand-list button[data-view]").forEach(b => b.addEventListener("click", () => openMemory(b.dataset.view)));
}

function highlight(text, q) {
  let out = esc(text || "");
  const terms = (q || "").split(/\s+/).filter(t => t.length >= 2);
  terms.forEach(t => {
    const re = new RegExp(t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "ig");
    out = out.replace(re, m => "<mark>" + m + "</mark>");
  });
  return out;
}
async function loadArchivePage() {
  $("#content").innerHTML =
    '<div class="toolbar"><input id="sess-q" placeholder="搜索原始会话归档，例如：Electron 43 / 某个报错原文（留空看最近）">' +
    '<button class="btn primary" id="sess-run">搜索</button></div><div id="sess-list"></div>';
  $("#sess-run").addEventListener("click", runArchiveSearch);
  $("#sess-q").addEventListener("keydown", e => { if (e.key === "Enter") runArchiveSearch(); });
  runArchiveSearch();
}
async function runArchiveSearch() {
  const q = $("#sess-q") ? $("#sess-q").value.trim() : "";
  let data;
  try { data = await api("/api/archive?q=" + encodeURIComponent(q)); } catch (e) { return; }
  const results = data.results || [];
  $("#sess-list").innerHTML = results.length ? results.map(r =>
    '<div class="panel" style="margin-bottom:10px"><div class="panel-head"><h3 style="font-weight:550">' +
    '<span class="badge">' + esc(r.date) + '</span> ' + esc(r.header || "") + '</h3></div>' +
    '<div class="pre" style="max-height:none">' + highlight(r.content || r.snippet || "", q) + '</div></div>').join("")
    : '<div class="empty">没有找到归档</div>';
}

async function loadEvalsPage() {
  const o = await ensureOverview();
  $("#content").innerHTML = renderEffect(o.effect) + trendChart(o.evals || []) + renderEvalPanels(o.evals || []);
}
function renderEvalPanels(evals) {
  if (!evals.length) return '<div class="empty">还没有评测结果文件（evals/*.json）</div>';
  const byName = {};
  evals.forEach(e => byName[e.file] = e);
  const ordered = EVAL_ORDER.filter(n => byName[n]).map(n => byName[n]).concat(evals.filter(e => !EVAL_ORDER.includes(e.file)));
  return ordered.map(e => {
    const s = e.summary || {};
    const metrics = Object.keys(s).filter(k => k !== "by_type" && k !== "by_status").map(k =>
      '<div class="m"><span>' + esc(k) + '</span><span>' + esc(fmtMetric(k, s[k])) + '</span></div>').join("");
    let byType = "";
    if (s.by_type && typeof s.by_type === "object") {
      const entries = Object.entries(s.by_type).map(([k, v]) => [k, typeof v === "object" ? (v.acc != null ? v.acc : 0) : v,
        typeof v === "object" ? (v.n || 0) : 0]);
      byType = '<div class="bytype"><div class="muted" style="margin-bottom:4px">按题型</div>' + entries.map(([k, acc, n]) =>
        '<div class="row"><span class="name">' + esc(k) + '</span><span class="track"><span class="fill" style="width:' + Math.round(acc * 100) + '%"></span></span>' +
        '<span class="val">' + (acc * 100).toFixed(1) + '%' + (n ? " (" + n + ")" : "") + '</span></div>').join("") + '</div>';
    }
    return '<div class="eval-panel"><h3>' + esc(EVAL_LABELS[e.file] || e.file) + '</h3><div class="metric-grid">' + metrics + '</div>' + byType + '</div>';
  }).join("");
}



function radarChart(radar) {
  if (!radar || !radar.axes || !radar.axes.length) return "";
  const axes = radar.axes, N = axes.length, W = 320, H = 280, cx = W / 2, cy = H / 2 + 6, R = 92;
  const pt = (i, v) => {
    const a = -Math.PI / 2 + i * 2 * Math.PI / N;
    const r = R * Math.max(0, Math.min(100, Number(v) || 0)) / 100;
    return [cx + Math.cos(a) * r, cy + Math.sin(a) * r];
  };
  let svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" height="' + H + '">';
  [25, 50, 75, 100].forEach(g => {
    const pts = axes.map((_, i) => pt(i, g).map(x => x.toFixed(1)).join(",")).join(" ");
    svg += '<polygon points="' + pts + '" fill="none" stroke="#222a38" stroke-width="1"></polygon>';
  });
  axes.forEach((a, i) => {
    const p = pt(i, 100);
    svg += '<line x1="' + cx + '" y1="' + cy + '" x2="' + p[0].toFixed(1) + '" y2="' + p[1].toFixed(1) + '" stroke="#222a38"></line>';
    const lx = cx + (p[0] - cx) * 1.15, ly = cy + (p[1] - cy) * 1.15;
    svg += '<text x="' + lx.toFixed(1) + '" y="' + (ly + 3).toFixed(1) + '" font-size="9.5" fill="#8b93a5" text-anchor="middle">' + esc(a.label) + '</text>';
  });
  const poly = (vals, color) => vals ? '<polygon points="' + axes.map((_, i) => pt(i, vals[i] || 0).map(x => x.toFixed(1)).join(",")).join(" ") + '" fill="' + color + '22" stroke="' + color + '" stroke-width="1.6"></polygon>' : "";
  svg += poly(radar.retrieval, "#6ea8fe") + poly(radar.e2e, "#d29922") + "</svg>";
  return '<div class="panel" style="margin-bottom:0"><div class="panel-head"><h3>按题型对比</h3><span class="muted" style="font-size:11px">蓝=检索命中 · 橙=端到端答对</span></div>' + svg + '</div>';
}
function scoreHistoryChart(history) {
  if (!history || !history.length) return "";
  const W = 720, H = 150, PADX = 36, PADY = 20;
  const xAt = i => PADX + (history.length === 1 ? (W - 2 * PADX) / 2 : i * (W - 2 * PADX) / (history.length - 1));
  const yAt = v => H - PADY - (H - 2 * PADY) * Math.max(0, Math.min(100, Number(v) || 0)) / 100;
  let svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" height="' + H + '" style="background:var(--panel2);border:1px solid var(--border);border-radius:8px">';
  [0, 25, 50, 75, 100].forEach(v => {
    const y = yAt(v);
    svg += '<line x1="' + PADX + '" y1="' + y + '" x2="' + (W - PADX) + '" y2="' + y + '" stroke="#222a38"></line><text x="6" y="' + (y + 3) + '" font-size="9" fill="#8b93a5">' + v + '</text>';
  });
  svg += '<polyline fill="none" stroke="#3fb950" stroke-width="2" points="' + history.map((h, i) => xAt(i) + "," + yAt(h.score)).join(" ") + '"></polyline>';
  history.forEach((h, i) => {
    const x = xAt(i), y = yAt(h.score);
    svg += '<circle cx="' + x + '" cy="' + y + '" r="3.5" fill="#3fb950"><title>' + esc(trendLabel(h.file)) + '：' + h.score + '</title></circle>';
    svg += '<text x="' + x + '" y="' + (y - 8) + '" font-size="9" fill="#e6e9ef" text-anchor="middle">' + h.score + '</text>';
    svg += '<text x="' + x + '" y="' + (H - 6) + '" font-size="9" fill="#8b93a5" text-anchor="middle">' + esc(trendLabel(h.file)) + '</text>';
  });
  svg += "</svg>";
  return '<div class="panel" style="margin-bottom:0"><div class="panel-head"><h3>综合分随版本变化</h3><span class="muted" style="font-size:11px">只替换端到端项，其他三项保持不变</span></div>' + svg + '</div>';
}

function renderEffect(effect) {
  if (!effect) return "";
  const dims = effect.dimensions || [];
  const colors = {good: "var(--green)", ok: "var(--amber)", bad: "var(--red)"};
  const dimHtml = dims.map(d =>
    '<div class="dim"><div class="dim-head"><span class="dim-label">' + esc(d.label) +
    ' <span class="badge" style="margin-left:4px">权重 ' + Math.round((d.weight || 0) * 100) + '%</span></span>' +
    '<span class="dim-val" style="color:' + (colors[d.status] || "var(--fg)") + '">' + esc(d.value) + '% / 目标 ' + esc(d.target) + '%</span></div>' +
    '<div class="dim-track"><div class="dim-fill" style="width:' + Math.max(0, Math.min(100, d.value)) + '%;background:' + (colors[d.status] || "var(--accent)") + '"></div>' +
    '<div class="dim-target" style="left:' + Math.min(100, d.target) + '%" title="目标 ' + esc(d.target) + '%"></div></div>' +
    '<div class="dim-hint">' + esc(d.hint) + '</div></div>').join("");
  const score = effect.score == null ? "—" : effect.score;
  const pct = effect.score == null ? 0 : effect.score;
  const ring = "conic-gradient(var(--accent) 0% " + pct + "%, #222a38 " + pct + "% 100%)";
  const untested = (effect.untested || []).map(u => '<span class="badge amber" title="' + esc(u.hint) + '">' + esc(u.label) + '：未验证</span>').join(" ");
  const gap = effect.gap_to_80;
  let gapHtml = "";
  if (gap && gap.missing) {
    gapHtml = '<div class="effect-note">距离 ' + gap.target + ' 分还差 <b style="color:var(--fg)">' + gap.missing + '</b> 分，单靠一项补足：' +
      (gap.options || []).map(o => '<span class="badge amber" style="margin-left:4px">把「' + esc(o.label) + '」提到 ' + o.needed + '%</span>').join(" ") + '</div>';
  } else if (effect.score != null && effect.score >= 80) {
    gapHtml = '<div class="effect-note" style="color:var(--green)">已达到 80 分目标线</div>';
  }
  const gate = effect.gate || {};
  let gateHtml = "";
  if (gate.error) {
    gateHtml = '<div class="effect-note"><span class="badge amber">回归门禁：未配置</span></div>';
  } else {
    const failed = (gate.checks || []).filter(c => !c.ok);
    gateHtml = '<div class="effect-note"><span class="badge ' + (gate.ok ? "green" : "red") + '">回归门禁：' + (gate.ok ? "PASS" : "FAIL") + ' · ' + (gate.checks || []).length + ' 项</span>' +
      failed.map(c => ' <span class="badge red">' + esc(c.name + " " + c.metric + " " + (c.value == null ? "missing" : c.value) + " < " + c.min) + '</span>').join("") + '</div>';
  }
  return '<div class="panel"><div class="panel-head"><h3>系统效果（当前）</h3><span class="muted" style="font-size:11px">已测 4 项加权；目标为建议门槛</span></div>' +
    '<div class="effect-top"><div class="effect-ring" style="background:' + ring + '"><div class="effect-inner"><span class="num">' + esc(score) + '</span><span class="lbl">/100 · ' + esc(effect.grade) + '</span></div></div>' +
    '<div class="effect-dims">' + (dimHtml || '<div class="empty">还没有可用的评测结果</div>') + '</div></div>' +
    '<div class="charts" style="margin-top:12px">' + radarChart(effect.radar) + scoreHistoryChart(effect.score_history) + '</div>' +
    gapHtml + gateHtml +
    '<div class="effect-note">找得到 25% · 答得对 35% · 不乱说 20% · 换个说法 20%；自动学习 / 纠错未计入（还没有真实数据验证）</div>' +
    '<div class="effect-untested">' + untested + '</div></div>';
}

function trendLabel(file) {
  if (file.includes("nomem")) return "无记忆";
  if (file.includes("mw_nv")) return "多窗口";
  if (file.includes("passage_nv")) return "单窗口";
  if (file.includes("head_nv")) return "整段截断";
  if (file === "e2e_lme_s_60.json") return "旧 head";
  return file.replace(".json", "").slice(-12);
}
function trendChart(evals) {
  const files = (evals || []).filter(e => e.summary && typeof e.summary.fact_accuracy === "number")
    .sort((a, b) => String(a.mtime || "").localeCompare(String(b.mtime || "")));
  if (!files.length) return "";
  const points = files.map(e => ({label: trendLabel(e.file), value: e.summary.fact_accuracy, mtime: e.mtime}));
  const W = 720, H = 170, PADX = 38, PADY = 26;
  const xAt = i => PADX + (points.length === 1 ? (W - 2 * PADX) / 2 : i * (W - 2 * PADX) / (points.length - 1));
  const yAt = v => H - PADY - (H - 2 * PADY) * Math.max(0, Math.min(1, v));
  let svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" height="' + H + '" style="background:var(--panel2);border:1px solid var(--border);border-radius:8px">';
  [0, .25, .5, .75, 1].forEach(v => {
    const y = yAt(v);
    svg += '<line x1="' + PADX + '" y1="' + y + '" x2="' + (W - PADX) + '" y2="' + y + '" stroke="#222a38" stroke-width="1"></line>';
    svg += '<text x="6" y="' + (y + 3) + '" font-size="9" fill="#8b93a5">' + Math.round(v * 100) + '%</text>';
  });
  svg += '<polyline fill="none" stroke="#6ea8fe" stroke-width="2" points="' + points.map((p, i) => xAt(i) + "," + yAt(p.value)).join(" ") + '"></polyline>';
  points.forEach((p, i) => {
    const x = xAt(i), y = yAt(p.value);
    svg += '<circle cx="' + x + '" cy="' + y + '" r="4" fill="#6ea8fe"><title>' + esc(p.label) + "：" + (p.value * 100).toFixed(1) + '%</title></circle>';
    svg += '<text x="' + x + '" y="' + (y - 9) + '" font-size="9" fill="#e6e9ef" text-anchor="middle">' + (p.value * 100).toFixed(1) + '%</text>';
    svg += '<text x="' + x + '" y="' + (H - 7) + '" font-size="9" fill="#8b93a5" text-anchor="middle">' + esc(p.label) + '</text>';
  });
  svg += "</svg>";
  return '<div class="panel"><div class="panel-head"><h3>端到端 fact 准确率趋势</h3><span class="muted" style="font-size:11px">按评测文件生成时间排序</span></div>' + svg + '</div>';
}

async function loadGraphPage() {
  let data;
  try { data = await api("/api/graph"); } catch (e) { $("#content").innerHTML = '<div class="empty">' + esc(e.message) + '</div>'; return; }
  const legend = Object.entries(TYPES).filter(([t]) => (data.nodes || []).some(n => n.type === t))
    .map(([t, x]) => '<span style="display:inline-flex;align-items:center;gap:4px;margin-right:10px"><span class="dot" style="background:' + x[1] + '"></span>' + esc(x[0]) + ' · ' + esc(t) + '</span>').join("");
  $("#content").innerHTML = '<div class="panel"><div class="panel-head"><h3>记忆关系图谱</h3><span class="muted" style="font-size:11px">' +
    (data.nodes || []).length + ' 节点 · ' + (data.edges || []).length + ' 边 · 点击节点查看记忆</span></div>' +
    '<div style="font-size:11px;color:var(--muted);margin-bottom:8px">' + legend + '</div>' +
    '<div id="graph-wrap" style="height:560px;overflow:hidden;border:1px solid var(--border);border-radius:8px;background:#0d1118;position:relative"><svg id="graph-svg" width="100%" height="560"></svg></div>' +
    '<div class="bar-legend" style="margin-top:8px"><span><span class="dot" style="background:var(--purple)"></span> 证据</span><span><span class="dot" style="background:#4b5a78"></span> 同标签</span><span><span class="dot" style="background:var(--green)"></span> 链接</span><span><span class="dot" style="background:var(--red)"></span> 取代</span></div></div>';
  drawGraph(data);
}

function drawGraph(data) {
  const wrap = $("#graph-wrap"); const svgEl = $("#graph-svg");
  if (!svgEl || !wrap) return;
  const W = wrap.clientWidth || 900, H = 560;
  const nodes = (data.nodes || []).map((n, i) => {
    const a = (i / Math.max(1, (data.nodes || []).length)) * Math.PI * 2;
    return Object.assign({}, n, {x: W / 2 + Math.cos(a) * W * 0.34, y: H / 2 + Math.sin(a) * H * 0.34, vx: 0, vy: 0});
  });
  const idx = {}; nodes.forEach((n, i) => { idx[n.id] = i; });
  const edges = (data.edges || []).filter(e => idx[e.source] !== undefined && idx[e.target] !== undefined);
  for (let it = 0; it < 260; it++) {
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        const a = nodes[i], b = nodes[j];
        let dx = a.x - b.x, dy = a.y - b.y;
        let d2 = dx * dx + dy * dy;
        if (d2 < 1) { dx = (Math.random() - .5) * 2; dy = (Math.random() - .5) * 2; d2 = dx * dx + dy * dy; }
        const d = Math.sqrt(d2); const rep = 2400 / d2;
        a.vx += (dx / d) * rep; a.vy += (dy / d) * rep; b.vx -= (dx / d) * rep; b.vy -= (dy / d) * rep;
      }
    }
    for (const e of edges) {
      const a = nodes[idx[e.source]], b = nodes[idx[e.target]];
      const dx = b.x - a.x, dy = b.y - a.y; const d = Math.sqrt(dx * dx + dy * dy) || 1;
      const f = (d - 90) * 0.006;
      a.vx += (dx / d) * f; a.vy += (dy / d) * f; b.vx -= (dx / d) * f; b.vy -= (dy / d) * f;
    }
    for (const n of nodes) { n.vx += (W / 2 - n.x) * 0.002; n.vy += (H / 2 - n.y) * 0.002; n.vx *= 0.82; n.vy *= 0.82; n.x = Math.max(24, Math.min(W - 24, n.x + n.vx)); n.y = Math.max(24, Math.min(H - 24, n.y + n.vy)); }
  }
  const edgeColor = {evidence: "#b98cff", tag: "#4b5a78", link: "#3fb950", supersede: "#f85149"};
  let svg = "";
  for (const e of edges) {
    const a = nodes[idx[e.source]], b = nodes[idx[e.target]];
    const color = edgeColor[e.kind] || "#3a465f";
    svg += '<line x1="' + a.x.toFixed(1) + '" y1="' + a.y.toFixed(1) + '" x2="' + b.x.toFixed(1) + '" y2="' + b.y.toFixed(1) + '" stroke="' + color + '" stroke-width="' + (e.kind === "tag" ? 0.6 : 1) + '" opacity="' + (e.kind === "tag" ? 0.35 : 0.75) + '"></line>';
  }
  for (const n of nodes) {
    const color = (TYPES[n.type] || [])[1] || "#8b949e";
    const r = 4.5 + Math.min(9, Number(n.importance || 5)) * 0.7;
    svg += '<g class="gnode" data-id="' + esc(n.id) + '" style="cursor:pointer"><circle cx="' + n.x.toFixed(1) + '" cy="' + n.y.toFixed(1) + '" r="' + r.toFixed(1) + '" fill="' + color + '" stroke="#0d1118" stroke-width="1.5"></circle><title>' + esc(n.title) + '</title></g>';
    if (Number(n.importance || 0) >= 8) {
      svg += '<text x="' + n.x.toFixed(1) + '" y="' + (n.y - r - 4).toFixed(1) + '" font-size="9" fill="#8b93a5" text-anchor="middle">' + esc(String(n.title || "").slice(0, 18)) + '</text>';
    }
  }
  svgEl.innerHTML = svg;
  $$(".gnode", svgEl).forEach(g => g.addEventListener("click", () => openMemory(g.dataset.id)));
}


setPage("overview");
</script>
</body>
</html>
"""

if __name__ == "__main__":
    raise SystemExit(main())
