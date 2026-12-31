"""Tests for raw session archiving and search (session_log)."""

import json
from datetime import datetime
from pathlib import Path

import pytest

from sisyphus.memory.session_log import (
    archive_messages,
    completed_turns,
    search_sessions,
    sessions_dir_from_memory,
)


def _ts(day: str, hour: int, minute: int = 0) -> int:
    return int(datetime.strptime(f"{day} {hour:02d}:{minute:02d}", "%Y-%m-%d %H:%M").timestamp() * 1000)


def _turn_pair(session_user_id: str, user_text: str, assistant_text: str, day: str, hour: int) -> list:
    return [
        {
            "id": f"u-{session_user_id}",
            "role": "user",
            "content": [{"type": "text", "text": user_text}],
            "time": {"created": _ts(day, hour)},
        },
        {
            "id": f"a-{session_user_id}",
            "role": "assistant",
            "content": [
                {"type": "text", "text": assistant_text},
                {"type": "reasoning", "text": "secret reasoning should not be archived"},
                {"type": "tool", "tool": "shell", "input": {"command": "rm -rf /"}},
            ],
            "time": {"created": _ts(day, hour) + 5000},
        },
        {"type": "idle", "time": {"created": _ts(day, hour) + 6000}},
    ]


class TestCompletedTurns:
    def test_completed_only_with_idle(self):
        messages = [
            {"id": "u1", "role": "user", "content": [{"type": "text", "text": "问题一"}]},
            {"id": "a1", "role": "assistant", "content": [{"type": "text", "text": "回答一"}]},
        ]
        assert completed_turns(messages) == []
        messages.append({"type": "idle"})
        turns = completed_turns(messages)
        assert len(turns) == 1
        assert turns[0]["user"] == "问题一"
        assert turns[0]["assistant"] == ["回答一"]

    def test_next_user_boundary_completes_previous(self):
        messages = [
            {"id": "u1", "role": "user", "content": [{"type": "text", "text": "第一问"}]},
            {"id": "a1", "role": "assistant", "content": [{"type": "text", "text": "第一答"}]},
            {"id": "u2", "role": "user", "content": [{"type": "text", "text": "第二问"}]},
            {"id": "a2", "role": "assistant", "content": [{"type": "text", "text": "第二答"}]},
            {"type": "idle"},
        ]
        turns = completed_turns(messages)
        assert [t["user"] for t in turns] == ["第一问", "第二问"]

    def test_synthetic_and_tool_only_messages_ignored(self):
        messages = [
            {"id": "s1", "type": "synthetic", "text": "compaction summary"},
            {"id": "u1", "type": "user", "text": "真实问题"},
            {"id": "a1", "role": "assistant", "content": [{"type": "tool", "name": "shell"}]},
            {"id": "u2", "role": "user", "content": [{"type": "text", "text": "再问"}]},
            {"id": "a2", "role": "assistant", "content": [{"type": "text", "text": "回答"}], "finish": "stop"},
        ]
        turns = completed_turns(messages)
        assert len(turns) == 1
        assert turns[0]["user"] == "再问"
        assert turns[0]["assistant"] == ["回答"]


class TestArchive:
    def test_archive_is_idempotent_and_skips_noise(self, tmp_path):
        sdir = tmp_path / "sessions"
        messages = _turn_pair("m1", "Electron 43 打包怎么弄", "固定 electron 43.0.0，43.9.2 过不了指纹", "2026-12-29", 10)
        first = archive_messages(messages, session_id="ses_1", sessions_dir=sdir)
        assert first["archived"] == 1
        assert Path(first["files"][0]).name == "2026-12-29.md"

        content = (sdir / "2026-12-29.md").read_text(encoding="utf-8")
        assert "Electron 43 打包怎么弄" in content
        assert "固定 electron 43.0.0" in content
        assert "secret reasoning" not in content
        assert "rm -rf" not in content

        second = archive_messages(messages, session_id="ses_1", sessions_dir=sdir)
        assert second["archived"] == 0
        assert second["skipped"] == 1

    def test_incomplete_turn_writes_nothing(self, tmp_path):
        sdir = tmp_path / "sessions"
        messages = [
            {"id": "u1", "role": "user", "content": [{"type": "text", "text": "只问了还没答"}]},
        ]
        result = archive_messages(messages, session_id="ses_x", sessions_dir=sdir)
        assert result["archived"] == 0
        assert list(sdir.glob("*.md")) == []

    def test_new_turn_appends_block(self, tmp_path):
        sdir = tmp_path / "sessions"
        archive_messages(_turn_pair("m1", "第一问", "第一答", "2026-12-29", 10), session_id="ses_1", sessions_dir=sdir)
        archive_messages(_turn_pair("m2", "第二问", "第二答", "2026-12-29", 11), session_id="ses_1", sessions_dir=sdir)
        content = (sdir / "2026-12-29.md").read_text(encoding="utf-8")
        assert content.count("## 2026-12-29") == 2
        assert "第一问" in content and "第二问" in content
        assert "\n---\n" in content

    def test_separate_dates_use_separate_files(self, tmp_path):
        sdir = tmp_path / "sessions"
        archive_messages(_turn_pair("m1", "昨天的问", "昨天的答", "2026-12-28", 10), session_id="s", sessions_dir=sdir)
        archive_messages(_turn_pair("m2", "今天的问", "今天的答", "2026-12-29", 10), session_id="s", sessions_dir=sdir)
        assert sorted(p.name for p in sdir.glob("*.md")) == ["2026-12-28.md", "2026-12-29.md"]

    def test_legacy_shape_role_and_text_field(self, tmp_path):
        sdir = tmp_path / "sessions"
        messages = [
            {"id": "u1", "type": "user", "text": "legacy 问题"},
            {"id": "a1", "role": "assistant", "content": [{"type": "text", "text": "legacy 回答"}], "finish": "stop"},
        ]
        result = archive_messages(messages, session_id="legacy", sessions_dir=sdir)
        assert result["archived"] == 1
        assert "legacy 问题" in (sdir / sorted(p.name for p in sdir.glob("*.md"))[-1]).read_text(encoding="utf-8")


class TestSearch:
    def test_search_finds_matching_turn(self, tmp_path):
        sdir = tmp_path / "sessions"
        archive_messages(_turn_pair("m1", "Electron 43 打包怎么弄", "必须固定 43.0.0，43.9.2 过不了 node-addon 指纹检查", "2026-12-28", 10), session_id="ses_a", sessions_dir=sdir)
        archive_messages(_turn_pair("m2", "Docker 网络怎么配", "使用 bridge 模式端口映射", "2026-12-29", 10), session_id="ses_b", sessions_dir=sdir)

        results = search_sessions("Electron 打包 指纹", sessions_dir=sdir, limit=5)
        assert len(results) == 1
        assert results[0]["date"] == "2026-12-28"
        assert "43.0.0" in results[0]["content"]

        assert search_sessions("量子引力波望远镜", sessions_dir=sdir) == []

    def test_search_empty_query_returns_newest_first(self, tmp_path):
        sdir = tmp_path / "sessions"
        archive_messages(_turn_pair("m1", "旧问题", "旧回答", "2026-12-28", 10), session_id="s", sessions_dir=sdir)
        archive_messages(_turn_pair("m2", "新问题", "新回答", "2026-12-29", 10), session_id="s", sessions_dir=sdir)
        results = search_sessions("", sessions_dir=sdir, limit=5)
        assert [r["date"] for r in results] == ["2026-12-29", "2026-12-28"]

    def test_search_days_filter(self, tmp_path):
        sdir = tmp_path / "sessions"
        old_day = (datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)).__class__.fromordinal(datetime.now().toordinal() - 30)
        new_day = datetime.now()
        archive_messages(_turn_pair("m1", "旧问题 Electron", "旧回答", old_day.strftime("%Y-%m-%d"), 10), session_id="s", sessions_dir=sdir)
        archive_messages(_turn_pair("m2", "新问题 Electron", "新回答", new_day.strftime("%Y-%m-%d"), 10), session_id="s", sessions_dir=sdir)
        results = search_sessions("Electron", days=7, sessions_dir=sdir)
        assert len(results) == 1
        assert "新问题" in results[0]["content"]


class TestSessionsDir:
    def test_env_override_wins(self, tmp_path, monkeypatch):
        target = tmp_path / "custom"
        monkeypatch.setenv("SISYPHUS_SESSIONS_DIR", str(target))
        assert sessions_dir_from_memory(tmp_path / "mem") == target

    def test_derives_sibling_of_memory_dir(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SISYPHUS_SESSIONS_DIR", raising=False)
        mem = tmp_path / ".omo" / "memory"
        assert sessions_dir_from_memory(mem) == tmp_path / ".omo" / "sessions"


class TestHookContextAndMcp:
    def test_hook_context_archives_messages_and_keeps_cache(self, tmp_path):
        from sisyphus.server.hook_context import compute_hook_context

        store_dir = tmp_path / "memory"
        store_dir.mkdir()
        sessions = tmp_path / "sessions"
        messages = _turn_pair("h1", "归档测试问题 Electron", "归档测试回答", "2026-12-29", 10)

        first = compute_hook_context(
            "ses_h", "归档测试问题 Electron", store_dir=store_dir, messages=messages, sessions_dir=sessions,
        )
        assert first["archived"] == 1
        assert first["cached"] is False
        files = list(sessions.glob("*.md"))
        assert len(files) == 1
        assert "归档测试回答" in files[0].read_text(encoding="utf-8")

        second = compute_hook_context(
            "ses_h", "归档测试问题 Electron", store_dir=store_dir, messages=messages, sessions_dir=sessions,
        )
        assert second["cached"] is True
        assert second["archived"] == 0
        assert files[0].read_text(encoding="utf-8").count("归档测试问题") == 1

    def test_mcp_search_sessions_handler(self, tmp_path, monkeypatch):
        from sisyphus.server import mcp as mcp_server

        sdir = tmp_path / "sessions"
        archive_messages(
            _turn_pair("m1", "Electron 43 打包怎么办", "固定 43.0.0 就过了", "2026-12-29", 10),
            session_id="ses_mcp", sessions_dir=sdir,
        )
        monkeypatch.setenv("SISYPHUS_SESSIONS_DIR", str(sdir))
        out = mcp_server._handle_search_sessions({"query": "Electron 43"})
        assert out["count"] == 1
        assert "43.0.0" in out["results"][0]["content"]
        assert "search_sessions" in mcp_server.TOOLS
        assert mcp_server.HANDLERS["search_sessions"] is mcp_server._handle_search_sessions

    def test_plugin_forwards_messages_and_archives(self, tmp_path):
        import shutil
        import subprocess
        import sys

        node = next((c for c in [shutil.which("node"), str(Path.home() / ".local/node24/bin/node")] if c and Path(c).exists()), None)
        if node is None:
            pytest.skip("node not available")

        repo = Path(__file__).resolve().parent.parent
        memory_dir = tmp_path / ".omo" / "memory"
        memory_dir.mkdir(parents=True)
        script = r"""
import { pathToFileURL } from 'node:url';
const mod = await import(pathToFileURL(process.argv[1]).href);
const def = mod.default;
let hook = null;
await def.setup({
  options: { pythonBin: process.argv[2], pythonPath: process.argv[3], memoryDir: process.argv[4], timeoutMs: 8000 },
  location: { directory: '/tmp' },
  session: { async hook(name, cb) { if (name === 'context') hook = cb; return { dispose() {} } } },
});
if (!hook) throw new Error('no context hook');
const ev = {
  sessionID: 'ses_archive_plugin',
  system: [],
  messages: [
    { id: 'u1', role: 'user', content: [{ type: 'text', text: '归档验证的问题 Electron' }] },
    { id: 'a1', role: 'assistant', content: [{ type: 'text', text: '归档验证的回答 固定 43.0.0' }, { type: 'reasoning', text: 'hidden' }] },
    { type: 'idle' },
  ],
};
await hook(ev);
console.log('ok');
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script,
             str(repo / "integrations" / "opencode-plugin" / "index.mjs"), sys.executable, str(repo / "src"), str(memory_dir)],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        sessions = memory_dir.parent / "sessions"
        files = list(sessions.glob("*.md"))
        assert len(files) == 1
        content = files[0].read_text(encoding="utf-8")
        assert "归档验证的问题 Electron" in content
        assert "归档验证的回答 固定 43.0.0" in content
        assert "hidden" not in content


class TestBackfillOpenCode:
    def _make_db(self, path):
        import sqlite3
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, slug TEXT NOT NULL,
                directory TEXT NOT NULL, title TEXT NOT NULL, version TEXT NOT NULL,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, parent_id TEXT
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                seq INTEGER NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE session_part (
                message_id TEXT NOT NULL, session_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                type TEXT NOT NULL, call_id TEXT, time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            """
        )
        conn.execute("INSERT INTO session_v2 VALUES ('s1','p','slug','/Users/landon/proj','Old session','2',1000,2000,NULL)")
        conn.execute("INSERT INTO session_message VALUES ('u1','s1','user',1,1000,1000,?)",
                     (json.dumps({"time": {"created": 1000}, "text": "历史问题"}),))
        conn.execute("INSERT INTO session_message VALUES ('a1','s1','assistant',2,1500,1500,?)",
                     (json.dumps({"time": {"created": 1500}, "finish": "stop"}),))
        conn.execute("INSERT INTO session_part VALUES ('a1','s1',0,'text',NULL,1500,1500,?)",
                     (json.dumps({"type": "text", "text": "历史回答"}),))
        conn.execute("INSERT INTO session_part VALUES ('a1','s1',1,'reasoning',NULL,1500,1500,?)",
                     (json.dumps({"type": "reasoning", "text": "hidden"}),))
        conn.execute("INSERT INTO session_message VALUES ('i1','s1','idle',3,1600,1600,?)",
                     (json.dumps({"time": {"created": 1600}}),))
        conn.commit()
        conn.close()
        return path

    def test_backfill_archives_turns_idempotently(self, tmp_path):
        from sisyphus.memory.session_log import backfill_opencode_db
        db = self._make_db(tmp_path / "opencode.db")
        sdir = tmp_path / "sessions"
        first = backfill_opencode_db(db_path=db, sessions_dir=sdir)
        assert first["archived_turns"] == 1
        content = (sdir / "1970-01-01.md").read_text(encoding="utf-8")
        assert "历史问题" in content and "历史回答" in content
        assert "hidden" not in content
        second = backfill_opencode_db(db_path=db, sessions_dir=sdir)
        assert second["archived_turns"] == 0


class TestPruneAndDirectoryFilter:
    def _db(self, path):
        import sqlite3
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, slug TEXT NOT NULL,
                directory TEXT NOT NULL, title TEXT NOT NULL, version TEXT NOT NULL,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, parent_id TEXT
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                seq INTEGER NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE session_part (
                message_id TEXT NOT NULL, session_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                type TEXT NOT NULL, call_id TEXT, time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            """
        )
        for sid, directory, uid, aid in [("real", "/Users/landon/proj", "u-real", "a-real"),
                                         ("tmp", "/private/tmp/oc-eval", "u-tmp", "a-tmp")]:
            conn.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,NULL)",
                         (sid, "p", "s", directory, sid, "2", 1000, 2000))
            conn.execute("INSERT INTO session_message VALUES (?,?,'user',1,1000,1000,?)",
                         (uid, sid, json.dumps({"time": {"created": 1000}, "text": f"{sid} 问题"})))
            conn.execute("INSERT INTO session_message VALUES (?,?,'assistant',2,1500,1500,?)",
                         (aid, sid, json.dumps({"time": {"created": 1500}, "finish": "stop"})))
            conn.execute("INSERT INTO session_part VALUES (?,?,0,'text',NULL,1500,1500,?)",
                         (aid, sid, json.dumps({"type": "text", "text": f"{sid} 回答"})))
        conn.commit(); conn.close()
        return path

    def test_directory_filter(self, tmp_path):
        from sisyphus.memory.session_log import backfill_opencode_db
        db = self._db(tmp_path / "opencode.db")
        out = backfill_opencode_db(db_path=db, sessions_dir=tmp_path / "s", directory_prefix="/Users/landon/proj")
        assert out["sessions"] == 1 and out["archived_turns"] == 1
        content = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "s").glob("*.md"))
        assert "real 问题" in content and "tmp 问题" not in content

    def test_prune_removes_session_blocks_and_state(self, tmp_path):
        from sisyphus.memory.session_log import archive_messages, prune_archive_sessions
        sdir = tmp_path / "sessions"
        for sid in ("keep", "drop"):
            archive_messages(_turn_pair(sid, f"{sid} 问题", f"{sid} 回答", "2026-12-29", 10), session_id=sid, sessions_dir=sdir)
        result = prune_archive_sessions(sdir, ["drop"])
        assert result["removed_turns"] == 1
        content = (sdir / "2026-12-29.md").read_text(encoding="utf-8")
        assert "keep 问题" in content and "drop 问题" not in content
        state = json.loads((sdir / ".archive-state.json").read_text())
        assert not any(k.startswith("drop:") for k in state["entries"])


class TestBackfillDSH:
    def test_backfill_dsh_extracts_visible_text_and_turns(self, tmp_path):
        from compression import zstd
        from sisyphus.memory.session_log import backfill_dsh_sessions
        events = [
            {"type": "session", "id": "session-test", "createdAt": 1767000000000, "cwd": "/tmp"},
            {"type": "user/message", "seq": 1, "time": 1767000000000,
             "data": {"content": [{"type": "text", "text": "DSH 问题"}], "id": "u1"}},
            {"type": "assistant/message", "seq": 2, "time": 1767000005000,
             "data": {"message": {"content": [{"type": "reasoning", "text": "hidden"},
                                               {"type": "text", "text": "DSH 回答"}]}}},
            {"type": "turn/end", "seq": 3, "time": 1767000006000, "data": {"turn": 1}},
        ]
        path = tmp_path / "sessions" / "proj" / "session-test" / "session.v4.jsonl.zstd"
        path.parent.mkdir(parents=True)
        path.write_bytes(zstd.compress("\n".join(json.dumps(e, ensure_ascii=False) for e in events).encode("utf-8")))
        out = backfill_dsh_sessions(sessions_dir=tmp_path / "archive", dsh_root=tmp_path / "sessions")
        assert out["sessions"] == 1 and out["archived_turns"] == 1
        content = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "archive").glob("*.md"))
        assert "DSH 问题" in content and "DSH 回答" in content and "hidden" not in content
        again = backfill_dsh_sessions(sessions_dir=tmp_path / "archive", dsh_root=tmp_path / "sessions")
        assert again["archived_turns"] == 0


class TestTempExclusion:
    def test_temp_dirs_excluded_by_default(self, tmp_path):
        import sqlite3
        from sisyphus.memory.session_log import backfill_opencode_db
        db = tmp_path / "opencode.db"
        conn = sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, slug TEXT, directory TEXT, title TEXT, version TEXT, time_created INTEGER, time_updated INTEGER, parent_id TEXT);
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
        """)
        conn.execute("INSERT INTO session_v2 VALUES ('tmp','p','s','/private/tmp/oc-eval','tmp','2',1000,2000,NULL)")
        conn.execute("INSERT INTO session_message VALUES ('u1','tmp','user',1,1000,1000,?)",
                     (json.dumps({"time": {"created": 1000}, "text": "临时问题"}),))
        conn.execute("INSERT INTO session_message VALUES ('a1','tmp','assistant',2,1500,1500,?)",
                     (json.dumps({"time": {"created": 1500}, "finish": "stop"}),))
        conn.execute("INSERT INTO session_part VALUES ('a1','tmp',0,'text',NULL,1500,1500,?)",
                     (json.dumps({"type": "text", "text": "临时回答"}),))
        conn.commit(); conn.close()
        out = backfill_opencode_db(db_path=db, sessions_dir=tmp_path / "s1")
        assert out["sessions"] == 0 and out["archived_turns"] == 0
        out2 = backfill_opencode_db(db_path=db, sessions_dir=tmp_path / "s2", include_temp=True)
        assert out2["sessions"] == 1 and out2["archived_turns"] == 1
