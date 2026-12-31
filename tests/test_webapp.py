"""Tests for the human-facing web dashboard (stdlib HTTP server)."""

import json
import threading
import urllib.error
import urllib.parse
import urllib.request

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.session_log import archive_messages
from sisyphus.memory.candidates import save_candidates
from sisyphus.server.webapp import create_server


def _start(tmp_path):
    mem = tmp_path / "memory"
    store = MemoryStore(base_path=mem)
    store.create(title="Electron 固定 43.0.0", type="lesson",
                 content="Electron 必须固定 43.0.0，43.9.2 过不了指纹检查", tags=["electron"])
    sessions = tmp_path / "sessions"
    archive_messages([
        {"id": "u1", "role": "user", "content": [{"type": "text", "text": "Electron 怎么打包"}],
         "time": {"created": 1767000000000}},
        {"id": "a1", "role": "assistant", "content": [{"type": "text", "text": "Electron 固定 43.0.0"}],
         "time": {"created": 1767000005000}},
        {"type": "idle"},
    ], session_id="s1", sessions_dir=sessions)
    cand_dir = tmp_path / "candidates"
    save_candidates([{
        "id": "cand_1", "type": "lesson", "title": "候选记忆", "content": "候选内容",
        "tags": [], "evidence": [{"session_id": "s1", "quote": "Electron 固定 43.0.0"}],
        "confidence": 0.8, "status": "pending", "reason": "", "extractor": "llm:test",
        "created_at": "", "updated_at": "",
    }], cand_dir)
    repo = tmp_path / "repo"
    (repo / "evals").mkdir(parents=True)
    (repo / "evals" / "e.json").write_text(json.dumps({"summary": {"hit_at_k": 0.9}}), encoding="utf-8")
    server = create_server(port=0, memory_dir=mem, sessions_dir=sessions, cadir=cand_dir, repo_root=repo)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return json.loads(resp.read())


def _post(port, path):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}", method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def test_webapp_endpoints(tmp_path):
    server, port = _start(tmp_path)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "Sisyphus 记忆系统" in html
            assert "已拒绝" in html and "待审核" in html
        overview = _get(port, "/api/overview")
        assert overview["memories"]["total"] >= 1
        assert overview["archive"]["turns"] == 1
        assert overview["candidates"]["total"] == 1
        assert "effect" in overview
        assert overview["evals"][0]["file"] == "e.json"
        assert "mtime" in overview["evals"][0]
        graph = _get(port, "/api/graph")
        assert len(graph["nodes"]) >= 1
        sess = _get(port, "/api/session?id=s1")
        assert len(sess["turns"]) == 1
        memories = _get(port, "/api/memories?q=Electron")
        assert memories["memories"] and memories["memories"][0]["title"] == "Electron 固定 43.0.0"
        detail = _get(port, "/api/memory/" + memories["memories"][0]["id"])
        assert "43.9.2" in detail["content"]
        archive = _get(port, "/api/archive?q=Electron")
        assert archive["results"] and "Electron" in archive["results"][0]["content"]
        cands = _get(port, "/api/candidates")["candidates"]
        assert cands[0]["id"] == "cand_1"
        rejected = _post(port, "/api/candidates/cand_1/reject")
        assert rejected["status"] == "rejected"
    finally:
        server.shutdown(); server.server_close()


def test_webapp_promote_candidate(tmp_path):
    server, port = _start(tmp_path)
    try:
        result = _post(port, "/api/candidates/cand_1/promote")
        assert result["ok"] and result["status"] == "promoted"
        memories = _get(port, "/api/memories?q=" + urllib.parse.quote("候选记忆"))["memories"]
        assert any(m["title"] == "候选记忆" for m in memories)
        cands = _get(port, "/api/candidates")["candidates"]
        assert cands[0]["memory_id"] == result["memory_id"]
        undo = _post(port, "/api/candidates/cand_1/undo")
        assert undo["ok"] and undo["status"] == "pending"
        assert undo["removed_memory"] == result["memory_id"]
    finally:
        server.shutdown(); server.server_close()


def test_effect_score_computation(tmp_path):
    from sisyphus.server.webapp import State
    repo = tmp_path / "repo"
    evals = repo / "evals"
    evals.mkdir(parents=True)
    files = {
        "public_results_longmemeval_s_500.json": {"summary": {"hit_at_k": 0.9}},
        "e2e_lme_s_fact60_adaptive_v1prompt.json": {"summary": {"fact_accuracy": 0.6}},
        "e2e_lme_s_abs30_adaptive_v1prompt.json": {"summary": {"abstention_accuracy": 1.0}},
        "public_results_locomo_1986.json": {"summary": {"hit_at_k": 0.5}},
    }
    for name, data in files.items():
        (evals / name).write_text(json.dumps(data), encoding="utf-8")
    mem = tmp_path / "memory"
    MemoryStore(base_path=mem).create(title="t", type="lesson", content="c")
    state = State(mem, tmp_path / "sessions", tmp_path / "cands", repo)
    effect = state.effect()
    assert len(effect["dimensions"]) == 4
    assert effect["score"] == 73.5
    assert effect["grade"] == "中上"
    assert len(effect["radar"]["axes"]) == 6
    assert effect["gap_to_80"]["missing"] == 6.5
    assert effect["gap_to_80"]["options"]
    assert isinstance(effect["score_history"], list)


def test_webapp_supersede_candidate(tmp_path):
    server, port = _start(tmp_path)
    try:
        mems = _get(port, "/api/memories?q=Electron")["memories"]
        old_id = mems[0]["id"]
        cand = {
            "id": "cand_c", "type": "lesson", "title": "Electron 固定 42.x",
            "content": "Electron 42.x 过不了指纹检查，应固定 42.x", "tags": ["electron"],
            "evidence": [{"session_id": "s1", "quote": "q"}], "confidence": 0.8,
            "status": "conflict", "reason": "overlaps:" + old_id, "extractor": "llm:test",
            "created_at": "", "updated_at": "",
        }
        save_candidates([cand], tmp_path / "candidates")
        cands = _get(port, "/api/candidates")["candidates"]
        assert cands[0]["conflict_memory"]["id"] == old_id
        result = _post(port, "/api/candidates/cand_c/supersede")
        assert result["ok"] and result["superseded"] == old_id
        old = _get(port, "/api/memory/" + old_id)
        assert old["status"] == "superseded"
    finally:
        server.shutdown(); server.server_close()


def test_webapp_returns_json_500_on_unexpected_error(tmp_path, monkeypatch):
    import sisyphus.server.webapp as webapp
    server, port = _start(tmp_path)
    try:
        def boom(*args, **kwargs):
            raise RuntimeError("boom")
        monkeypatch.setattr(webapp, "promote_candidate", boom)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/candidates/cand_1/promote",
                                     data=b"{}", method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "expected HTTPError"
        except urllib.error.HTTPError as e:
            data = json.loads(e.read())
            assert e.code == 500
            assert data["ok"] is False and "boom" in data["error"]
    finally:
        server.shutdown(); server.server_close()
