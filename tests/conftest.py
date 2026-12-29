"""Shared fixtures for Sisyphus tests."""

import pytest
import tempfile
from pathlib import Path
from sisyphus.memory.store import MemoryStore


@pytest.fixture(autouse=True)
def isolate_memory_dir(tmp_path, monkeypatch):
    """Keep tests from reading or writing the real ~/.omo/memory store."""
    target = tmp_path / ".omo" / "memory"
    monkeypatch.setenv("SISYPHUS_MEMORY_DIR", str(target))
    return target


@pytest.fixture
def memory_store():
    """Create a temporary MemoryStore."""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / ".omo" / "memory"
        yield MemoryStore(base_path=base)
