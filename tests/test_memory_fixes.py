"""Regression tests for memory store hygiene, tokenization, and MCP handlers."""

import time
from pathlib import Path

import pytest

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.retrieval import ContextRetriever


class TestRecallStatsHygiene:
    def test_record_recall_does_not_dirty_store_or_bump_updated_at(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        m = store.create(title="Recall target", type="lesson", content="abc", importance=5)
        store.clear_dirty()
        updated_at = store.get(m.id).updated_at
        index_before = (store.base_path / "INDEX.md").read_text()
        ops_before = (store.base_path / "operations.jsonl").read_text().splitlines()

        assert hasattr(store, "record_recall"), "MemoryStore.record_recall missing"
        store.record_recall(m.id, "2026-12-29T06:00:00+00:00")

        got = store.get(m.id)
        assert got.recall_count == 1
        assert got.last_recalled_at == "2026-12-29T06:00:00+00:00"
        assert got.updated_at == updated_at
        assert store.is_dirty is False
        assert (store.base_path / "INDEX.md").read_text() == index_before
        ops_after = (store.base_path / "operations.jsonl").read_text().splitlines()
        assert len(ops_after) == len(ops_before)

    def test_retrieve_does_not_mark_store_dirty(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        refined = RefinedStore(base_path=tmp_path / "mem")
        store.create(title="Electron 43 packaging", type="lesson", content="electron 43.0.0 works", importance=5)
        store.clear_dirty()
        r = ContextRetriever(store, refined, subagent=None)
        results = r.retrieve("Electron 43", top_k=3)
        assert results
        assert store.is_dirty is False


class TestEnvOverride:
    def test_cli_store_honors_sisyphus_memory_dir(self, tmp_path, monkeypatch):
        target = tmp_path / "custom" / ".omo" / "memory"
        monkeypatch.setenv("SISYPHUS_MEMORY_DIR", str(target))
        from sisyphus.memory import cli
        store = cli._store()
        assert store.base_path == target


class TestTokenizationAndTrigger:
    def test_hyphenated_identifier_splits_into_subwords(self):
        from sisyphus.memory.tokenize import tokenize
        toks = tokenize("dsh-opencode-bridge@1.4.6")
        assert "opencode" in toks
        assert "bridge" in toks
        assert "dsh" in toks

    def test_chinese_bigrams_without_external_deps(self):
        from sisyphus.memory.tokenize import tokenize
        toks = tokenize("记忆系统修复")
        assert "记忆" in toks
        assert "系统" in toks

    def test_chinese_topic_shift_not_falsely_triggered(self):
        from sisyphus.memory.trigger import l1_topic_shift
        r = l1_topic_shift("我们刚才在排查记忆系统的问题", "记忆系统为什么检索不准")
        assert r.should_trigger is False

    def test_chinese_real_topic_shift_triggers(self):
        from sisyphus.memory.trigger import l1_topic_shift
        r = l1_topic_shift("Electron 43 打包流程", "晚上吃什么饭")
        assert r.should_trigger is True


class TestRetrievalRelevance:
    def test_opencode_bridge_finds_dsh_memory_not_wechat_bridge(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        refined = RefinedStore(base_path=tmp_path / "mem")
        store.create(
            title="WeChat bridge 与 NVIDIA 配置",
            type="lesson",
            content="5月27日修复了 WeChat bridge 消息转发和 NVIDIA API 配置",
            importance=5,
        )
        store.create(
            title="DSH DeepSeek Harness 打包",
            type="lesson",
            content="安装 dsh-opencode-bridge@1.4.6 需要 @deepseek-ai/dsh-tools>=0.2.2-rc.2",
            importance=5,
        )
        r = ContextRetriever(store, refined, subagent=None)
        results = r.retrieve("opencode-bridge", top_k=3, require_match=True)
        assert results, "expected relevant results"
        assert results[0][0].title == "DSH DeepSeek Harness 打包"

    def test_irrelevant_non_empty_query_returns_empty_not_random_old_memories(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        refined = RefinedStore(base_path=tmp_path / "mem")
        store.create(title="PostgreSQL 调优", type="lesson", content="shared_buffers 配置", importance=10)
        store.create(title="WeChat bridge", type="lesson", content="微信消息转发", importance=9)
        r = ContextRetriever(store, refined, subagent=None)
        results = r.retrieve("量子引力波望远镜", top_k=3, require_match=True)
        assert results == []

    def test_auto_reranker_does_not_retry_missing_deps(self, tmp_path, monkeypatch):
        store = MemoryStore(base_path=tmp_path / "mem")
        refined = RefinedStore(base_path=tmp_path / "mem")
        for i in range(10):
            store.create(title=f"lesson {i}", type="lesson", content=f"content {i}")
        r = ContextRetriever(store, refined, subagent=None)
        import builtins
        real_import = builtins.__import__
        calls = []

        def spy_import(name, *args, **kwargs):
            if name.startswith("reranker_bce") or name == "sisyphus.memory.reranker_bce":
                calls.append(name)
                raise AssertionError("should not import BCE reranker when torch/transformers missing")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", spy_import)
        r.retrieve("lesson", top_k=5)
        r.retrieve("lesson", top_k=5)
        assert calls == []


class TestMetadataAndPhraseMatching:
    def test_store_list_excludes_moc_and_index_files(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        store.create(title="Real lesson", type="lesson", content="body")
        (store.base_path / "MOC.md").write_text("# MOC\n## lesson\n- [[x|MOC Sisyphus Memory Index]]\n")
        titles = [m.title for m in store.list()]
        assert "Real lesson" in titles
        assert not any("MOC" in t and "Memory Index" in t for t in titles)
        assert all(not m.id.startswith("MOC") for m in store.list())
        index_text = (store.base_path / "INDEX.md").read_text()
        store._rebuild_index()
        index_text = (store.base_path / "INDEX.md").read_text()
        assert "MOC Sisyphus" not in index_text

    def test_compound_hyphen_query_ranks_package_above_scattered_words(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        refined = RefinedStore(base_path=tmp_path / "mem")
        store.create(title="当前部署环境状态", type="note",
                     content="opencode 用 deepseek，WeChat bridge 通过 ACP 连接", importance=5)
        store.create(title="DSH DeepSeek Harness 打包", type="project_context",
                     content="安装 dsh-opencode-bridge@1.4.6 需要 dsh-tools", importance=5)
        r = ContextRetriever(store, refined, subagent=None)
        results = r.retrieve("opencode-bridge", top_k=2, require_match=True)
        assert results
        assert results[0][0].title == "DSH DeepSeek Harness 打包"


def test_ordinal_tokens_emit_digits():
    from sisyphus.memory.tokenize import keywords
    toks = keywords("what was the 27th parameter")
    assert "27" in toks
