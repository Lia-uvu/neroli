# Neroli 架构

## 模块地图

**接口契约 = SQLite schema + 唯一策略层 `policy.py`。** 模块之间不互相 import，只通过数据库表交换数据；
顶层编排层（`cli` / `pipeline`）负责把模块串起来。任一模块可被替换或停用，
其余照常运作（`cards` 是核心记忆数据，不可省略，但实现可换）。

### 分层

| 层 | 文件 | 职责 |
|----|------|------|
| 叶子工具 | `outputs/__init__.py` `config.py` `policy.py` `memory_types.py` `model.py` `timefmt.py` `workbench.py` | 无业务模块依赖，只管拓扑配置、唯一权限判定、模型接口与只读工作台封装 |
| 存储 | `db.py` | 纯 SQLite：连接、ingest 写入、卡增删查、FTS、审计、`card_nodes` 绑定 |
| 模块 | 见下表 | 各自只读写自己负责的表，所有可见性统一经过 `policy` |
| 编排 | `cli.py` `pipeline.py` | 解析子命令与兼容参数 / 串联各模块 |

### 七个模块

| 模块 | 文件 | 读 | 写 | 需要模型 | 运维 |
|------|------|----|----|---------|------|
| **Ingest** | `loaders.py` + `claude_code_adapter.py` + `claude_ai_adapter.py` | 外部对话文件 / Porch tree JSON | `messages` `turns` `conversation_nodes` `conversation_observations` + tree Card 投影 | 否 | [ops/ingest](skills/ops/ingest.md) |
| **Card Gen** | `gen_cards.py` (+`model.py`) | `turns` `messages` `conversation_nodes` | `cards` `card_tags` `card_raw` `cards_fts` `card_nodes` `*_runs/calls` | 是 | [ops/card-gen](skills/ops/card-gen.md) |
| **History** | `history.py` | `conversation_nodes` `conversation_observations` | source-neutral 视角过滤 JSON 投影 | 否 | [ops/ingest](skills/ops/ingest.md) |
| **Index** | `graph.py` `community.py` `embedding.py` `cooccur.py` `entity_resolve.py` | `cards` `card_tags` | `clusters` `cluster_members` `entities` `tag_entity_map` | embedding 需 API/Ollama；实体裁判 LLM judge 可选（软降级） | [ops/index](skills/ops/index.md) |
| **Context** | `context.py` `tempo.py` | `cards` `turns` | `<room.dir>/cards-last-24.md`（文件） | 否 | [ops/context](skills/ops/context.md) |
| **Search** | `retrieval.py` (+`mcp_server.py`) | 所有表（只读）；按 `View` + `card_nodes` 统一检索全来源池、展开原文节点与最小树轨迹 | CLI `--card` 非 `--readonly` 时写 `card_access`；库函数与 MCP 纯只读 | keyword 否；semantic/auto 需 query embedding | [ops/search](skills/ops/search.md) |
| **Midlayer** | `last24.py` `summarycheck.py` `treesnap.py` `curator.py` `submitcheck.py` | `clusters` `cluster_members` `cards` `card_tags` `tag_entity_map` `entities` | `<room.dir>/summary-last-24.md` `digest.md` `constants.md` + `tree_snapshots` `tree_snapshot_members` `digests` `constants` | last24/curator agent 是；treesnap 否 | [ops/midlayer](skills/ops/midlayer.md) |

### 数据流与白天触发设计

```text
外部对话 (Porch tree / Claude JSONL / Claude.ai archive)
  → Ingest 写入 conversation_nodes / observations + messages / turns（触发 change_watermarks.turns）
  → watch-cards.sh 轮询水位，按 1 小时窗口攒批调用 cli.py cards --auto（兼容 --auto-cards）
  → 整批候选出卡并强制绑定 card_nodes → 重建 Index + 按 outputs.cards_last24 刷新 cards-last-24.md
  → 批处理收尾处按 outputs.last24_summary 一次性触发 summary-last-24.md
```

1. **配置拓扑与零副作用启动（`config.py` + `outputs/`）**
   `config/rooms.json` 是房间与来源授权的唯一事实源（`rooms` 配 `dir` / `persona` / `outputs`，`sources` 配 `adapter` / `rooms` / `path` / `watch` / `cards`）；`config/settings.json` 只放全局调参、不存房间名。`config.load()` 纯函数读盘并校验，不设模块级缓存或 import 期副作用。
2. **统一权限层（`policy.py`）**
   所有可读权限与跨房隔离统一收口到 `policy.py` 的 `View` 与 `Field → Level → Rule`（Python + SQL 双实现）：`CARD_ROW` / `card_siblings` 走 R1（归属房或跨房 `share` 非空），`PRIVATE` / `RAW_NODES` / `HISTORY` / `FULL_VECTOR` / `PRIVATE_CONSTANT` 走 R2（仅 `view.includes(room)`）。其余模块一律通过 `policy.allows` / `policy.where` / `policy.redact` 判定，禁止散落手写可见性 SQL。
3. **白天 1 小时攒批出卡与失败安全（Card Gen）**
   一旦库里多了新 `turns` 就应该出卡，但为控制模型调用成本、避免把正在进行的对话切碎，按 **1 小时窗口攒批处理**：全局未处理轮数 ≥ `min_new_turns`（默认 5）且距上次尝试 ≥ `min_interval_minutes`（默认 60 分钟）时，一次处理最多 `max_sessions_per_trigger` 个 session；冷却期内或末尾不足门槛时，`watch-cards.sh` 保留旧水位不推进，待冷却/静置期满统一出卡并收尾。每次物理调用独立审计提交，空输出或解析失败绝不删除旧尾卡。
4. **整批出完卡后统一拉起 `last24 summary` 与无 `view.db` 工作台（Midlayer）**
   `last24` 与 `curator` 严格按 `config.rooms_with(...)` 执行。工作台（`workbench.py`）**不再拷贝第二份 `view.db`**，只写入当次原始材料、`./submit` 门禁与 3 行只读 `./recall --db <main.db> --viewer <room> --readonly` 包装脚本；`curator` 直接查询主库 + `policy.where` 渲染 mainline paths，消除历史 cluster ID 错位。

### 边界规则

- **依赖方向**：模块只能依赖存储层（`db`）、叶子工具（`config`/`policy`/`outputs`/`workbench`/`timefmt`/`memory_types`/`model`）与本模块内部文件，模块之间不互相 import（唯一历史特例：`retrieval.history_search` 复用 `history.search_history_contexts`，`curator` 复用同属 Midlayer 的 `treesnap`）。只有编排层（`cli`/`pipeline`）串联模块。
- **统一来源池**：`retrieval.py`、`mcp_server.py` 与 `workbench.py` 禁止出现 `if source == ...` 分支。`porch`、`claude-code`、`phone` 与 `legacy` 全部通过 `card_nodes` 连回 `conversation_nodes`，共享 `search`（含可插拔 `RETRIEVERS`）、`card`（`include_raw` / `raw_context_turns`）、`card_siblings`、`trajectory`、`communities`、`wander` 与 `recent`。
- **`mcp_server.py` 薄壳**：启动时 `main()` 加载一次 `Config`（用于未知 viewer 与切视角提示），以 SQLite `mode=ro` + `PRAGMA query_only=ON` 只读打开总库，不写业务 SQL。所有工具统一接受 `viewer: str | list[str]`（含 `"*"`），`neroli_recall` 与卡片检索共享同一 `view`，不再提供绕过视角的 `history_room`。
- **Ingest 解耦**：`--ingest-only` 与 `cli.py ingest` 写入完成后退出，不再顺带执行 `reconcile_deleted_files`（删文件清理仅作显式 opt-in）。

### 测试地图

```text
tests/
├── ingest/       adapter、loader、增量扫描与老卡 card_nodes 回填
├── card_gen/     出卡解析、失败安全、session eligibility 与写卡不变量
├── index/        图索引与实体解析
├── search/       view-first 检索、trajectory/siblings/raw、与 read-only MCP schema 快照
├── midlayer/     last24、tree snapshot、curator、workbench、shared constants 与预算限制
├── runtime/      config fail-fast、policy 矩阵与 SQL lint、cli 子命令与兼容、timefmt
└── contracts/    unified pool 跨源契约、tree/observation 契约、turns 水位与 smoke contract
```

完整测试：

```sh
python3 -m unittest discover -s tests -v
```

---

运维速查 → Markdown（按模块拆分，查啥读啥）：

- **[skills/ops/SKILL.md](skills/ops/SKILL.md)** — 运维 Skill：按模块导航 + 「改哪里」表
- **[skills/ops/](skills/ops/)** — 各模块运维 Skill：ingest / card-gen / index / context / search / midlayer / common / incidents
- **[schema.md](schema.md)** — SQLite v15 表结构（conversation tree + observations + overlapping `card_nodes` + Card source provenance + 派生索引）
