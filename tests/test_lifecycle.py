"""Tests for schema v2 lifecycle: supersede, TTL expiry, snapshot/restore."""

from datetime import datetime, timedelta, timezone

from sisyphus.memory.store import MemoryStore
from sisyphus.memory.lifecycle import list_snapshots, restore_snapshot, snapshot_memory
from sisyphus.memory.refined import RefinedStore
from sisyphus.memory.retrieval import ContextRetriever


def test_supersede_keeps_history_and_hides_old(tmp_path):
    store = MemoryStore(base_path=tmp_path / "mem")
    old = store.create(title="Electron 版本 旧", type="lesson", content="Electron 使用 43.9.2", importance=7)
    new = store.create(title="Electron 版本 新", type="lesson", content="Electron 必须固定 43.0.0", importance=7)
    assert store.supersede(old.id, new.id, now="2026-12-31T10:00:00+08:00")
    old_after = store.get(old.id)
    new_after = store.get(new.id)
    assert old_after.status == "superseded" and old_after.superseded_by == new.id
    assert old_after.valid_to == "2026-12-31T10:00:00+08:00"
    assert new_after.supersedes == old.id and new_after.status == "active"
    r = ContextRetriever(store, RefinedStore(base_path=tmp_path / "mem"), subagent=None)
    ids = [m.id for m, _ in r.retrieve("Electron 版本", top_k=5, require_match=True)]
    assert old.id not in ids


def test_expire_marks_only_ttl_expired(tmp_path):
    store = MemoryStore(base_path=tmp_path / "mem")
    old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    exp = store.create(title="带 TTL 的旧记忆", type="project_context", content="临时环境说明", importance=5)
    exp.ttl_days = 7
    exp.last_verified_at = old_ts
    store._write_topic(exp)
    keep = store.create(title="不带 TTL 的记忆", type="lesson", content="永久经验", importance=5)
    stale = store.expire(now=datetime.now(timezone.utc))
    assert stale == [exp.id]
    assert store.get(exp.id).status == "stale"
    assert store.get(keep.id).status == "active"


def test_snapshot_and_restore(tmp_path):
    mem = tmp_path / "memory"
    store = MemoryStore(base_path=mem)
    m = store.create(title="保留的记忆", type="lesson", content="v1", importance=5)
    snap = snapshot_memory(mem, "test")
    paths = list_snapshots(mem)
    assert paths
    assert snap in paths
    store.update(m.id, content="v2")
    assert "v2" in store.get(m.id).content
    restore_snapshot(mem, snap)
    assert "v1" in store.get(m.id).content
    # a pre-restore safety snapshot exists
    assert any("pre-restore" in p.name for p in list_snapshots(mem))
