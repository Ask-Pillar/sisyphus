# Sisyphus 评测

四层评测，各自独立可跑：

| 工具 | 测什么 | 数据集 | 需要 LLM |
|---|---|---|---|
| `run_eval.py` | 私有检索集（事实/偏好 + 应弃答） | `evals/dataset.json`（30 条，仓库内） | 否 |
| `public_eval.py --dataset locomo` | LoCoMo evidence-turn recall | `evals/public/locomo10.json`（下载，gitignored） | 否 |
| `public_eval.py --dataset longmemeval_s` | LongMemEval evidence-session recall（oracle 也可） | `evals/public/longmemeval_s.json`（下载，gitignored） | 否 |
| `e2e_qa.py` | 端到端 QA 准确率（retrieval + answer + LLM judge） | LongMemEval，官方 judge 模板 | 是（DeepSeek，OpenAI 兼容） |

## 运行

```bash
# 私有检索集
python3 evals/run_eval.py --top-k 5 --report docs/reports/eval.md

# 公开检索基准（先下载）
python3 evals/public/download.py --all
python3 evals/public_eval.py --dataset locomo --limit 200 --top-k 5
python3 evals/public_eval.py --dataset longmemeval_s --limit 100 --top-k 5

# 端到端 QA（默认读 OpenCode auth.json 的 deepseek key；可用 SISYPHUS_E2E_API_KEY 覆盖）
python3 evals/e2e_qa.py --dataset longmemeval_s --limit 60 --top-k 5 --out evals/e2e_lme_s_60.json
python3 evals/e2e_qa.py --dataset longmemeval_s --limit 60 --no-retrieval --out evals/e2e_lme_s_60_nomem.json
```

`e2e_qa.py` 环境变量：`SISYPHUS_E2E_API_KEY` / `SISYPHUS_E2E_BASE_URL`（默认 `https://api.deepseek.com/v1`）/
`SISYPHUS_E2E_MODEL`（默认 `deepseek-flash`）/ `SISYPHUS_E2E_JUDGE_MODEL`。
LLM 调用通过系统 `curl` 发送（框架 Python 的 urllib 在本机 TLS 会失败）。
`--resume` 可从已有 `--out` 文件续跑；`--only-failed-from <result.json>` 只重跑该结果中 `judge_label=false` 的题目（用于验证 prompt/检索改动）；`--adaptive` 对聚合/比较/偏好类问题自动用 top_k=10 + 12k 上下文，其余保持 5/6000。
