# Sisyphus — 个性化检索推荐系统

为 AI Agent 构建的持久记忆系统。从存储到排序，从单池到多池，从被动检索到主动触发。

## 架构

```
推荐视角:  用户画像 → 物料池 → 召回 → 粗排 → 精排 → 重排 → 反馈
Sisyphus:  Personal  → 4池    → BM25  → Decay → BCE  → MMR  → rate/dismiss
```

| 层级 | 实现 |
|------|------|
| 用户画像 | Personal Memory (偏好/习惯/反馈) |
| 物料池 | personal / project / knowledge / shared 四池（`unified.py`）；主记忆库 `~/.omo/memory/` |
| 召回 | BM25 + FTS5 + Tree Browse（零依赖 `tokenize.py`） |
| 粗排 | `require_match=True` 走全量关键词过滤 + BM25（真实词频 + 标题/标签 2x 加权）；`decay_score`（半衰期 180 天）仅作有界 tie-breaker |
| 精排 | BCE Reranker (同 topic 8+ 且 torch/transformers 可用时自动激活) |
| 重排 | DiversityReranker (类型配额 + MMR) |
| 反馈 | rate_memory(1-5) + dismiss_memory |
| 反茧房 | Forgotten Gems (10% 轮转) + 多样性保底 + 对立观点 |

## 触发系统

三级触发，平衡准确率与性能：

| 级别 | 方式 | 延迟 |
|------|------|------|
| L0 | 信号词正则（记住/之前/recall） | < 1ms |
| L1 | 周期性触发 + 话题切换检测（overlap coefficient） | < 5ms |
| L2 | 指数退避（连续无命中跳过） | 0ms |

## 自动注入（OpenCode V2）

`integrations/opencode-plugin/` 是零依赖 OpenCode 本地插件，通过 `ctx.session.hook("context")` 在每个新用户消息时调用：

```
python3 -m sisyphus.server.hook_context   # stdin JSON → stdout 单行 JSON {context, turn, cached, ...}
```

- 按 `(sessionID, 用户消息 id, 消息签名)` 在 JS 内存缓存检索 Promise，工具续跑复用同一 `<sisyphus_context>` 块且不重复起子进程。
- 每次 hook 把精简后的对话消息传给 Python：已完成轮次（idle / 下一条用户消息 / finish=stop）幂等归档到 `~/.omo/sessions/YYYY-MM-DD.md`，只用可见文本，不含 reasoning/tool 噪声；同一消息 id 不重复写入。
- 状态持久化在 `<memory>/cache/turn_state.json`（按 `last_query_hash` 幂等缓存、7 天 TTL、flock + 原子替换）。
- 配置见 `~/.config/opencode/opencode.json` 的 `plugins`（目录路径）与 `mcp.servers.sisyphus`（`protocol: "legacy"`）。
- hook 失败静默降级（超时 5s），不影响模型请求；不自动跑 LLM 抽取沉淀。

## DeepSeek Harness（DSH）

DSH 0.2.2-rc.2 桌面版自带 `@deepseek-ai/dsh-mcp-client`。在 `~/.dsh/profiles/desktop/cordis.patch.yml` 追加一项 `insert`（`id: mcp-sisyphus`、`name: '@deepseek-ai/dsh-mcp-client'`、`config.serverName: sisyphus`、`transport: stdio`、`command` 绝对路径 Python、`args: [-m, sisyphus.server.mcp]`、`env` 带 `PYTHONPATH`/`SISYPHUS_MEMORY_DIR`、`cwd: !!js process.cwd()`），保存后桌面版热重载并启动 MCP 子进程，新建 DSH 会话即可看到 15 个 `mcp__sisyphus__*` 工具。DSH 没有自动注入 hook，靠 MCP `initialize.instructions` 引导模型主动检索/写入。

## 自动学习（候选层：抽取 → 验证 → 晋升）

```
归档 ~/.omo/sessions/ ──LLM 离线抽取──▶ ~/.omo/candidates/candidates.jsonl
        │                                   │ 证据校验 / 临时状态拒绝 / 去重 / 冲突检测
        ▼                                   ▼
MemoryStore ~/.omo/memory/  ◀── promote_pending（仅通过验证且无冲突）── 候选
```

```bash
# 回填旧 OpenCode / DSH 会话到归档（幂等）
python3 -m sisyphus.memory.session_log backfill-opencode
python3 -m sisyphus.memory.session_log backfill-dsh
# 一键自动学习：回填新会话 → 增量抽取候选（--apply 才会自动写入通过验证门的候选）
python3 -m sisyphus.memory.auto_learn --sleep 2
# 抽取（默认只生成 pending 候选，不写精选库）
python3 -m sisyphus.memory.candidates extract --limit 20 --since 2026-12-29
# 增量：只处理没抽过的轮次（状态在 ~/.omo/candidates/extract-state.json）
python3 -m sisyphus.memory.candidates extract --incremental --limit 200
# 人工查看 / 处理
python3 -m sisyphus.memory.candidates list --status pending
python3 -m sisyphus.memory.candidates set-status <id> rejected
# 通过验证且与已有记忆不冲突的候选晋升（--apply）
python3 -m sisyphus.memory.candidates extract --limit 20 --apply
```

`backfill-opencode` 默认跳过 `/tmp`、`/private/tmp`、`.../T/opencode/` 下的临时测试会话（需要时加 `--include-temp`）。

抽取默认带二次校验：引文不逐字时由 LLM verifier 从原轮次重新摘取逐字引文（`--no-verify` 关闭）。

LLM 配置优先级：环境变量 `SISYPHUS_LLM_API_KEY` / `SISYPHUS_LLM_BASE_URL` / `SISYPHUS_LLM_MODEL` → `~/.omo/llm.json`（`{api_key, base_url, model}`，定时任务用）→ OpenCode deepseek auth；
验证门要求逐字引文出现在原轮次中、拒绝 PID/进度等易变状态和不确定措辞、
与已有记忆高度重叠的候选标为 `conflict` 不自动写入。

## 人类可读仪表盘（Web UI）

MCP 是给模型用的 stdio 协议；给**人看的**配套页面是同一个仓库里的零依赖本地 Web 服务：

```bash
python3 -m sisyphus.server.webapp --port 8765
# 浏览器打开 http://127.0.0.1:8765/
```

页面（只绑定 127.0.0.1；审核动作会写 `~/.omo`，所以运行服务的进程需要对该目录有写权限，不要放在只读沙箱里）：
- **概览**：记忆总数/活跃数、归档轮次、候选状态、快照、评测摘要
- **记忆**：搜索/按类型过滤，点击查看完整内容、证据、supersede/TTL 字段
- **候选**：查看 pending/conflict 候选及其证据，可人工「通过并写入」或「拒绝」
- **会话归档**：全文搜索 `~/.omo/sessions` 的原始对话
- **评测**：`evals/*.json` 的最新指标；顶部有「系统效果」评分卡（0-100 加权：找得到 25% · 答得对 35% · 不乱说 20% · 换个说法 20%，自动学习/纠错标未验证）

## MCP 工具

`python3 -m sisyphus.server.mcp`（stdio，15 个工具）：

| 工具 | 功能 |
|------|------|
| search_memory | 检索记忆，返回带 id/完整 content 的结果与 `<sisyphus_context>` 块 |
| search_sessions | 搜索原始会话归档 `~/.omo/sessions`（具体经过/报错原文，留空返回最近轮次） |
| get_memory | 按 id 取单条全文 |
| get_context | 按 query 生成 `<sisyphus_context>` 上下文块 |
| write_memory | 写入记忆（同名同类型去重返回已有 id，`update_existing=True` 才覆盖） |
| list_memories | 列出记忆 |
| memory_stats | 记忆库统计 |
| delete_memory | 软删除记忆 |
| rate_memory | 评分 1-5 |
| dismiss_memory | 屏蔽记忆 |
| run_pipeline | 离线巩固流水线 |
| import_memories | 导入 md/jsonl |
| import_knowledge | 导入文档到知识库 |
| switch_scope | 切换检索范围 |
| list_pools | 列出所有池 |

## 存储

- **真实记忆库**: `~/.omo/memory/` — Markdown + YAML frontmatter（raw `mem_*.md` + refined `ref_*.md` + `INDEX.md` + `MOC.md` + `operations.jsonl` + `cache/turn_state.json`）。
- **MemoryStore**: 文件式存储（`SISYPHUS_MEMORY_DIR` 可覆盖路径）；`record_recall` 只改 recall 统计，不脏库、不写操作日志。
- **KnowledgeBase**: SQLite FTS5 分块（500 词/chunk）。
- **多池适配**: `~/.omo/{personal,projects,knowledge,shared}/`（`unified.py`，与主记忆库分离）。
- **Session 日志**: `~/.omo/sessions/{date}.md` — 已完成的 user+assistant 轮次（插件自动归档，`.archive-state.json` 按消息 id 幂等去重），用 `search_sessions` 或 `python3 -m sisyphus.memory.session_log search <query>` 检索。

## 生命周期 / 回滚（schema v2）

```bash
python3 -m sisyphus.memory.lifecycle snapshot --label before-change   # 快照到 ~/.omo/snapshots/<ts>
python3 -m sisyphus.memory.lifecycle list
python3 -m sisyphus.memory.lifecycle restore ~/.omo/snapshots/<ts>   # 恢复前会自动存 pre-restore 快照
python3 -m sisyphus.memory.lifecycle expire                          # 把 ttl_days 过期的记忆标 stale
```

记忆支持 `supersedes`/`superseded_by`/`valid_from`/`valid_to`/`confidence`/`last_verified_at`/`ttl_days`；
被 `supersede` 或 `stale` 的记忆保留文件但不再参与检索。

## 回归门禁

```bash
python3 evals/gate.py          # 或 python3 -m sisyphus.eval_gate --repo-root .
```

阈值在 `evals/gates.json`（每个基准的指标下限），任何一项缺失或低于下限即退出码 1；
仪表盘「系统效果」面板也会显示 回归门禁 PASS/FAIL。当前 9 项全部 PASS。

## 测试

477 测试全通过（`cd sisyphus && python3 -m pytest -q`）。模块覆盖：

| 模块 | 测试 |
|------|------|
| store | CRUD + 软删除 + 迁移 + recall 统计不脏库 |
| tokenize / retrieval | 版本号/连字符分词 + BM25 词频 + 相关性过滤 + 路径路由 |
| trigger | 60 样本准确率 + overlap coefficient 话题切换 |
| context / hook | `before_turn` 单块输出 + `hook_context` 幂等缓存 + OpenCode 插件注入 |
| mcp | stdio 工具 schema、去重、`created/updated`、query 生效 |
| session_log | 已完成轮次筛选、幂等归档、日期分文件、原始会话检索、插件透传归档 |
| knowledge / unified / pipeline | 导入搜索、跨池多样性、流水线睡眠 |

## 文档

| 文档 | 内容 |
|------|------|
| `docs/ROADMAP-v2.md` | 项目规划 + 4 阶段路线图 |
| `docs/ADDR-*.md` | 架构决策记录 |
| `AGENTS.md` | AI Agent 使用规范（结构、集成、测试纪律） |
