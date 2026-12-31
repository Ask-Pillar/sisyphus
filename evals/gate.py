#!/usr/bin/env python3
"""Convenience wrapper: python3 evals/gate.py"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sisyphus.eval_gate import main

if __name__ == "__main__":
    raise SystemExit(main(default_root=ROOT))
