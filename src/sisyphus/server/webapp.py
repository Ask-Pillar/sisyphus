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
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.session_log import search_sessions, sessions_dir_from_memory
from sisyphus.memory.candidates import (
    candidates_dir as default_candidates_dir,
    load_candidates,
    promote_candidate,
    save_candidates,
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
                results.append({"file": path.name, "summary": data["summary"]})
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
        active = sum(1 for m in raw + refined if m.status == "active")
        candidates = load_candidates(self.candidates_dir)
        by_status: Dict[str, int] = {}
        for cand in candidates:
            by_status[cand.get("status", "pending")] = by_status.get(cand.get("status", "pending"), 0) + 1
        return {
            "memories": {"total": len(raw) + len(refined), "raw": len(raw), "refined": len(refined), "active": active},
            "archive": _archive_stats(self.sessions_dir),
            "candidates": {"total": len(candidates), "by_status": by_status},
            "snapshots": _snapshot_count(self.memory_dir),
            "evals": _load_evals(self.repo_root),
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
            "ttl_days": m.ttl_days,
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

        def do_GET(self):  # noqa: N802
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
                return self._json({"candidates": load_candidates(state.candidates_dir)})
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
            return self._json({"error": "not found"}, 404)

        def do_POST(self):  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length > 65536:
                return self._json({"error": "body too large"}, 413)
            if length:
                self.rfile.read(length)
            m = re.match(r"^/api/candidates/([^/]+)/(promote|reject)$", path)
            if m:
                candidate_id, action = m.group(1), m.group(2)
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
:root{--bg:#0f1115;--panel:#181b22;--panel2:#1f2430;--fg:#e6e6e6;--dim:#9aa4b2;--accent:#5aa9ff;--border:#2b3240;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--purple:#bc8cff}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;font-size:14px;line-height:1.45}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;border-bottom:1px solid var(--border);background:var(--panel);position:sticky;top:0;z-index:5}
header h1{font-size:16px;font-weight:600}
header .sub{color:var(--dim);font-size:12px}
nav{display:flex;gap:6px;padding:12px 22px 0}
nav button{background:transparent;border:1px solid transparent;color:var(--dim);padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px}
nav button:hover{color:var(--fg)}
nav button.active{background:var(--panel2);border-color:var(--border);color:var(--fg)}
main{padding:16px 22px 40px;max-width:1280px;margin:0 auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:18px}
.stat{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:14px}
.stat .num{font-size:24px;font-weight:700}
.stat .label{color:var(--dim);font-size:12px;margin-top:2px}
.stat .hint{color:var(--dim);font-size:11px;margin-top:6px}
.toolbar{display:flex;gap:10px;margin-bottom:12px;flex-wrap:wrap}
input,select{background:var(--panel2);border:1px solid var(--border);color:var(--fg);border-radius:8px;padding:8px 12px;font-size:13px;outline:none}
input{flex:1;min-width:220px}
input:focus{border-color:var(--accent)}
.card{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:12px 14px;margin-bottom:10px;cursor:pointer}
.card:hover{border-color:var(--accent)}
.card .top{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.badge{font-size:11px;padding:2px 7px;border-radius:6px;background:var(--panel2);color:var(--dim)}
.badge.type{background:rgba(90,169,255,.15);color:var(--accent)}
.badge.ok{background:rgba(63,185,80,.15);color:var(--ok)}
.badge.warn{background:rgba(210,153,34,.15);color:var(--warn)}
.badge.bad{background:rgba(248,81,73,.15);color:var(--bad)}
.badge.purple{background:rgba(188,140,255,.15);color:var(--purple)}
.card .title{font-weight:600;flex:1;min-width:120px}
.card .preview{color:var(--dim);font-size:12.5px;margin-top:6px;white-space:pre-wrap;max-height:70px;overflow:hidden}
.card .meta{color:var(--dim);font-size:11px;margin-top:8px;display:flex;gap:10px;flex-wrap:wrap}
.pre{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:14px;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,Menlo,monospace;font-size:12.5px}
.muted{color:var(--dim)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
button.btn{background:var(--panel2);border:1px solid var(--border);color:var(--fg);border-radius:8px;padding:6px 12px;cursor:pointer;font-size:12.5px}
button.btn:hover{border-color:var(--accent)}
button.btn.ok{color:var(--ok)} button.btn.bad{color:var(--bad)}
h2{font-size:15px;margin:18px 0 10px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
td,th{border-bottom:1px solid var(--border);padding:7px 8px;text-align:left;vertical-align:top}
th{color:var(--dim);font-weight:500}
details summary{cursor:pointer;color:var(--accent)}
dialog{background:var(--panel);color:var(--fg);border:1px solid var(--border);border-radius:12px;padding:0;max-width:820px;width:92vw}
dialog::backdrop{background:rgba(0,0,0,.55)}
.dlg-head{display:flex;justify-content:space-between;align-items:center;padding:12px 16px;border-bottom:1px solid var(--border)}
.dlg-body{padding:14px 16px;max-height:70vh;overflow:auto}
.kv{display:grid;grid-template-columns:110px 1fr;gap:4px 12px;margin-bottom:12px;font-size:12.5px}
.kv div:nth-child(odd){color:var(--dim)}
.hidden{display:none}
</style>
</head>
<body>
<header>
  <h1>Sisyphus 记忆系统</h1>
  <span class="sub" id="subtitle">本地仪表盘 · 只绑定 127.0.0.1</span>
</header>
<nav>
  <button class="tab active" data-tab="overview">概览</button>
  <button class="tab" data-tab="memories">记忆</button>
  <button class="tab" data-tab="candidates">候选memory</button>
  <button class="tab" data-tab="sessions">会话归档</button>
  <button class="tab" data-tab="evals">评测</button>
</nav>
<main>
  <section id="tab-overview">
    <div class="grid" id="stats"></div>
    <h2>最新评测结果</h2>
    <div id="overview-evals"></div>
    <h2>候选层</h2>
    <div id="overview-candidates"></div>
  </section>

  <section id="tab-memories" class="hidden">
    <div class="toolbar">
      <input id="mem-search" placeholder="搜索记忆（关键词，实时过滤）">
      <select id="mem-type"><option value="">全部类型</option></select>
    </div>
    <div id="mem-list"></div>
  </section>

  <section id="tab-candidates" class="hidden">
    <p class="muted" style="margin-bottom:10px">候选记忆不会参与检索；通过验证门的候选可由你在这里人工推广或拒绝。</p>
    <div id="cand-list"></div>
  </section>

  <section id="tab-sessions" class="hidden">
    <div class="toolbar">
      <input id="sess-search" placeholder="搜索原始会话归档（例如：Electron 43 / 某个报错原文）">
      <button class="btn" id="sess-run">搜索</button>
    </div>
    <div id="sess-list"></div>
  </section>

  <section id="tab-evals" class="hidden">
    <div id="eval-list"></div>
  </section>
</main>

<dialog id="detail">
  <div class="dlg-head"><strong id="detail-title"></strong><button class="btn" id="detail-close">关闭</button></div>
  <div class="dlg-body" id="detail-body"></div>
</dialog>

<script>
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function api(path, opts) {
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}
document.querySelectorAll(".tab").forEach(btn => btn.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  const name = btn.dataset.tab;
  ["overview","memories","candidates","sessions","evals"].forEach(t => $("#tab-" + t).classList.toggle("hidden", t !== name));
  if (name === "memories") loadMemories();
  if (name === "candidates") loadCandidates();
  if (name === "evals") loadEvals();
}));

function badge(text, cls) { return '<span class="badge ' + (cls || "") + '">' + esc(text) + '</span>'; }

async function loadOverview() {
  const o = await api("/api/overview");
  const c = o.memories, a = o.archive, cd = o.candidates;
  const cards = [
    ["总记忆", c.total, c.raw + " raw + " + c.refined + " refined", ""],
    ["活跃记忆", c.active, "status=active", "ok"],
    ["会话归档", a.turns + " 轮", a.days + " 个日期文件", ""],
    ["候选记忆", cd.total, JSON.stringify(cd.by_status), cd.total ? "warn" : ""],
    ["快照", o.snapshots, "~/.omo/snapshots", ""],
    ["评测文件", o.evals.length, "evals/*.json", ""],
  ];
  $("#stats").innerHTML = cards.map(x =>
    '<div class="stat"><div class="num">' + esc(x[1]) + '</div><div class="label">' + esc(x[0]) +
    '</div><div class="hint">' + esc(x[2]) + '</div></div>').join("");
  $("#overview-evals").innerHTML = renderEvals(o.evals).slice(0, 4000);
  $("#overview-candidates").innerHTML = renderCandidates((await api("/api/candidates")).candidates).slice(0, 4000) ||
    '<p class="muted">当前没有候选记忆。</p>';
}

function renderEvals(evals) {
  if (!evals || !evals.length) return '<p class="muted">还没有评测结果文件。</p>';
  return evals.map(e => {
    const s = e.summary || {};
    const keys = Object.keys(s).filter(k => !["by_type","by_status"].includes(k));
    return '<div class="card" style="cursor:default"><div class="top"><span class="badge">' + esc(e.file) +
      '</span></div><div class="meta">' + keys.map(k => esc(k) + "=" + esc(JSON.stringify(s[k]))).join(" · ") +
      '</div>' + (s.by_type ? '<div class="meta">' + Object.entries(s.by_type).map(([k,v]) => esc(k) + ": " + esc(JSON.stringify(v))).join(" · ") + '</div>' : '') + '</div>';
  }).join("");
}

let allMemories = [];
async function loadMemories() {
  const q = $("#mem-search").value.trim();
  const t = $("#mem-type").value;
  const data = await api("/api/memories?q=" + encodeURIComponent(q) + "&type=" + encodeURIComponent(t));
  allMemories = data.memories;
  $("#mem-list").innerHTML = allMemories.length ? allMemories.map(m =>
    '<div class="card" data-id="' + esc(m.id) + '"><div class="top">' +
    (m.types || []).map(x => badge(x, "type")).join("") +
    '<span class="title">' + esc(m.title) + '</span><span class="badge">⭐ ' + esc(m.importance) + '</span>' +
    (m.status && m.status !== "active" ? badge(m.status, m.status === "superseded" ? "bad" : "warn") : "") + '</div>' +
    '<div class="preview">' + esc(m.preview) + '</div><div class="meta"><span>' + esc(m.id) + '</span><span>更新 ' + esc(m.updated_at || "") +
    '</span>' + (m.source ? '<span>来源 ' + esc(m.source) + '</span>' : "") + '</div></div>').join("")
    : '<p class="muted">没有找到匹配的记忆。</p>';
  document.querySelectorAll("#mem-list .card").forEach(c => c.addEventListener("click", () => showMemory(c.dataset.id)));
  if (!$("#mem-type").dataset.filled) {
    const types = new Set();
    allMemories.forEach(m => (m.types || []).forEach(t => types.add(t)));
    [...types].sort().forEach(t => { const o = document.createElement("option"); o.value = t; o.textContent = t; $("#mem-type").appendChild(o); });
    $("#mem-type").dataset.filled = "1";
  }
}
$("#mem-search").addEventListener("input", () => { clearTimeout(window._mt); window._mt = setTimeout(loadMemories, 200); });
$("#mem-type").addEventListener("change", loadMemories);

async function showMemory(id) {
  const m = await api("/api/memory/" + encodeURIComponent(id));
  $("#detail-title").textContent = m.title;
  $("#detail-body").innerHTML =
    '<div class="kv"><div>id</div><div>' + esc(m.id) + '</div><div>types</div><div>' + esc((m.types || []).join(", ")) +
    '</div><div>status</div><div>' + esc(m.status) + '</div><div>importance</div><div>' + esc(m.importance) +
    '</div><div>tags</div><div>' + esc((m.tags || []).join(", ")) + '</div><div>source</div><div>' + esc(m.source) +
    '</div><div>session</div><div>' + esc(m.session_id) + '</div><div>created</div><div>' + esc(m.created_at) +
    '</div><div>updated</div><div>' + esc(m.updated_at) + '</div>' +
    (m.valid_from || m.valid_to ? '<div>valid</div><div>' + esc(m.valid_from) + " → " + esc(m.valid_to) + '</div>' : '') +
    (m.supersedes ? '<div>supersedes</div><div>' + esc(m.supersedes) + '</div>' : '') +
    (m.superseded_by ? '<div>superseded_by</div><div>' + esc(m.superseded_by) + '</div>' : '') +
    (m.ttl_days ? '<div>ttl_days</div><div>' + esc(m.ttl_days) + '</div>' : '') +
    '</div>' + (m.evidence && m.evidence.length ? '<h2>证据</h2><div class="pre">' + esc(m.evidence.join("\n")) + '</div>' : '') +
    '<h2>内容</h2><div class="pre">' + esc(m.content) + '</div>';
  $("#detail").showModal();
}
$("#detail-close").addEventListener("click", () => $("#detail").close());

function renderCandidates(cands) {
  if (!cands || !cands.length) return "";
  return cands.map(c => {
    const st = c.status || "pending";
    const cls = st === "promoted" ? "ok" : (st === "rejected" ? "bad" : (st === "conflict" ? "warn" : "purple"));
    const actions = (st === "pending" || st === "conflict")
      ? '<div class="row" style="margin-top:8px"><button class="btn ok" data-act="promote" data-id="' + esc(c.id) +
        '">通过并写入</button><button class="btn bad" data-act="reject" data-id="' + esc(c.id) + '">拒绝</button></div>'
      : "";
    const evidence = (c.evidence || []).map(e => "session " + e.session_id + ": " + e.quote).join("\n");
    return '<div class="card" style="cursor:default"><div class="top">' + badge(st, cls) + badge(c.type || "", "type") +
      '<span class="title">' + esc(c.title) + '</span><span class="badge">conf ' + esc(c.confidence) + '</span></div>' +
      '<div class="preview">' + esc(c.content) + '</div>' +
      '<div class="meta"><span>' + esc(c.id) + '</span>' + (c.reason ? '<span>原因: ' + esc(c.reason) + '</span>' : "") + '</div>' +
      (evidence ? '<details><summary>证据</summary><div class="pre" style="margin-top:6px">' + esc(evidence) + '</div></details>' : "") +
      actions + '</div>';
  }).join("");
}
async function loadCandidates() {
  const data = await api("/api/candidates");
  $("#cand-list").innerHTML = renderCandidates(data.candidates) || '<p class="muted">当前没有候选记忆。</p>';
  document.querySelectorAll("#cand-list button[data-act]").forEach(b => b.addEventListener("click", async () => {
    try {
      await api("/api/candidates/" + encodeURIComponent(b.dataset.id) + "/" + b.dataset.act, {method: "POST"});
      await loadCandidates();
    } catch (e) { alert(e.message); }
  }));
}

$("#sess-run").addEventListener("click", async () => {
  const q = $("#sess-search").value.trim();
  const data = await api("/api/archive?q=" + encodeURIComponent(q));
  $("#sess-list").innerHTML = data.results.length ? data.results.map(r =>
    '<div class="card" style="cursor:default"><div class="top">' + badge(r.date) + '<span class="title">' + esc(r.header || "") + '</span></div>' +
    '<div class="preview" style="max-height:none;white-space:pre-wrap">' + esc(r.content || r.snippet) + '</div></div>').join("")
    : '<p class="muted">没有找到归档。</p>';
});
$("#sess-search").addEventListener("keydown", e => { if (e.key === "Enter") $("#sess-run").click(); });

async function loadEvals() {
  const data = await api("/api/evals");
  $("#eval-list").innerHTML = renderEvals(data.evals);
}

loadOverview();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
