"""Memory lifecycle helpers: snapshots, rollback, TTL expiry.

Snapshots copy the whole memory directory to ``<memory parent>/snapshots/<ts>``
before risky operations (candidate promotion, consolidation, restores). Restore
first snapshots the current state as ``pre-restore`` so a rollback is itself
reversible.
"""
from __future__ import annotations

import argparse
import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from sisyphus.memory.store import MemoryStore


def snapshot_root(memory_dir: Path) -> Path:
    return Path(memory_dir).expanduser().parent / "snapshots"


def snapshot_memory(memory_dir: Path, label: str = "") -> Path:
    base = Path(memory_dir).expanduser()
    root = snapshot_root(base)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{stamp}-{label}" if label else stamp
    dest = root / name
    if dest.exists():
        dest = root / f"{name}-{uuid.uuid4().hex[:4]}"
    shutil.copytree(base, dest)
    return dest


def list_snapshots(memory_dir: Path) -> List[Path]:
    root = snapshot_root(memory_dir)
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def restore_snapshot(memory_dir: Path, snapshot_path: Path) -> Path:
    base = Path(memory_dir).expanduser()
    source = Path(snapshot_path).expanduser()
    if not source.is_dir():
        raise FileNotFoundError(f"snapshot not found: {source}")
    safety = snapshot_memory(base, "pre-restore")
    for entry in list(base.iterdir()):
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    for entry in source.iterdir():
        target = base / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
        else:
            shutil.copy2(entry, target)
    return safety


def expire_memories(memory_dir: Path) -> List[str]:
    return MemoryStore(base_path=memory_dir).expire()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sisyphus memory lifecycle")
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot", help="copy memory dir to snapshots/")
    snap.add_argument("--label", default="")
    sub.add_parser("list", help="list snapshots")
    rest = sub.add_parser("restore", help="restore a snapshot (current state is snapshotted first)")
    rest.add_argument("path")
    sub.add_parser("expire", help="mark TTL-expired memories stale")
    parser.add_argument("--memory-dir", default=str(Path.home() / ".omo" / "memory"))
    args = parser.parse_args(argv)
    memory_dir = Path(args.memory_dir).expanduser()

    if args.command == "snapshot":
        print(snapshot_memory(memory_dir, args.label))
    elif args.command == "list":
        for path in list_snapshots(memory_dir):
            print(path)
    elif args.command == "restore":
        print(restore_snapshot(memory_dir, Path(args.path)))
    elif args.command == "expire":
        stale = expire_memories(memory_dir)
        print(json.dumps({"stale": stale, "count": len(stale)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
