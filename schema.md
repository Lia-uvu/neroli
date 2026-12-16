# Neroli SQLite Schema（v21）

> **精确列名、约束与索引以 [`config/schema.sql`](config/schema.sql) 为唯一正本。**
>
> **版本机制**：`PRAGMA user_version = 21`。`db.connect()` 与只读 MCP 均校验版本，不匹配时直接拒绝，不做运行时静默迁移；结构变更须新增 `migrations/NNN-*.sql` 手动执行，并同步更新 `config/schema.sql` 与本页。

## 表分层地图

| 层 | 表 | 持久性 | 用途说明 |
|---|---|---|---|
| **对话树原文** | `conversation_nodes`、`conversation_nodes_fts`、`conversation_observations`、`source_cursors`、`change_watermarks` | 不可变原文 + 游标/水位 | 森林结构（单 `parent_node_id`，不存 UI 分支状态）；`conversation_nodes_fts` 用 jieba 分词加速 `history_search`；`observations`（`cursor`、`archive-root`）仅用于历史渲染，不触发出卡或推进 `'nodes'` 水位；`source_cursors` 记录文件型 adapter 的 `(mtime, size)` |
| **Turns 投影（Phase 2 观察期过渡）** | `messages`、`turns`、`session_forks`、`conversation_card_branches`、`conversation_node_branches` | 观察期过渡表 | Phase 2 Step 2 已切至原生对话树出卡与 `'nodes'` 水位；旧表与 `'turns'` 水位暂时保留作观察期与历史纯 `turns` 兼容，Step 3 统一清理 |
| **事件卡本体** | `cards`、`card_nodes`、`card_tags`、`card_raw`、`cards_fts`、`card_access` | 持久记忆核心 | `cards` 存 `room`、`source`、`headline`、`share`、`private`；`card_nodes` 维护与 `conversation_nodes` 的多对多绑定（含 `card_nodes_node_idx`）；`cards_fts` 使用 jieba 分词；`card_access` 仅记录 CLI/MCP 显式打开热度 |
| **索引与显著度** | `entities`、`tag_entity_map`、`tag_resolve_state`、`clusters`、`cluster_members`、`card_salience` | 可重建派生层 | 全库统一建图与递归 Leiden（1 primary + 有限 secondary）；`tag_resolve_state` 记录已审未归并 `df=1` 标签水位；`card_salience` 按 `card_id` 存显著度对数优势比、`is_key` 与 `key_scope`（`'share' \| 'private'`），不绑定每晚重编的 `cluster_id` |
| **Midlayer 投影** | `tree_snapshots`、`tree_snapshot_members`、`digests`、`curator_pins`、`curator_pin_cards` | 房间投影/审计 | `digests` 存每夜产出的历史与新鲜度水位，不回喂下夜 prompt；`curator_pins` / `curator_pin_cards` 按房间隔离维护图钉锚点 |
| **运行审计** | `pipeline_runs`、`model_calls` | 审计账本 | 每次物理模型调用以 `*_attempt` / `*_attempt_error` 独立提交，失败不抹除已发生的调用记录 |

## 关键约束

1. **可见性规则收口在 `src/policy.py`**：`cards` 按 `Field.CARD_ROW`（归属房间或 `share` 非空）过滤；`private`、`conversation_nodes` 原文、`history` 与全文向量按 `Field.ROOM`（仅归属房间）过滤。
2. **新卡同步写 `card_nodes`**：写入事件卡时同时绑定回 `conversation_nodes`，保证所有来源共用统一的轨迹与原文下钻。
3. **只读面零写入**：`src/mcp_server.py` 与工作台 `./recall` 以 `mode=ro` + `PRAGMA query_only=ON` 打开数据库。
