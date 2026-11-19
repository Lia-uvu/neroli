# 运维 · Search（检索）

> 模块文件：`src/retrieval.py`（view-first 统一门面 + CLI）。库函数第一个视角参数必填 `view: policy.View`；仅 CLI `--card` 在非 `--readonly`（且非 `RECALL_NO_LOG=1`）时向 `card_access` 记取用日志。
> 模块全貌见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 命令

```sh
# 必须提供 --viewer（支持单房、多房逗号分隔、'*'）或设置 NEROLI_VIEWER
# 默认关键词搜
python3 src/retrieval.py --viewer den 关键词

# 混合 / 语义模式 + 仅看某些房间结果（不扩权）+ 统一 card_nodes 最小轨迹
python3 src/retrieval.py --viewer den 关键词 --mode auto --rooms den loft --branch --expand 3

# 顶层社区（按 view 过滤统计，0 卡社区自动隐藏）
python3 src/retrieval.py --viewer "*" --top

# 展开某社区的卡片时间线
python3 src/retrieval.py --viewer den --cluster CL_ID

# 展开完整卡片 + 原文节点（--raw / --turns 别名；可配 --raw-context N）
python3 src/retrieval.py --viewer den --card CARD_ID --raw --raw-context 2

# 时间范围 / 最近 N 小时 / 冷卡漫游（支持确定性 --seed）
python3 src/retrieval.py --viewer den --time 2026-06-01 2026-06-24
python3 src/retrieval.py --viewer den --hours 24 --limit 20
python3 src/retrieval.py --viewer den --wander 3 --seed 42
```

## Read-only MCP

```sh
bin/neroli-mcp.py --db /absolute/path/fragments.db
```

供 Codex、Porch 等 runtime 使用的无业务 SQL 薄壳（SQLite `mode=ro` + `PRAGMA query_only=ON`，启动加载一次 `Config`）：

- **统一 `viewer: str | list[str]`**：六把工具全部支持单房、房间数组、`","` 分隔或 `"*"`；可选 `rooms` 仅收窄返回结果，绝不越权。
- **`neroli_recall`**：按同一 `view` 并列检索 Card 与 canonical History，可选 `mode`（`keyword` / `semantic` / `auto`）、`rooms` 与 `with_trajectory: bool`；已废除 `history_room`（过渡期传了会忽略并在 `notes` 提示）。
- **`neroli_search`**：检索可见事件卡，支持 `mode`、`rooms`、`with_trajectory` 与有界 `expand`。
- **`neroli_card`**：读取单卡；`include_raw: bool`（保留 `include_turns` 别名）+ `raw_context_turns` 按 R2 返回 `card_nodes` 原文节点；跨房时返回 `raw: null`、`raw_unavailable` 与切视角提示。
- **`neroli_session_context`**：调 `retrieval.card_siblings`（R1），返回同对话/树下可见兄弟卡的 `around` / `before`。
- **`neroli_wander` / `neroli_recent`**：支持 `seed`（`wander`）与 `hours` / `rooms`（`recent`）。
- **切视角温和提示（`notes`）**：当 `view` 含未注册房名、`neroli_recall` 未覆盖全部已注册房间，或 `neroli_card(include_raw=true)` 落在他房时，在返回 `notes` 中直接提示切换 `viewer` 或使用 `"*"`。

MCP 保持纯只读，不写 `card_access`；同时返回 `structuredContent` 与 JSON text；非法时间格式或未知参数直接返回结构化工具错误。协议与 schema 快照见 `tests/search/test_mcp_server.py`。

## 本机 History 正文搜索

Porch GUI 或历史浏览可通过 `cli.py history`（或兼容 flag `--search-history` / `--list-history-contexts` / `--render-history`，GUI 默认 `View.ALL`）查询：

```sh
python3 bin/cli.py history search --db /absolute/path/fragments.db --viewer den "关键词" --limit 20
python3 bin/cli.py --db /absolute/path/fragments.db --search-history --history-query "关键词" --history-limit 20 --history-offset 0
```

`src/history.py` 经 `policy.where(view, Field.HISTORY)` 严格按 R2 过滤 `conversation_nodes` 与 `conversation_observations`，并通过 `conversation_nodes_parent_idx` + 递归 CTE 攀爬命中节点祖先，不再把整张节点表拉进 Python 内存。

## 一次调用拿全（agent 用户的回合经济）

- `关键词 --expand N`：搜完自动展开前 N 条命中全文（非 `--readonly` 计一笔 `card_access`）。
- `关键词 --branch --expand N`：统一按 `card_nodes` 把命中卡连回 `conversation_nodes` 根，取命中最多的一棵树并在单条递归 CTE 中归并最小 root-to-hit 子树（对 `porch`、`claude-code`、`phone` 与已回填 `legacy` 全来源一律平等生效；无 `card_nodes` 的极早期老卡返回空轨迹）。
- `--wander N --expand N`：列出冷卡后自动展开前 N 张全文；加 `--seed` 可复现抽样。
- `--card ID --around` / `--before N|all [--expand M]`：按叙事顺序看同对话 R1 可见兄弟卡（含跨房 shared 兄弟卡）。
- `关键词 --mode semantic`（兼容 `--sem`）与 `--mode auto`：卡片向量读 `.emb_cache`，query 向量走 `settings.embedding`。隐私走 `Field.FULL_VECTOR`（同房全文向量，跨房仅 headline+share 向量，由 `scripts/backfill_share_vecs.py` 预热）。

## 匹配语义（2026-07-15 起）

多词查询两遍走：先用显式 `AND` 要求全部主词命中（精确），不满 limit 再按任一词命中补位。
显式 `AND` 避免普通词后接 jieba 生成的括号 `OR` 扩展时触发 FTS5 语法错误。MCP 另在
`OperationalError` 时做有界逐词降级。MCP 总会返回 `query_terms`、各路径的 `match_counts`、
`search_mode` 与 `warning`：正常精确命中为 `exact_and`；OR/tag 确实补入结果时分别标为
`or_fallback` / `tag_fallback` / `or_and_tag_fallback` 并警告它们未必满足全部查询词；SQL
降级则标为 `term_fallback`。查询侧分词经
`db._jieba_query_exprs` 做子词展开对齐索引（lcut 把「生日礼物」切成整词时，同时接受
「生日」＋「礼物」子词组合命中），纯标点词条丢弃。每条 FTS 命中带 `snippet()` 上下文片段
（`CardRef.why`，CLI 里显示为 `⌙` 行）；tag 命中标明命中的 tag。jieba 初始化日志已静音
（`db.py` 里 `setLogLevel`）。

## 隐私边界

关键词检索按 `policy.where` 两条路由合并：`{headline share}` 覆盖全部 `Field.CARD_ROW` 可见卡；`{private}` 只对 `Field.PRIVATE`（本房）卡参与匹配；tags 走 `card_tags` 子串匹配并排在 FTS 后。`private` 与 `--raw` 原文节点仅 `Field.RAW_NODES`（同房视角）开放。详见 [schema.md](../../schema.md) 的 `cards_fts` 与 `card_nodes`。

已知边界（既有设计，非 bug）：tags 可能由 private 内容生成，而 tags 属 `PUBLIC` 级别——跨房间关键词可经 tag 命中一张跨房可见卡的 headline。

`neroli_recall` 与 `neroli_search` / `neroli_card` 共享同一套 `policy.py` 规则：`Field.HISTORY` 属于 `ROOM` 级别，不会再通过 `history_room` 越房检索；当调用者需要查看其他房间原文时，显式把 `viewer` 设为对应房间或 `"*"`（并会在结果 `notes` 中提示）。
