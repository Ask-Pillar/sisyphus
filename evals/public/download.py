#!/usr/bin/env python3
"""Download public memory benchmarks into evals/public/ (not tracked by git).

Usage:
    python3 evals/public/download.py            # core sets
    python3 evals/public/download.py --all      # includes 277MB LongMemEval S
"""
from __future__ import annotations

import argparse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent

FILES = {
    "locomo10.json": "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json",
    "longmemeval_oracle.json": "https://hf-mirror.com/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_oracle.json",
    "longmemeval_s.json": "https://hf-mirror.com/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json",
}
CORE = ["locomo10.json", "longmemeval_oracle.json"]


def fetch(name: str, url: str) -> None:
    dest = HERE / name
    if dest.exists() and dest.stat().st_size > 0:
        print(f"skip {name} ({dest.stat().st_size} bytes)")
        return
    print(f"download {name} ...")
    part = dest.with_suffix(dest.suffix + ".part")
    urllib.request.urlretrieve(url, part)
    part.replace(dest)
    print(f"done {name} ({dest.stat().st_size} bytes)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()
    for name in (FILES if args.all else CORE):
        fetch(name, FILES[name])


if __name__ == "__main__":
    main()
