"""Tests for the candidate memory pipeline (extract → verify → promote)."""

import json
from pathlib import Path

from sisyphus.memory.candidates import (
    build_extraction_messages,
    iter_archive_turns,
    load_candidates,
    parse_extraction,
    propose_candidates,
    promote_pending,
    select_recent_turns,
    validate_candidate,
)
from sisyphus.memory.store import MemoryStore


TURN = {
    "date": "2026-12-29",
    "when": "2026-12-29 15:00:00",
    "session_id": "ses_x",
    "user": "Electron 版本怎么选？",
    "assistant": "Electron 必须固定 43.0.0，43.9.2 过不了 node-addon-require-builtin 指纹检查。",
}


def _fake_chat(messages):
    return json.dumps({"memories": [
        {"turn": 1, "type": "lesson", "title": "Electron 固定 43.0.0",
         "content": "macOS 12 上必须用 Electron 43.0.0；43.9.2 过不了指纹检查。",
         "tags": ["electron"], "quote": "43.9.2 过不了 node-addon-require-builtin 指纹检查"},
    ]})


def test_validate_candidate_accepts_verbatim_quote():
    ok, problems, confidence = validate_candidate(json.loads(_fake_chat([]))["memories"][0], TURN)
    assert ok and not problems and confidence >= 0.7


def test_validate_candidate_rejects_missing_quote_and_transient():
    item = json.loads(_fake_chat([]))["memories"][0]
    bad = dict(item, quote="完全不存在的引文")
    ok, problems, _ = validate_candidate(bad, TURN)
    assert not ok and "quote-not-in-turn" in problems

    transient = dict(item, content="PID 12345 正在跑，等会重启")
    ok, problems, _ = validate_candidate(transient, TURN)
    assert not ok and "transient-state" in problems


def test_parse_extraction_tolerates_code_fence():
    raw = "```json\n" + _fake_chat([]) + "\n```"
    assert len(parse_extraction(raw)) == 1
    assert parse_extraction("not json") == []


def test_propose_then_promote_and_dedupe(tmp_path):
    cand_dir = tmp_path / "candidates"
    mem_dir = tmp_path / "memory"
    out = propose_candidates([TURN], _fake_chat, directory=cand_dir, model="test")
    assert out["candidates_added"] == 1
    store = MemoryStore(base_path=mem_dir)
    result = promote_pending(store, directory=cand_dir, apply=True)
    assert result["promoted"] == 1
    mems = store.list()
    assert len(mems) == 1
    assert mems[0].source.startswith("llm:")
    assert mems[0].evidence and "ses_x" in mems[0].evidence[0]

    # Re-proposing the same candidate is deduplicated; promotion no-ops.
    out2 = propose_candidates([TURN], _fake_chat, directory=cand_dir, model="test")
    assert out2["duplicates"] == 1
    assert promote_pending(store, directory=cand_dir, apply=True)["promoted"] == 0


def test_iter_archive_turns_parses_daily_file(tmp_path):
    line = "# Session archive · 2026-12-29\n\n## 2026-12-29 15:00:00 · ses_x\n\n**User**\n\n问\n\n**Assistant**\n\n答\n"
    (tmp_path / "2026-12-29.md").write_text(line, encoding="utf-8")
    turns = list(iter_archive_turns(tmp_path))
    assert len(turns) == 1
    assert turns[0]["user"] == "问" and turns[0]["assistant"] == "答" and turns[0]["session_id"] == "ses_x"


def test_select_recent_turns_filters_since_and_limit():
    turns = [dict(TURN, date=f"2026-12-2{i}", when=f"2026-12-2{i} 10:00:00") for i in range(5)]
    picked = select_recent_turns(turns, limit=2, since="2026-12-23")
    assert [t["date"] for t in picked] == ["2026-12-23", "2026-12-24"]


def test_promote_parks_overlapping_candidate_as_conflict(tmp_path):
    from sisyphus.memory.candidates import find_conflict, save_candidates
    cand_dir = tmp_path / "candidates"
    mem_dir = tmp_path / "memory"
    store = MemoryStore(base_path=mem_dir)
    store.create(title="Electron 固定 43.0.0", type="lesson",
                 content="Electron 必须固定 43.0.0，43.9.2 过不了 node-addon-require-builtin 指纹检查",
                 tags=["electron"])
    cand = {
        "id": "cand_c1", "type": "lesson", "title": "Electron 固定 42.x 更合适",
        "content": "Electron 42.x 过不了 node-addon-require-builtin 指纹检查，应固定 42.x",
        "tags": ["electron"], "evidence": [{"session_id": "s", "quote": "q"}],
        "confidence": 0.8, "status": "pending", "reason": "",
        "extractor": "llm:test", "created_at": "", "updated_at": "",
    }
    save_candidates([cand], cand_dir)
    assert find_conflict(store, cand) is not None
    result = promote_pending(store, directory=cand_dir, apply=True)
    assert result["promoted"] == 0 and result["conflicts"] == 1
    assert len(store.list()) == 1


def test_supersede_with_candidate_replaces_conflicting_memory(tmp_path):
    from sisyphus.memory.candidates import supersede_with_candidate, save_candidates
    store = MemoryStore(base_path=tmp_path / "memory")
    old = store.create(title="Electron 固定 43.0.0", type="lesson",
                       content="Electron 必须固定 43.0.0，43.9.2 过不了 node-addon-require-builtin 指纹检查",
                       tags=["electron"])
    cand = {
        "id": "cand_s1", "type": "lesson", "title": "Electron 固定 42.x",
        "content": "Electron 必须固定 42.x，43 系列过不了 node-addon-require-builtin 指纹检查",
        "tags": ["electron"], "evidence": [{"session_id": "s1", "quote": "q"}],
        "confidence": 0.8, "status": "conflict", "reason": f"overlaps:{old.id}",
        "extractor": "llm:test", "created_at": "", "updated_at": "",
    }
    save_candidates([cand], tmp_path / "candidates")
    result = supersede_with_candidate("cand_s1", store, directory=tmp_path / "candidates")
    assert result["ok"] and result["superseded"] == old.id
    assert store.get(old.id).status == "superseded"
    new = store.get(result["memory_id"])
    assert new.supersedes == old.id and new.status == "active"


def test_gate_rejects_progress_reports_and_allows_negated_guessing():
    item = json.loads(_fake_chat([]))["memories"][0]
    progress = dict(item, title="完成 9 个修复提交并验证通过", content="修复了 9 个提交，pytest 461 passed")
    ok, problems, _ = validate_candidate(progress, TURN)
    assert not ok and "progress-report" in problems

    lesson = dict(item, title="先验证再下结论", content="应直接查源码验证，而不是靠猜测")
    ok, problems, _ = validate_candidate(lesson, TURN)
    assert "uncertain" not in problems


def test_turn_key_and_incremental_processed_keys(tmp_path):
    from sisyphus.memory.candidates import turn_key
    key = turn_key(TURN)
    assert key == turn_key(dict(TURN))
    assert key != turn_key(dict(TURN, user="另一个问题"))
    out = propose_candidates([TURN], _fake_chat, directory=tmp_path / "c", model="test", turn_keys=[key])
    assert out["processed_keys"] == [key]


def test_undo_promotion_restores_old_memory(tmp_path):
    from sisyphus.memory.candidates import supersede_with_candidate, save_candidates, undo_candidate
    store = MemoryStore(base_path=tmp_path / "memory")
    old = store.create(title="Electron 固定 43.0.0", type="lesson",
                       content="Electron 必须固定 43.0.0，43.9.2 过不了 node-addon-require-builtin 指纹检查",
                       tags=["electron"])
    cand = {
        "id": "cand_u1", "type": "lesson", "title": "Electron 固定 42.x",
        "content": "Electron 必须固定 42.x，43 系列过不了 node-addon-require-builtin 指纹检查",
        "tags": ["electron"], "evidence": [{"session_id": "s1", "quote": "q"}],
        "confidence": 0.8, "status": "conflict", "reason": f"overlaps:{old.id}",
        "extractor": "llm:test", "created_at": "", "updated_at": "",
    }
    save_candidates([cand], tmp_path / "candidates")
    promoted = supersede_with_candidate("cand_u1", store, directory=tmp_path / "candidates")
    assert promoted["ok"] and store.get(old.id).status == "superseded"
    undo = undo_candidate("cand_u1", store, directory=tmp_path / "candidates")
    assert undo["ok"] and undo["status"] == "conflict"
    assert store.get(promoted["memory_id"]).deleted is True
    assert store.get(old.id).status == "active"


def test_make_llm_client_reads_local_llm_json(tmp_path, monkeypatch):
    from sisyphus.memory.candidates import _make_llm_client
    for var in ("SISYPHUS_LLM_API_KEY", "SISYPHUS_LLM_BASE_URL", "SISYPHUS_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".omo").mkdir()
    (tmp_path / ".omo" / "llm.json").write_text(
        json.dumps({"api_key": "k-test", "base_url": "https://example.test/v1", "model": "m-test"}),
        encoding="utf-8",
    )
    client = _make_llm_client()
    assert client.api_key == "k-test"
    assert client.base_url == "https://example.test/v1"
    assert client.model == "m-test"
    assert client.timeout == 120


def _verifier_chat_factory(verifier_reply):
    calls = {"n": 0}
    def chat(messages):
        calls["n"] += 1
        system = messages[0]["content"]
        if "strict evidence verifier" in system:
            return verifier_reply
        return json.dumps({"memories": [
            {"turn": 1, "type": "lesson", "title": "Electron 固定 43.0.0",
             "content": "Electron 必须固定 43.0.0；43.9.2 过不了 node-addon-require-builtin 指纹检查。",
             "tags": ["electron"], "quote": "43.9.2 过不了指纹检查"},
        ]})
    return chat, calls


def test_second_pass_verifier_rescues_paraphrased_quote(tmp_path):
    verbatim = "43.9.2 过不了 node-addon-require-builtin 指纹检查"
    chat, calls = _verifier_chat_factory(json.dumps({"supported": True, "quote": verbatim}, ensure_ascii=False))
    out = propose_candidates([TURN], chat, directory=tmp_path / "c", model="test", verify=True)
    assert out["candidates_added"] == 1 and out["verified"] == 1
    assert calls["n"] == 2
    cand = load_candidates(tmp_path / "c")[0]
    assert cand["status"] == "pending" and cand["evidence"][0]["quote"] == verbatim


def test_second_pass_verifier_rejects_unsupported(tmp_path):
    chat, calls = _verifier_chat_factory(json.dumps({"supported": False, "reason": "not in turn"}))
    out = propose_candidates([TURN], chat, directory=tmp_path / "c", model="test", verify=True)
    assert out["candidates_added"] == 0 and out["rejected"] == 1
    assert calls["n"] == 2
    assert load_candidates(tmp_path / "c")[0]["status"] == "rejected"
