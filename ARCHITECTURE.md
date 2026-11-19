# Neroli 架构

## 模块地图

**接口契约 = SQLite schema。** 模块之间不互相 import，只通过数据库表读写交换数据；
顶层编排层（`cli` / `pipeline`）负责把模块串起来。任一模块可被替换或停用，
其余照常运作（cards 是核心数据，不可省略，但实现可换）。

### 分层

| 层 | 文件 | 职责 |
|----|------|------|
| 叶子工具 | `config.py` `memory_types.py` `model.py` `timefmt.py` | 无本地依赖，谁都能 import |
| 存储 | `db.py` | 纯 SQLite：连接、ingest 写入、卡增删查、FTS、审计、fork |
| 模块 | 见下表 | 各自只读写自己负责的表 |
| 编排 | `cli.py` `pipeline.py` | 解析命令 / 串联模块 |

### 七个模块

| 模块 | 文件 | 读 | 写 | 需要模型 | 运维 |
|------|------|----|----|---------|------|
| **Ingest** | `loaders.py` (+`memory_types.py`) | 外部对话文件 | `source_sessions` `messages` `turns` `conversation_nodes` `conversation_observations` + Card branch projection | 否 | [ops/ingest](skills/ops/ingest.md) |
| **Card Gen** | `gen_cards.py` (+`model.py`) | `turns` `messages` | `cards` `card_tags` `card_raw` `cards_fts` `*_runs/calls` | 是 | [ops/card-gen](skills/ops/card-gen.md) |
| **History** | `history.py` | `conversation_nodes` `conversation_observations` | source-neutral JSON read projection | 否 | [ops/ingest](skills/ops/ingest.md) |
| **Index** | `graph.py` `community.py` `embedding.py` `cooccur.py` `entity_resolve.py` | `cards` `card_tags` | `clusters` `cluster_members` `entities` `tag_entity_map` | embedding 必需走 API；实体判定 LLM judge 可选（失败软降级） | [ops/index](skills/ops/index.md) |
| **Context** | `context.py` `tempo.py` | `cards` `turns` | `<room>/cards-last-24.md`（文件） | 否 | [ops/context](skills/ops/context.md) |
| **Search** | `retrieval.py` + `history.py` (+`mcp_server.py`) | 所有表（只读）；关键词可经 `card_nodes` / conversation Card branches 展开真实分支轨迹；home recall 并列返回 Card 与有界 History context/snippet | — | 否 | [ops/search](skills/ops/search.md) |
| **Midlayer** | `last24.py` `summarycheck.py` `treesnap.py` `curator.py` `submitcheck.py` | `clusters` `cluster_members` `cards` `card_tags` `tag_entity_map` `entities` | `<room>/summary-last-24.md` + `tree_snapshots` `tree_snapshot_members` `digests` `constants` + 房间文件 | last24/curator agent 是；treesnap 否 | [ops/midlayer](skills/ops/midlayer.md) |

### 数据流与白天触发设计

```text
外部对话 (Porch tree / Claude JSONL)
  → Ingest 写入 messages + turns（触发 SQLite change_watermarks.turns 递增）
  → watch-cards.sh 轮询水位，按 1 小时窗口攒批调用 --auto-cards
  → 整批候选 session 出卡落库 → 重建 Index + 刷新 <room>/cards-last-24.md
  → 批处理收尾处一次性拉起 last24 summarizer → 写入 <room>/summary-last-24.md
```

1. **原文入库与 `turns` 水位（零模型调用）**  
   不同来源通过 adapter 归一后写入 `messages` / `turns`（Tree adapter 先存 `conversation_nodes` 正本再投影已完成问答轮次；`conversation_observations` 仅作历史渲染游标，不写 `turns`）。SQLite trigger 只在 `turns` 实际增删改时递增 `change_watermarks.turns`，各来源的迁移双写与契约边界见 [ops/ingest](skills/ops/ingest.md) 与 [source adapter boundary](docs/source-adapter-boundary.md)。
2. **为什么是 1 小时攒批出卡（Card Gen）**  
   一旦库里多了新 `turns` 就应该出卡，但每多一条就调一次模型太贵，也会把正在进行的对话切碎。因此按 **1 小时窗口攒批处理**：
   - **攒批与冷却**：全局未处理轮数 ≥ `min_new_turns`（默认 5）且距上次出卡 ≥ `min_interval_minutes`（默认 60 分钟）时，按最近活跃排序一次处理最多 `max_sessions_per_trigger` 个 session。条件基于全局计数而非单 session，冷 session 里的少量新 turns 也能顺带被捞走。
   - **冷却期内保留待处理水位（不丢批）**：若新 `turns` 进来时仍在 1 小时冷却期内，或会话结束时末尾剩余不足 5 轮，`watch-cards.sh` **不推进水位文件**，等满 1 小时窗口后自动把攒下的一批统一出卡，不会因为用户聊完停手就卡死到下一次说话。
   - **首次噪声门槛**：无卡新 session 至少满 `min_first_session_turns`（默认 3 轮）才首次出卡，避免一两句空聊或误触消耗模型；已有卡的 session 不受此限制。
3. **为什么整批出完卡后统一拉起一次 `last24 summary`**  
   `summary-last-24.md` 盖在 `cards-last-24.md`（最近 24 小时卡片 headline 合集）之上。只要卡片有变更就应重写 summary，而上游出卡已经限制了 1 小时间隔，summary 自然跟着出卡的冷却节奏走，无需再单独维护一套计时器。同时，每到 1 小时批处理时卡片是一张接一张产出的——若每出一张卡都触发一次重写，会在短时间内连发多次请求；因此固定在**整批卡片全部生成、索引与 `cards-last-24.md` 刷新完毕后**，在收尾处一次性拉起 `last24` summarizer。

### 边界规则

- 模块只能依赖：**存储层**（`db`）、**叶子工具**（`config`/`timefmt`/`memory_types`/`model`）、**本模块内部文件**（如 Index 内 community→graph→embedding）。
- 模块**之间不互相 import**。要交换数据走数据库表。
- 只有**编排层**（`cli`/`pipeline`）可以 import 各模块来串联流程。
- 改动时守住这条线：新代码若让一个模块去 import 另一个模块，多半是逻辑放错了层。
- **卡可见性谓词**（room viewer 隐私规则）住在存储层 `db.card_visible_clause`，Search / Context /
  Midlayer 共用同一条——隐私规则今后只改这一处。
- `mcp_server.py` 是 Search 的只读 transport adapter：工具 schema 显式接受调用者声明的 viewer；
  可选启动参数只作兼容默认值。数据库以 `mode=ro` + `query_only` 打开，复用 `retrieval` 的关键词、
  Card detail、同房 raw turns、recent、wander 和 session around/before；不开放 semantic/model-backed
  search、history 整树或写接口。
- Midlayer 内部 `curator → treesnap` 属本模块内依赖（允许）。curator 导出到工作台的 `recall`
  wrapper 是独立入口脚本、在工作台里 import Search 门面（`retrieval`），属工具面而非模块跨 import。

### 测试地图

测试跟随其拥有的模块；`contracts/` 只验证 Neroli 自己的公开数据库边界，不引用具体
source adapter 的实现或私人目录。

```text
tests/
├── ingest/       loader 与增量摄入
├── card_gen/     出卡解析、失败安全与 session eligibility
├── index/        图索引与实体解析
├── search/       检索、可见性、相邻卡与 read-only MCP transport
├── midlayer/     last24、tree snapshot、curator 与 submission gate
├── runtime/      lock、model runner 与叶子工具
└── contracts/    来源独立、tree/observation、turns 水位与跨模块 smoke contract
```

完整测试：

```sh
python3 -m unittest discover -s tests -v
```

---

设计原理、架构决策、废弃方案的详细讲解文档整理中，尚未随仓库发布。

运维速查 → Markdown（按模块拆分，查啥读啥）：

- **[skills/ops/SKILL.md](skills/ops/SKILL.md)** — 运维 Skill：按模块导航 + 「改哪里」表
- **[skills/ops/](skills/ops/)** — 各模块运维 Skill：ingest / card-gen / index / context / search / common
- **[schema.md](schema.md)** — SQLite v15 表结构（conversation tree + observations + overlapping Card membership + Card source provenance + phone 来源纠正 + 兼容与派生层）
