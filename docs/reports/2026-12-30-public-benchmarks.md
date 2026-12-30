# Sisyphus 公开记忆基准评测（2026-12-30）

只测**检索**（evidence turn / session 是否进 top-k），因为 Sisyphus 没有回答模型，端到端 QA 准确率不在本报告范围。
公共数据集不进 git：`python3 evals/public/download.py`（--all 含 277MB 的 LongMemEval S）。

## 数据来源
- **LoCoMo**（snap-research/locomo，CC BY-NC 4.0）：10 段长对话、1,986 条 QA，5 个类别（单跳/时间/多跳/开放域/对抗）。每轮对话建为一条记忆（标题 `D<session>:<turn>`，正文带 `[日期] 说话人: 文本`）。
- **LongMemEval oracle**（xiaowu0162/LongMemEval，经 hf-mirror）：500 题，每题仅 2–6 个 evidence session（**偏易**）。
- **LongMemEval S**（同上）：500 题，每题约 48 个 session 的完整 haystack（**真实难度**）。每个 session 建为一条记忆，正文拼入 `[日期] role: content`。
- **`_abs` 弃答题**（LongMemEval 用 question_id 含 `_abs` 标记）：证据是 `answer_*_abs` session。LongMemEval 的弃答是在**回答阶段**判定的（模型须回答“未提及”），不是“检索返回空”。本报告按 evidence-session 命中计分，并在 MCP instructions / 上下文块里加了明确的“没有答案就说没记录”指令。

## 结果（top-k=5，require_match=True）

| 基准 | 样本 | Hit@5 | MRR | 弃答证据命中率 | 延迟 p50 / p95 |
|---|---|---|---|---|---|
| 私有评测集 | 30（20 事实 + 10 弃答） | 0.9500 | 0.8517 | 1.0000（返回空） | 143 / 157 ms |
| LoCoMo | 200 QA（前 2 段对话） | 0.5350 | 0.3663 | n/a | 592 / 777 ms |
| **LoCoMo（全量）** | **1,986 QA（10 段对话全部）** | **0.5378** | **0.4051** | **n/a** | **857 / 1511 ms** |
| LongMemEval oracle | 100（94 事实 + 6 `_abs`） | 1.0000 | 1.0000 | 1.0000 | 66 / 145 ms |
| **LongMemEval S（全量）** | **500（470 事实 + 30 `_abs`）** | **0.9700** | **0.9086** | **0.9667（29/30）** | **442 / 624 ms** |

### LoCoMo 全量按类别（1,986 题）

| 类别 | Hit@5 | 样本 |
|---|---|---|
| 1 single-hop | 0.344 | 282 |
| 2 temporal | 0.595 | 321 |
| 3 multi-hop | 0.292 | 96 |
| 4 open-domain | 0.587 | 841 |
| 5 adversarial | 0.578 | 446 |

### LongMemEval S 全量按题型（500 题）

| 题型 | Hit@5 | 样本 |
|---|---|---|
| knowledge-update | 1.000 | 78 |
| single-session-assistant | 1.000 | 56 |
| single-session-user | 0.986 | 70 |
| multi-session | 0.970 | 133 |
| temporal-reasoning | 0.962 | 133 |
| single-session-preference | 0.833 | 30 |
| `_abs`（弃答证据命中） | 0.967 | 30 |

## 解读

1. **LongMemEval S 全量 97.0%**：该基准的问题多是原话引用型（"What degree did I graduate with?"），目标 session 里含关键短语，纯词法 BM25 在约 48 个 session 的 haystack 上召回很强。**但这只是检索命中，不代表回答正确**——从 session 原文抽取答案并推理这一步没测。
2. **弃答：之前的 0/30 是评测口径错误**。`_abs` 题的 evidence session（`answer_*_abs`）其实检索到了 29/30；LongMemEval 的 abstention 是端到端回答指标（模型要回答“未提及”），不是“检索返回空”。已修正 `public_eval.py`，并在 MCP `initialize.instructions` 和 `before_turn` 的工具提示里加了“检索到的记忆没有明确答案就直说没记录，不要拿相关但不等价的信息猜测”。端到端弃答需要回答模型 + judge，尚未测。
3. **LoCoMo 全量 53.78%（200 题样本 53.5% 一致）**：题面多为改写/推断（如问 "research" 对应 "Researching adoption agencies"），纯词法不做语义匹配，命中率低；single-hop 34.4%、multi-hop 29.2% 最弱，temporal/open-domain 约 59%。这是无 embedding 的直接代价。
4. **single-session-preference 0.833**：偏好类问题需要从对话里提炼“用户会喜欢什么”，纯词法召回证据轮次较难。
5. **延迟**：LongMemEval S 每题约 48 session，p50 442ms；LoCoMo 每题约 300 turn，592ms。

## 结论 / 下一步
- 公开基准固定为 **LongMemEval S（500）+ LoCoMo（1,986）**；报告数字均由 `evals/public_eval.py` 复现。
- 下一步优先级：① LoCoMo 语义匹配缺口（可选 embedding/rerank，需先证明收益）；② preference 类召回；③ 端到端 QA 评测（需要回答模型 + judge，可选做）。
