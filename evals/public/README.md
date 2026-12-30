# Public memory benchmarks

Datasets are **not committed** (locomo 2.7M, LongMemEval oracle 15M, LongMemEval S 265M).
Download with:

```bash
python3 evals/public/download.py          # LoCoMo + LongMemEval oracle
python3 evals/public/download.py --all    # also LongMemEval S (277MB)
```

| Dataset | Source | Used for |
|---|---|---|
| `locomo10.json` | snap-research/locomo (CC BY-NC 4.0) | 10 long multi-session conversations, 1,986 QA across 5 categories |
| `longmemeval_oracle.json` | xiaowu0162/LongMemEval (via hf-mirror) | 500 questions, 2–6 evidence sessions each (easy) |
| `longmemeval_s.json` | xiaowu0162/LongMemEval (via hf-mirror) | 500 questions, ~48-session full haystack (real) |

Run:

```bash
python3 evals/public_eval.py --dataset locomo --limit 200 --top-k 5
python3 evals/public_eval.py --dataset longmemeval_s --limit 100 --top-k 5
```

Metrics are **retrieval-only** (evidence turn / evidence session in top-k), because
Sisyphus has no answer model; end-to-end QA accuracy is not measured here.
