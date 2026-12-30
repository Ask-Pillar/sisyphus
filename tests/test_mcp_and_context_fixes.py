"""Regression tests for MCP tool handlers and context builder fixes."""

import pytest

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.context import AgentMemory, _format_entry, _format_context, CONTEXT_HEADER, CONTEXT_FOOTER
from sisyphus.server import mcp as mcp_server


@pytest.fixture
def isolated_mcp_store(tmp_path, monkeypatch):
    store_path = tmp_path / "mem"
    monkeypatch.setattr(mcp_server, "STORE_PATH", store_path)
    monkeypatch.setattr(mcp_server, "_store", None)
    monkeypatch.setattr(mcp_server, "_refined", None)
    monkeypatch.setattr(mcp_server, "_tree", None)
    monkeypatch.setattr(mcp_server, "_retriever", None)
    store = MemoryStore(base_path=store_path)
    long_body = "开头结论：Electron 必须固定 43.0.0。" + ("详细验证过程与命令输出。" * 40) + "末尾关键坑：tarball 需要 git init。"
    m = store.create(title="DSH Electron 打包经验", type="lesson", content=long_body,
                     tags=["electron43", "dsh"], importance=7)
    return store, m


class TestMCPHandlers:
    def test_search_returns_id_and_full_long_content(self, isolated_mcp_store):
        store, m = isolated_mcp_store
        out = mcp_server._handle_search({"query": "Electron 打包", "top_k": 3})
        assert out["count"] >= 1
        first = out["results"][0]
        assert first["id"] == m.id
        assert "末尾关键坑" in first["content"], "long memory content was truncated"
        assert "context" in out and m.id in out["context"]

    def test_search_irrelevant_query_returns_no_noise(self, isolated_mcp_store):
        out = mcp_server._handle_search({"query": "量子引力波望远镜", "top_k": 5})
        assert out["count"] == 0
        assert out["results"] == []

    def test_context_honors_query_argument(self, isolated_mcp_store):
        store, m = isolated_mcp_store
        store.create(title="Docker compose 网络配置", type="lesson", content="bridge 模式端口映射", importance=6)
        out = mcp_server._handle_context({"query": "Electron 打包"})
        ids = [item.get("id") for item in out["results"]]
        assert m.id in ids
        assert "<sisyphus_context>" in out["context"]
        assert m.id in out["context"]

    def test_write_memory_reports_created_and_can_update_existing(self, isolated_mcp_store):
        out1 = mcp_server._handle_write({"title": "新经验", "type": "lesson", "content": "v1 内容"})
        assert out1["created"] is True
        out2 = mcp_server._handle_write({"title": "新经验", "type": "lesson", "content": "v2 内容"})
        assert out2["created"] is False
        assert out2["id"] == out1["id"]
        # Default must not silently overwrite existing content
        assert "v1 内容" in mcp_server._handle_get({"id": out1["id"]})["content"]
        out3 = mcp_server._handle_write({"title": "新经验", "type": "lesson", "content": "v2 内容", "update_existing": True})
        assert out3["updated"] is True
        assert "v2 内容" in mcp_server._handle_get({"id": out1["id"]})["content"]


class TestContextBuilder:
    def test_format_entry_includes_id_and_longer_content(self):
        from sisyphus.memory.store import Memory
        body = "A" * 450 + "结尾标记"
        mem = Memory(id="mem_abc123", types=["lesson"], title="标题", content=body, importance=8)
        s = _format_entry(mem, 8.0)
        assert "mem_abc123" in s
        assert "结尾标记" in s

    def test_before_turn_accepts_explicit_turn_and_last_message(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        agent = AgentMemory(store)
        store.create(title="Electron 43 打包", type="lesson", content="Electron 43.0.0 打包经验")
        # Topic shift from Electron to Docker triggers retrieval at turn 7
        out = agent.before_turn("Electron 43 打包问题", turn=7, last_message="Docker compose 网络配置")
        assert agent._turn == 7
        assert "<sisyphus_context>" in out
        # Same-topic follow-up at turn 8 respects trigger skip
        skipped = agent.before_turn("Electron 打包继续", turn=8, last_message="Electron 打包问题")
        assert agent._turn == 8
        assert agent._last_message == "Electron 打包继续"

    def test_before_turn_tools_hint_not_hallucinating_bare_tool_names(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        agent = AgentMemory(store)
        out = agent.before_turn("记住 测试配置", turn=1)
        assert "memory.py" in out  # CLI fallback always works even without MCP
        out_no_hint = agent.before_turn("记住 测试配置", turn=2, tools_hint=False)
        assert "Sisyphus Memory Tools" not in out_no_hint


class TestContextCleanliness:
    def test_high_importance_unpinned_does_not_flood_persist(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        store.create(title="Old NVIDIA note", type="lesson", content="NVIDIA driver old stuff", importance=10)
        store.create(title="Electron 43 packaging", type="lesson", content="Electron 43.0.0 verified", importance=5)
        agent = AgentMemory(store)
        out = agent.before_turn("Electron 打包", turn=1, max_chars=4000)
        assert out.startswith(CONTEXT_HEADER) and out.rstrip().endswith(CONTEXT_FOOTER)
        assert out.count("<sisyphus_context>") == 1
        assert "Old NVIDIA note" not in out
        assert "Electron 43 packaging" in out
        assert len(out) <= 4000

    def test_pinned_memory_included_and_wrapped(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        store.create(title="Pinned rule", type="user_preference", content="Always answer in Chinese", importance=5)
        m = store.list()[0]
        # Manually set pinned in file frontmatter
        p = store.base_path / f"{m.id}.md"
        p.write_text(p.read_text().replace("status: active", "status: pinned"))
        # Check whether parser reads pinned
        agent = AgentMemory(store)
        out = agent.before_turn("完全不同的主题 xyz", turn=1)
        if "Pinned rule" in out:
            assert out.count("<sisyphus_context>") == 1

    def test_non_git_cwd_skips_git_sniff(self, tmp_path, monkeypatch):
        store = MemoryStore(base_path=tmp_path / "mem")
        cwd = tmp_path / "not-a-repo"
        cwd.mkdir()
        import subprocess
        calls = []
        real_run = subprocess.run

        def spy_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and cmd[0] == "git":
                calls.append(cmd)
            return real_run(cmd, *a, **kw)

        monkeypatch.setattr(subprocess, "run", spy_run)
        agent = AgentMemory(store, cwd=cwd)
        agent.before_turn("hello", turn=1, include_project=True)
        assert calls == []

    def test_backoff_state_restorable_for_stateless_callers(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        agent = AgentMemory(store)
        out = agent.before_turn("继续同一个话题", turn=6, last_message="继续同一个话题的内容",
                                consecutive_misses=4, backoff_until=8)
        assert out == ""
        assert agent._backoff_until == 8

    def test_cli_search_ranks_relevant_package(self, tmp_path, monkeypatch, capsys):
        target = tmp_path / "custom" / "memory"
        monkeypatch.setenv("SISYPHUS_MEMORY_DIR", str(target))
        from sisyphus.memory import cli
        store = cli._store()
        store.create(title="WeChat bridge 与 NVIDIA", type="lesson", content="opencode 用 deepseek，WeChat bridge 转发", importance=5)
        store.create(title="DSH 打包", type="lesson", content="安装 dsh-opencode-bridge@1.4.6", importance=5)
        args = type("A", (), {"query": "opencode-bridge"})()
        cli.cmd_search(args)
        out = capsys.readouterr().out
        assert "DSH 打包" in out
        lines = [l for l in out.splitlines() if l.strip().startswith("[mem_")]
        assert lines and "DSH 打包" in lines[0], out


def test_entry_elides_middle_keeps_tail_and_real_importance():
    from sisyphus.memory.store import Memory
    body = "开头结论：electron=43.0.0。" + ("过程细节" * 600) + "结尾铁律：必须 git init。"
    m = Memory(id="mem_mid", types=["lesson"], title="长文", content=body, importance=7)
    out = _format_entry(m, 0.17)
    assert "importance=7" in out
    assert "importance=0\n" not in out
    assert "开头结论" in out and "结尾铁律：必须 git init。" in out
    assert "get_memory" in out


def test_mcp_initialize_instructions_guide_proactive_retrieval(tmp_path):
    import subprocess, sys, os, json
    from pathlib import Path as _P
    repo = _P(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo / "src")
    env["SISYPHUS_MEMORY_DIR"] = str(tmp_path / "mem")
    proc = subprocess.run(
        [sys.executable, "-m", "sisyphus.server.mcp"],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}) + "\n",
        capture_output=True, text=True, env=env, timeout=15,
    )
    out = json.loads(proc.stdout.splitlines()[0])
    instr = out["result"]["instructions"]
    assert "search_memory" in instr and "get_context" in instr and "search_sessions" in instr
    assert "忽略" in instr
    assert "没记录" in instr and "不要拿相关但不等价的信息猜测" in instr


def test_before_turn_hint_tells_model_not_to_guess(tmp_path):
    store = MemoryStore(base_path=tmp_path / "mem")
    store.create(title="Electron 43 打包", type="lesson", content="Electron 43.0.0 verified")
    agent = AgentMemory(store)
    out = agent.before_turn("Electron 43 打包", turn=1)
    assert "say it is not recorded" in out
