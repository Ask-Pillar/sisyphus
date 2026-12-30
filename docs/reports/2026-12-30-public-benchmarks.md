# Sisyphus 公开记忆基准评测（2026-12-30）

只测**检索**（evidence turn / session 是否进 top-k），因为 Sisyphus 没有回答模型，端到端 QA 准确率不在本报告范围。
公共数据集不进 git：`python3 evals/public/download.py`（--all 含 277MB 的 LongMemEval S）。

## 数据来源
- **LoCoMo**（snap-research/locomo，CC BY-NC 4.0）：10 段长对话、1,986 条 QA，5 个类别（单跳/时间/多跳/开放域/对抗）。每轮对话建为一条记忆（标题 `D<session>:<turn>`，正文带 `[日期] 说话人: 文本`）。
- **LongMemEval oracle**（xiaowu0162/LongMemEval，经 hf-mirror）：500 题，每题仅 2–6 个 evidence session（**偏易**）。
- **LongMemEval S**（同上）：500 题，每题约 48 个 session 的完整 haystack（**真实难度**）。每个 session 建为一条记忆，正文拼入 `[日期] role: content`。
- 弃答题：LongMemEval 以 question_id 含 `_abs` 标记；要求检索返回空才算对。

## 结果（top-k=5，require_match=True）

| 基准 | 样本 | Hit@5 | MRR | 弃答正确率 | 延迟 p50 / p95 |
|---|---|---|---|---|---|
| 私有评测集 | 30（20 事实 + 10 弃答） | 0.9500 | 0.8517 | 1.0000 | 143 / 157 ms |
| LoCoMo | 200 QA（前 2 段对话） | 0.5350 | 0.3663 | n/a | 592 / 777 ms |
| LongMemEval oracle | 100（94 事实 + 6 弃答） | 1.0000 | 0.9415 | 0.00 | 70 / 131 ms |
| LongMemEval S | 100（94 事实 + 6 弃答） | 0.9894 | 0.9351 | 0.00 | 443 / 1114 ms |
| **LongMemEval S（全量）** | **500（470 事实 + 30 弃答）** | **0.9702** | **0.9100** | **0.00** | **442 / 624 ms** |

### LongMemEval S 全量按题型（500 题）

| 题型 | Hit@5 | 样本 |
|---|---|---|
| knowledge-update | 1.000 | 72 |
| single-session-assistant | 1.000 | 56 |
| single-session-user | 1.000 | 64 |
| multi-session | 0.967 | 121 |
| temporal-reasoning | 0.961 | 127 |
| single-session-preference | 0.833 | 30 |
| abstention（`_abs`） | 0.000 | 30 |

## 解读

1. **LongMemEval S 全量 97.0%（100 题样本 98.9%）**：该基准的问题是原话引用型（"What degree did I graduate with?"），目标 session 里原文含关键短语，纯词法 BM25 很容易命中 48 个 session 里的目标。说明 Sisyphus 的“全量池 + require_match”在长 haystack 上召回不错；但**不代表能回答**（还需要从 session 原文里抽取答案，这一步没测）。
2. **弃答 0/30（全量）/ 0/6（样本）**：LongMemEval 的 `_abs` 题，Sisyphus 的 require_match 仍会返回 top-5 非证据 session——因为问题里的词在 haystack 里总能凑到一些。**这是当前最大的短板**，和私有集 100% 弃答形成反差（私有集是人为构造的无关题，公开集的弃答题更接近“有相关词但无答案”）。
3. **LoCoMo 53.5%**：题面多为改写/推断（如问 "research" 对应 "Researching adoption agencies"），纯词法不做语义匹配，命中率低。这是无 embedding 的直接代价。
4. **延迟**：LongMemEval S 每题约 48 session，p50 443ms，仍在可接受范围；LoCoMo 每题约 300 turn，591ms。

## 结论 / 下一步
- 用公开基准替代“只看自家数据集”：应把 **LongMemEval S + LoCoMo** 作为固定门禁（样本 100/200 起步，全量 500/1986 可跑但较慢）。
- 优先补 **弃答判定**（require_match 的阈值/覆盖率规则对 `_abs` 失效）；其次才考虑 embedding/rerank 提升 LoCoMo 改写题。
