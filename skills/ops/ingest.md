# 运维 · Ingest（原文入库）

> 模块：`src/loaders.py` + `src/claude_code_adapter.py` + `src/agy_adapter.py` + `src/claude_ai_adapter.py` + `src/history.py` + `src/incremental.py`。全景见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 常用入口

```sh
bin/cli.py ingest input.jsonl                                  # 或兼容 flag: --ingest-only
bin/cli.py ingest --max-messages 0                             # 全量重读（round 跨文件一次算）
python3 scripts/ingest_claude_tree.py --incremental --dry-run    # 增量补录 Claude Code 对话树（cursor 过滤）
python3 scripts/ingest_agy.py --dry-run                        # 增量补录 Antigravity 对话树（--full 忽略 cursor）
python3 scripts/ingest_claude_ai_exports.py --dry-run          # 只读导入 Claude.ai conversations.json
python3 scripts/backfill_claude_ai_history.py --room ROOM      # 回填 Claude.ai canonical History（--apply 写入）
```

- `--ingest-only` / `cli.py ingest` **不再顺带执行 `reconcile_deleted_files`**；仅在明确传 `--reconcile-deleted` 时才清理磁盘已删文件对应的旧 `turns`。
- `bin/watch.sh --mode ingest` 从 `cli.py config sources --watch` 取目录；若全部文件源为 `watch: false`（由外部 hook / adapter 主动推 `neroli-conversation-tree-v1`），脚本会正常退出 0 待命。

## 关键不变量与防踩坑

1. **增量 ingest 的连通分量规则（`src/incremental.py`）**
   文件型全房扫描只重读 mtime 变化的文件，**外加与它们共享 `session_id` 的关联文件**（取文件↔session 二部图连通分量），确保跨文件 fork/续接的 `assign_rounds` 编号不被局部写坏。强制全量重读可删 `data/ingest-state.json` 或设 `incremental_ingest: false`。
2. **Conversation Tree v1 与观察隔离**
   各来源（Porch `turn.settled`、AGY `<room>/.agents/hooks.json` 的 `Stop` hook 等）统一提交 `neroli-conversation-tree-v1`（见 [docs/conversation-tree-contract.md](../../docs/conversation-tree-contract.md)）：
   - `(source, room)` 必须在 `config/rooms.json -> sources` 白名单内，缺项或未授权直接拒绝；
   - `conversation_nodes` 写入 message 时同步写入 `conversation_nodes_fts`（jieba 分词）并递增 `change_watermarks('nodes')`；`conversation_observations`（如 `cursor`、`archive-root`）只写旁注用于 History 渲染，**永不推进 `'nodes'` 水位**；
   - 出卡阶段通过 `src/tree_cards.py` 直接在 `conversation_nodes` 上拆分支并仅对「`user` 后至少跟了一条 portable `assistant`」的完整逻辑轮次出卡；悬空 user 与失败 assistant event 仅留在 canonical tree。
   - 文件型树入库（`ingest_agy.py` / `ingest_claude_tree.py --incremental`）使用库内 `source_cursors` 表记录 `(mtime, size)`。
3. **History 浏览器入口隔离**
   Porch GUI 只消费 `cli.py history list` / `cli.py history render`（兼容 `--list-history-contexts` / `--render-history`）；列表项保留 `(room, source, context)` 传回 `render` 即可带出同 root sibling branches 且隔离其他 root；不要把不带 `--history-context` 的全房诊断输出接作产品列表。
4. **Archive 清洗与修边脚本**
   `scripts/ingest_claude_tree.py` 带 `--repair-portable-noise` / `--repair-history-structure` 时默认必须先 `--dry-run`，且只允许作用于零 Card projection 的 history-only 节点；新平台导出应先写独立 normalize 脚本转为标准 JSON 再进 `loaders.py`，不改写原话正文，只滤平台空壳/报错占位。
