# Neroli 未来计划（Roadmap）

> 本文只记录**尚未实现**的后续计划与设计草案。当前正在运行的系统设计见 [ARCHITECTURE.md](../ARCHITECTURE.md)，支撑部分方案的过往实测见 [DESIGN-HISTORY/experiments-and-audits.md](../DESIGN-HISTORY/experiments-and-audits.md)。

## 1. 收尾 Phase 2：清理遗留 Turns 过渡表

原生对话树切换的前两步已经跑稳：`source_cursors`、`change_watermarks('nodes')` 与 `conversation_nodes_fts` 已在 v18 落地；`src/tree_cards.py` 与 `bin/watch-cards.sh` 也已直接基于 `conversation_nodes` 维持增量出卡。

最后一步是在观察期结束并留好备份后，新增一次 schema 迁移移除 `turns`、`messages`、`session_forks` 等过渡表与触发器，同时删净兼容双写代码，让 `conversation_nodes` 成为唯一的原文层。

## 2. 事件树压缩：面向完结长线的浓缩元卡

目前的卡片规模下，每晚全库重跑 Leiden 聚类和 `card_salience` 的开销还很轻。等往后卡片量继续增长，真出现聚类变慢、大簇过胖或夜间窗口吃紧时，再引入针对**已完结闭环事件**的浓缩元卡，同时保留底层的原子事件卡。

挑选压缩对象时同时看时间热度与内部结构：叶簇最新卡距今足够久（例如 45–60 天无新卡追加），且 `card_access` 显示近期无人频繁翻阅。

同时簇内卡片数量适中、语义紧凑，并具备清晰的叙事骨架——结合 `card_salience` 或留一法后向因果增益（见 [实验记录](../DESIGN-HISTORY/experiments-and-audits.md)），只压有前因后果的闭环事件，避开松散的日常碎事簇。

存储上只需做很轻的扩展：在 `cards` 表增加 `kind` 字段区分普通原子卡（`atomic`）与浓缩元卡（`consolidated`），再配一张 `card_consolidation(summary_card_id, source_card_id)` 映射表。浓缩卡以叶内关键节点和全部子卡为原料，继续按所属房间的 `persona` 生成并重算标签与向量。

一旦浓缩完成，原卡退出每晚 `graph.py` 的 Leiden 构图，改由浓缩元卡代表整段往事参与聚类，以后旧事重提时新卡依然会聚在它旁边。与此同时，`cards_fts` 和 `card_tags` 照常保留所有归档原卡，保证人名、型号这类细碎字眼不会搜漏，命中原卡时既能带出浓缩脉络，也能随时下钻回原卡明细。

## 3. 持续打磨的体验项

`midlayer`（夜间全景树快照与图钉板配合重写 `digest.md`）以及 `recall` 的混合检索排序目前都已跑通日常闭环，后续主要跟着实际使用里的体感做小步调优，暂不预设大改。
