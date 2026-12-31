"""Tests for the one-shot auto-learning pipeline."""

import json

from sisyphus.memory.auto_learn import run
from sisyphus.memory.session_log import archive_messages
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


def _archive(tmp_path):
    sessions = tmp_path / "sessions"
    archive_messages([
        {"id": "u1", "role": "user", "content": [{"type": "text", "text": TURN["user"]}],
         "time": {"created": 1767000000000}},
        {"id": "a1", "role": "assistant", "content": [{"type": "text", "text": TURN["assistant"]}],
         "time": {"created": 1767000005000}},
        {"type": "idle"},
    ], session_id="ses_x", sessions_dir=sessions)
    return sessions


def test_auto_learn_extracts_once_and_is_incremental(tmp_path):
    sessions = _archive(tmp_path)
    cands = tmp_path / "candidates"
    summary = run(sessions_dir=sessions, candidates_dir=cands, memory_dir=tmp_path / "memory", chat=_fake_chat)
    assert summary["extract"]["candidates_added"] == 1
    assert summary["extract"]["newly_processed"] == 1
    again = run(sessions_dir=sessions, candidates_dir=cands, memory_dir=tmp_path / "memory", chat=_fake_chat)
    assert again["extract"]["turns"] == 0
    state = json.loads((cands / "extract-state.json").read_text(encoding="utf-8"))
    assert len(state["keys"]) == 1


def test_auto_learn_apply_promotes_verified_candidate(tmp_path):
    sessions = _archive(tmp_path)
    cands = tmp_path / "candidates"
    mem = tmp_path / "memory"
    summary = run(sessions_dir=sessions, candidates_dir=cands, memory_dir=mem, chat=_fake_chat, apply=True)
    assert summary["promote"]["promoted"] == 1
    assert len(MemoryStore(base_path=mem).list()) == 1


def test_limit_applies_to_unprocessed_turns(tmp_path):
    sessions = tmp_path / "sessions"
    for i in (1, 2):
        archive_messages([
            {"id": f"u{i}", "role": "user", "content": [{"type": "text", "text": f"问题{i} Electron 版本"}],
             "time": {"created": 1767000000000 + i * 1000}},
            {"id": f"a{i}", "role": "assistant", "content": [{"type": "text", "text": TURN["assistant"]}],
             "time": {"created": 1767000000500 + i * 1000}},
            {"type": "idle"},
        ], session_id=f"ses_{i}", sessions_dir=sessions)
    cands = tmp_path / "candidates"
    first = run(sessions_dir=sessions, candidates_dir=cands, memory_dir=tmp_path / "m", chat=_fake_chat, limit=1)
    assert first["extract"]["newly_processed"] == 1
    second = run(sessions_dir=sessions, candidates_dir=cands, memory_dir=tmp_path / "m", chat=_fake_chat, limit=1)
    assert second["extract"]["newly_processed"] == 1
    third = run(sessions_dir=sessions, candidates_dir=cands, memory_dir=tmp_path / "m", chat=_fake_chat, limit=1)
    assert third["extract"]["turns"] == 0
