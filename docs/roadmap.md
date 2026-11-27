# Neroli 未来计划（Roadmap）

> 本文只记录**尚未实现**的后续计划与设计草案。当前正在运行的系统设计见 [ARCHITECTURE.md](../ARCHITECTURE.md)，过往实验记录见 [DESIGN-HISTORY/experiments-and-audits.md](../DESIGN-HISTORY/experiments-and-audits.md)。

---

## 1. Phase 2：对话树成为唯一原文层（Step 1 & 2 已落地，待 Step 3 清旧表）

`conversation_nodes` 已成为原生出卡与历史检索的唯一主源。三步进度如下：

1. **Schema 迁移（已完成 — v18）**
   - `DROP TABLE source_sessions` 与遗留 `card_turn_remap_audit`。
   - 新增 `source_cursors(adapter, room, locator, mtime, size, updated_at)` 与 `card_nodes_node_idx`。
   - 新增 `change_watermarks('nodes')` 触发器与 `conversation_nodes_fts`（FTS5 + jieba），取代 `history_search` 的整表扫描。
2. **原生对话树出卡（已完成）**
   - `src/tree_cards.py` 直接在 `conversation_nodes` 上拆解确定性分支、配对轮次并用 `card_nodes` 判断未覆盖尾轮，保持“冻结旧卡 + 可变尾卡重喂覆盖”与分叉上下文复用；
   - `ingest_conversation_tree` 默认 `project_cards=False`，`bin/watch-cards.sh` 轮询 `change_watermarks('nodes')`。
3. **清理过渡表与双写代码（待约一周观察后实施）**
   - 稳定运行约一周并留存备份后，经 v19 迁移移除 `turns`、`messages`、`session_forks`、`conversation_card_branches`、`conversation_node_branches` 及其触发器，同步删掉 legacy loader 与双写逻辑。

---

## 2. 事件树压缩（应对未来卡片规模膨胀）

当前卡片规模下，每晚全树重聚和 `card_salience` 重跑开销完全可控。当库内卡片继续增长，出现聚类变慢、大簇过胖或夜间窗口紧张时，再引入面向**已完结闭环事件**的浓缩元卡，不直接破坏原子卡片层：

1. **压缩触发条件（只压高内聚的完结事件）**
   - **时间与阅读热度保活**：叶簇最新卡距今超过一定天数（例如 45–60 天）无新卡追加；若 `card_access` 显示近期仍在频繁翻阅，则延后折叠。
   - **结构与骨架门槛**：叶簇卡数适中（如 4–15 张）、内部平均 embedding 余弦高，且具备明确叙事骨架（结合 `card_salience` 的 `is_key` 或 LOO 因果增益实验结论，过滤掉彼此独立的松散日常水簇，详见 [实验记录](../DESIGN-HISTORY/experiments-and-audits.md)）。
2. **最轻 Schema 预留**
   - `cards` 增加 `kind TEXT NOT NULL DEFAULT 'atomic'`（浓缩元卡标为 `consolidated`）。
   - 新增映射表 `card_consolidation(summary_card_id, source_card_id)`（联合主键 + 外键级联）。
3. **生成与回树策略**
   - 按叶内 `salience` 排序的关键节点与全部子卡内容为原料，沿用同一房间 `persona` 生成 1 张 `consolidated` 元卡并重算 `tags` 与 `embedding`。
   - **退出 Leiden 构图，保留 FTS 明细检索**：
     - `graph.py` 建图时跳过已归档原卡，改为只让浓缩元卡参与每晚 Leiden 聚类；未来旧事件重新活跃时，新卡会在实体近邻下自然聚在浓缩元卡旁边；
     - `cards_fts` 与 `card_tags` 保留所有归档原卡，避免人名/型号等细节搜漏；检索命中归档原卡时经 `card_consolidation` 带出所属浓缩卡，也支持从浓缩卡下钻展开原卡。

---

## 3. 待迭代模块

- **Midlayer（`digest.md`）**：当前为多尺度海马体全景树白纸重写方案，后续会根据实际使用体验继续调整形态。
- **Recall 检索体验**：后续按实际查询体验持续微调。
