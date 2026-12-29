"""Regression tests for lexical ranking, version tokenization, and recall side effects."""

import json
from datetime import datetime, timedelta, timezone

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.retrieval import BM25Ranker, ContextRetriever
from sisyphus.memory.tokenize import terms, tokenize


class TestVersionTokenization:
    def test_tokenize_preserves_dotted_versions(self):
        toks = tokenize("OpenCode v2.6.6 挂载指南")
        assert "opencode" in toks
        assert "v2.6.6" in toks
        assert "2.6.6" in toks
        # Must not emit the noisy short prefix "v2" for a dotted version
        assert "v2" not in toks

        bridge = tokenize("安装 dsh-opencode-bridge@1.4.6 需要 dsh-tools")
        assert "opencode" in bridge and "bridge" in bridge
        assert "1.4.6" in bridge

    def test_terms_keep_frequency_and_drop_stopwords(self):
        ts = terms("the alpha alpha and 的 beta")
        assert ts.count("alpha") == 2
        assert "the" not in ts and "and" not in ts
        assert "beta" in ts


class TestBM25:
    def test_term_frequency_affects_score(self):
        from sisyphus.memory.store import Memory
        m_many = Memory(id="m1", types=["lesson"], title="widget", content="alpha alpha alpha alpha alpha beta gamma delta epsilon zeta eta theta iota kappa", importance=5)
        m_one = Memory(id="m2", types=["lesson"], title="widget", content="alpha beta gamma delta epsilon zeta eta theta iota kappa lambda", importance=5)
        bm = BM25Ranker([m_many, m_one])
        res = bm.search("alpha", top_k=2)
        assert res and res[0][0].id == "m1"

    def test_stopword_only_query_returns_empty(self):
        from sisyphus.memory.store import Memory
        m = Memory(id="m1", types=["lesson"], title="the and of", content="the and of", importance=5)
        bm = BM25Ranker([m])
        assert bm.search("the and of", top_k=2) == []


class TestLexicalMatchedRetrieval:
    def _retriever(self, tmp_path):
        store = MemoryStore(base_path=tmp_path / "mem")
        refined = RefinedStore(base_path=tmp_path / "mem")
        return store, refined, ContextRetriever(store, refined, subagent=None)

    def test_exact_version_match_outranks_common_version_prefix(self, tmp_path):
        store, refined, r = self._retriever(tmp_path)
        store.create(
            title="全市场8系统对比v2+Hermes",
            type="decision",
            content="基于 v2 方案对比了多个 agent memory 系统。",
            importance=9,
        )
        long_body = (
            "实测 OpenCode v2.6.6 挂载 MCP 与本地插件：mcp.servers.sisyphus 配置、"
            + "context hook 注入与状态缓存细节 " * 40
            + "版本 v2.6.6 关键坑点是 event.messages 形状。"
        )
        store.create(
            title="OpenCode v2.6.6 挂载 Sisyphus MCP 与自动记忆注入",
            type="lesson",
            content=long_body,
            importance=7,
            tags=["opencode", "mcp"],
        )
        results = r.retrieve("OpenCode v2.6.6", top_k=3, require_match=True)
        assert results, "expected exact match"
        assert results[0][0].title.startswith("OpenCode v2.6.6")
        assert all("8系统对比" not in m.title for m, _ in results)

    def test_multi_token_match_outranks_single_token_match(self, tmp_path):
        store, refined, r = self._retriever(tmp_path)
        store.create(title="五月旧笔记", type="note", content="今天讨论了 v2 的路线图", importance=8)
        store.create(
            title="OpenCode v2.6.6 挂载指南",
            type="lesson",
            content="OpenCode v2.6.6 的 MCP 与插件配置" + "补充细节" * 80,
            importance=5,
        )
        results = r.retrieve("OpenCode v2.6.6", top_k=2, require_match=True)
        assert results
        assert results[0][0].title == "OpenCode v2.6.6 挂载指南"

    def test_exact_match_found_outside_moc_type_and_hot_window(self, tmp_path):
        store, refined, r = self._retriever(tmp_path)
        for i in range(25):
            store.create(title=f"近期笔记 {i}", type="note", content=f"今日进展 {i}", importance=4)
        old = store.create(
            title="QuantumFluxXYZ 架构决策",
            type="decision",
            content="QuantumFluxXYZ 采用事件溯源与快照双写。",
            importance=6,
        )
        old.created_at = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
        store._write_topic(old)
        from sisyphus.memory.moc import MocGenerator
        MocGenerator(store, refined).generate()
        results = r.retrieve("QuantumFluxXYZ", top_k=5, require_match=True)
        assert results, "expected old decision memory found despite MOC type + hot window"
        assert results[0][0].id == old.id

    def test_require_match_only_records_recall_for_returned_items(self, tmp_path):
        store, refined, r = self._retriever(tmp_path)
        a = store.create(title="AlphaWidget 配置", type="lesson", content="AlphaWidget beta gamma", importance=5)
        b = store.create(title="AlphaWidget 备选", type="lesson", content="AlphaWidget beta gamma", importance=5)
        results = r.retrieve("AlphaWidget", top_k=1, require_match=True)
        assert len(results) == 1
        returned_id = results[0][0].id
        assert store.get(returned_id).recall_count == 1
        other_id = b.id if returned_id == a.id else a.id
        assert store.get(other_id).recall_count == 0

        # Zero-match query must not bump recall counts at all
        before_a = store.get(a.id).recall_count
        before_b = store.get(b.id).recall_count
        assert r.retrieve("完全不存在的关键词ZXQ", top_k=3, require_match=True) == []
        assert store.get(a.id).recall_count == before_a
        assert store.get(b.id).recall_count == before_b

    def test_require_match_does_not_write_files_for_filtered_out(self, tmp_path):
        store, refined, r = self._retriever(tmp_path)
        store.create(title="WeChat bridge", type="lesson", content="微信消息转发与 v2 测试", importance=8)
        store.create(title="OpenCode v2.6.6 guide", type="lesson", content="OpenCode v2.6.6 MCP 插件", importance=5)
        files = sorted(store.base_path.glob("mem_*.md"))
        mtimes = {f.name: f.stat().st_mtime_ns for f in files}
        results = r.retrieve("OpenCode v2.6.6", top_k=2, require_match=True)
        assert len(results) == 1
        wechat = [f for f in store.base_path.glob("mem_*.md") if "WeChat" in f.read_text()][0]
        assert wechat.stat().st_mtime_ns == mtimes[wechat.name]
