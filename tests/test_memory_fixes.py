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
