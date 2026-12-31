# Sisyphus — Self-Evolving AI Agent

Sisyphus is a self-evolving AI agent that gets smarter over time.
It starts with persistent memory and grows toward skill generation,
cross-session learning, and autonomous improvement.

**Origin**: Evolved from opencode's Sisyphus orchestrator, inspired by
OpenClaw (multi-channel gateway + plugin architecture) and Hermes Agent
(self-improving learning loop + memory system).

## Project Structure

```
sisyphus/
├── AGENTS.md              ← This file: project guide for AI agents
├── README.md              ← 架构、MCP 工具、存储说明
├── pyproject.toml
├── integrations/
│   └── opencode-plugin/   ← OpenCode V2 本地插件（零依赖 .mjs），自动注入 <sisyphus_context>
├── src/sisyphus/
│   ├── memory/            ← 记忆核心：store / retrieval / context / trigger / tokenize / cli / moc ...
│   ├── server/
│   │   ├── mcp.py         ← MCP stdio server（15 个工具）
│   │   └── hook_context.py← 插件后端：stdin JSON → stdout 单行 JSON 上下文块
│   ├── agent/hooks.py     ← 旧版个人池钩子（~/.omo/personal，非默认）
│   ├── cli/               ← tree_cmd 等辅助 CLI
│   └── pipeline/          ← 离线睡眠巩固
├── tests/                 ← pytest 回归测试（540 passed）
└── docs/                  ← ADR、调研、规划（含 3 个未跟踪 HTML，勿提交）
```

## Development Principles

1. **TDD**: Red → Green → Refactor. Tests first, always.
2. **Small steps**: One capability per iteration.
3. **Simple over smart**: Files over databases, deterministic stdlib retrieval by default.
4. **Public repo**: Code in GitHub, data in `~/.omo/` (gitignored).
5. **Small commits**: Each logical step gets its own commit. No bulk commits spanning unrelated changes.
6. **Test data preserved**: Growth test results, benchmark runs, and gate reports go into `docs/` as dated reports (MD + HTML). Do not touch the 3 untracked HTML files (`docs/BUILD-PLAN.html`, `docs/KNOWLEDGE-PLAN.html`, `docs/NEXUS-QUICKSTART.html`) unless asked.
7. **Per-step verification**: After every commit, re-run `python3 -m pytest -q` (from `sisyphus/`) and ensure passed count never drops. Results recorded in commit message.

## Commit Convention

```
<type>: <description>

<optional details, test results, benchmark numbers>
```

Types: `feat`, `fix`, `refactor`, `test`, `docs`, `verify`

Each commit must leave the tree in a working state (all tests green).
Gate results (e.g. `P3: 83% @1 PASS`) must be documented in a follow-up `verify` commit if not included in the feature commit.

## Memory Architecture (actual, 2026-12)

```
~/.omo/memory/                 ← 真实记忆库（由 SISYPHUS_MEMORY_DIR 覆盖）
├── mem_*.md                   ← RAW 记忆（YAML frontmatter + 正文）
├── ref_*.md                   ← Refined 反思/提炼记忆
├── INDEX.md                   ← 扁平索引（store 自动重建）
├── MOC.md                     ← 主题分组索引（MocGenerator 生成；store.list 不解析它）
├── operations.jsonl           ← 内容变更日志（仅 create/update/delete，recall 不写）
└── cache/turn_state.json      ← 插件 hook 状态：按 session 存 turn/backoff/上次上下文块

~/.omo/sessions/               ← 原始会话归档（每日 YYYY-MM-DD.md + .archive-state.json 幂等状态）
- 插件每次 context hook 把精简消息传给 hook_context → 已完成轮次（idle / 下一条用户消息 / finish=stop）幂等归档。
- 只归档 user+assistant 的可见文本（不含 reasoning/tool/synthetic）；`.archive-state.json` 按 session+消息 id 去重，上限 5000 条。
- 检索：MCP `search_sessions(query, limit, days)` 或 `python3 -m sisyphus.memory.session_log search <query>`（留空返回最近轮次）。
```

- 检索默认走确定性词法路径（零第三方依赖）：`tokenize.py` 保留连字符标识符与点分版本号（如 `dsh-opencode-bridge`、`v2.6.6`），中文 bigram，无 `jieba`/`torch` 依赖。
- `require_match=True`（MCP/CLI/自动注入使用）在全量 raw+refined 中做关键词过滤后用 BM25（真实词频 + 标题/标签加权）排序，零重叠返回空，不为未返回条目写 recall 统计。
- `record_recall` 只更新 `recall_count`/`last_recalled_at`，不碰 `updated_at`、INDEX 或 `operations.jsonl`。
- 自动注入路径：OpenCode V2 `plugins` → `integrations/opencode-plugin/index.mjs`（`ctx.session.hook("context")`，按 `(sessionID, 用户消息 id, 消息签名)` 在 JS 内存缓存 Promise；签名含新消息时重新调用以触发归档）→ `python3 -m sisyphus.server.hook_context`。同一条用户消息的工具续跑复用缓存块，不重复起子进程。

## OpenCode 集成（已配置并实测）

- MCP 配置在 `~/.config/opencode/opencode.json` 的 `mcp.servers.sisyphus`：`type: "local"`，`command` 为绝对路径数组，环境变量键名 `environment`，`protocol: "legacy"`（2024-11-05 握手），`SISYPHUS_MEMORY_DIR=/Users/landon/.omo/memory`。
- 本地插件配置在同文件顶层 `plugins: [{package: "<本仓库>/integrations/opencode-plugin", options: {pythonBin, pythonPath, memoryDir, timeoutMs}}]`。`package` 必须是目录；插件默认导出 `{id, async setup(ctx)}`，不依赖 `@opencode/plugin`。
- 关键版本差异：OpenCode v2.6.6 的 `context` hook 里 `event.messages` 元素为 `{id, role: "user", content: [{type: "text", text: "..."}]}`，兼容 `{type: "user", text}` 写法；注入用 `event.system.push({type: "text", text})`。
- 旧字段 `plugin`（单数）与 `~/.config/opencode/mcp.json` 属 V1，V2 不读后者但仍处理前者；不要用 `src/sisyphus/agent/hooks.py` 做默认自动钩子（它指向 `~/.omo/personal` 旧池）。

## DeepSeek Harness（DSH）集成（已配置并实测）

- DSH 0.2.2-rc.2 桌面版自带 `@deepseek-ai/dsh-mcp-client`（在 app.asar 内，无需另装）。
- 配置：`~/.dsh/profiles/desktop/cordis.patch.yml` 追加 `insert` 条目 `id: mcp-sisyphus`，`name: '@deepseek-ai/dsh-mcp-client'`，`config.serverName: sisyphus`，`transport: stdio`，`command` 用绝对路径 Python，`args: [-m, sisyphus.server.mcp]`，`env` 带 `PYTHONPATH` 与 `SISYPHUS_MEMORY_DIR`，`cwd: !!js process.cwd()`。
- 生效方式：写入 patch 后 DSH 桌面版热重载并启动 MCP 子进程；旧会话需新建会话才能看到工具，无需重启 Host。
- 工具以 `mcp__sisyphus__<tool>` 暴露（15 个）。DSH 无 OpenCode 式 `context` 自动注入，但 mcp-client 会把 server `initialize.instructions` 加入系统提示词，靠其引导模型主动调 `search_memory` / `get_context` / `search_sessions` / `write_memory`。
- desktop profile 由 Electron 应用独占，CLI 不能 `--profile desktop`；验证 patch 语法用 `--profile web --patch <file> --dump-config`。

## 人类可读仪表盘（Web）

- 「系统效果」评分卡（`/api/overview` 的 `effect`）：找得到 25% · 答得对 35% · 不乱说 20% · 换个说法 20% 的加权 0-100；自动学习/纠错未计入并标未验证。

- `python3 -m sisyphus.server.webapp --port 8765` → `http://127.0.0.1:8765/`（零依赖 stdlib HTTP 服务，只绑定 127.0.0.1）。
- 页面：概览（记忆/归档/候选/快照/评测）、记忆搜索与详情、候选审核（通过写入/拒绝）、原始会话搜索、评测结果。
- 写操作（候选通过/替换冲突）需要服务进程对 `~/.omo` 有写权限；在只读沙箱里启动会 PermissionError（handler 已改为返回 JSON 500，不再让浏览器报 Failed to fetch）。
- MCP（stdio）面向模型，Web 页面面向人，两者读写同一批 `~/.omo/` 文件。

## 自动学习 / 候选层

- `python3 -m sisyphus.memory.session_log backfill-opencode` 把 opencode.db 的历史会话回填到 `~/.omo/sessions`（幂等，2026-12-31 已回填 44 个 root 会话 / 2021 轮）；默认跳过临时测试目录（`--include-temp` 可包含）。
- `python3 -m sisyphus.memory.session_log backfill-dsh` 把 DSH 桌面会话（`~/.dsh/sessions/*/*/session.v4.jsonl.zstd`，Python 3.14 `compression.zstd` 解码）回填到同一归档；2026-12-31 已回填 9 个会话 / 100 轮，只保留 user/assistant 可见文本。
- `python3 -m sisyphus.memory.candidates extract --limit N [--since DATE] [--incremental] [--no-verify]` 用离线 LLM 从归档轮次抽取候选到 `~/.omo/candidates/candidates.jsonl`；默认只生成 `pending`，加 `--apply` 才会把通过验证门的候选写入 MemoryStore；`--incremental` 按 `extract-state.json` 跳过已处理轮次。
- 二次校验（默认开启）：引文未逐字命中原文时，再让 LLM 以 strict verifier 身份从原轮次里找逐字引文；找到才转为 pending（verified 计数），找不到/不支持则保持 rejected。`--no-verify` 可关闭。
- 2026-12-31 二次校验真实 12 轮：2 条候选被 verifier 救回为 pending（逐字引文：dsh-model-smart-switch 错误码、OpenCode Bridge 免费额度按公网 IP），1 条 rejected；候选库 24 条（3 promoted / 5 pending / 16 rejected）。
- 端到端评测（2026-12-31 最终配置）：`--adaptive` 现为默认（聚合/比较/偏好类问题自动用 top_k=10 + 12k 上下文，其余 5/6000），回答 prompt 保持保守原版（不鼓励算术/合并，避免弃答下降）。实测 60 fact：68.3%（原 63.3%）；30 弃答：96.7%（原 100%，1 题因上下文里有相关但角色不同的信息被误答）；效果分 78.3。`--no-adaptive` 可关闭自适应。
- `python3 -m sisyphus.memory.auto_learn [--limit N] [--sleep 2] [--apply]`：一次性流水线（回填 OpenCode+DSH 新会话 → 增量抽取 → 可选晋升）。
- 已安装 launchd `com.landon.sisyphus-autolearn`：每 1800 秒运行 `scripts/auto_learn.sh --limit 12 --sleep 5`（不自动 --apply，只排队候选），日志 `~/.omo/logs/auto_learn.log`；LLM 配置在 `~/.omo/llm.json`（600 权限）。
- 2026-12-31 真实 13 轮抽取审计：4 pending / 7 rejected（模型引文常被拼接/改写，被逐字引文门拒绝；另会把进度报告/计划当候选，已加 progress/plan 拒绝模式）；冲突演练后 3 个 pending 变 conflict、1 个计划候选被拒，0 自动入库。
- 回归门禁：`python3 evals/gate.py` 按 `evals/gates.json` 的下限检查所有评测结果（当前 9 项 PASS）；仪表盘效果面板显示 PASS/FAIL。
- 候选审核：冲突候选可在仪表盘选「替换冲突记忆」→ 新记忆写入并 `supersede` 旧记忆；也可拒绝/仍要新增。
- 验证门：逐字引文必须出现在原轮次；拒绝 PID/进度等易变状态与“不确定/猜测”等措辞；与已有记忆高度重叠的候选标 `conflict`（不自动覆盖）。候选层只读审计，不参与检索。
- 已实装生命周期（schema v2）：Memory 新增 valid_from/valid_to/supersedes/superseded_by/confidence/last_verified_at/ttl_days；`MemoryStore.supersede(old,new)` 保留历史并让旧记忆退出检索；`expire()` 把 TTL 过期记忆标 stale；`python3 -m sisyphus.memory.lifecycle snapshot|list|restore|expire` 提供快照/回滚。

## 测试

```
cd /Users/landon/PycharmProjects/workspace/sisyphus
python3 -m pytest -q          # 当前 540 passed
```

- 测试通过 `SISYPHUS_MEMORY_DIR`（`tests/conftest.py` autouse fixture）隔离到临时目录，绝不读写真实 `~/.omo/memory`。
- 运行 MCP / hook 必须用 `/Library/Frameworks/Python.framework/Versions/3.14/bin/python3`（系统 `/usr/bin/python3` 缺 `pyyaml`）。
- 写入记忆遵守：只写已验证内容；长效 `lesson`/`pattern`/`decision` 与临时状态（PID、进度）分离；写前先检索去重；同名同类型 `write_memory` 默认返回已有条目，仅 `update_existing=True` 覆盖。

## Evolution Roadmap

- v0.1 — File store + INDEX + CRUD ← 已完成
- v0.2 — LLM-powered recall（可选，当前默认确定性词法检索）
- v0.3 — Background extraction agent（自动沉淀默认关闭，避免写入未验证内容）
- v0.4 — Frozen snapshot → system prompt injection ← OpenCode 插件已实现
- v0.5 — Lightweight semantic search（可选，无 numpy/torch 时不可用）
- v0.6 — Skill auto-generation from patterns
