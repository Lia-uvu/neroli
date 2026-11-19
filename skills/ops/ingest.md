# 运维 · Ingest（原文入库）

> 模块文件：`src/loaders.py`（+ `src/memory_types.py`）。读外部对话文件，写 `messages`/`turns`。
> 模块全貌见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 命令

```sh
# 只写入 turns，不跑模型
bin/cli.py --ingest-only input.jsonl

# 跨 room/source 分页列最近 context（不写库；limit 1–100，默认 30）
bin/cli.py --list-history-contexts --history-limit 30 --history-offset 0

# 诊断时可用 room/source 缩窄同一列表
bin/cli.py --list-history-contexts --history-room ROOM --history-source porch \
  --history-limit 30 --history-offset 0

# 只读选中 context 所在的完整 component + sibling branches + 最新 cursor path
bin/cli.py --render-history --history-room ROOM --history-source porch \
  --history-context NATIVE_CONTEXT_ID

# 不带 --history-context 会返回整间 room，只保留给人工诊断，不是 GUI 入口
bin/cli.py --render-history --history-room ROOM --history-source porch

# 全量重读（round 跨文件一次算；--max-messages 0 = 不截断）
bin/cli.py --ingest-only --max-messages 0

# Claude Code canonical tree 兼容性审计：隔离临时库运行两遍，不改生产、不跑模型
python3 scripts/audit_claude_tree_adapter.py

# 只把 Claude Code tree/observations 幂等回填到指定库；默认不生成 Card turns、不跑模型
python3 scripts/ingest_claude_tree.py --dry-run
python3 scripts/ingest_claude_tree.py --db data/fragments.db

# 只修复旧 tree adapter 曾误标为 message 的 Claude meta/API-error 节点；
# 默认先 dry-run，确认候选没有任何 Card projection 后再显式应用并幂等回填
python3 scripts/ingest_claude_tree.py --db data/fragments.db \
  --repair-portable-noise --dry-run
python3 scripts/ingest_claude_tree.py --db data/fragments.db \
  --repair-portable-noise

# 只修复旧 adapter 直接照搬 runtime retry/compaction parent 所留下的错误边；
# 同样先 dry-run，且只允许 history-only、零 Card projection 的 Claude tree
python3 scripts/ingest_claude_tree.py --db data/fragments.db \
  --repair-history-structure --dry-run
python3 scripts/ingest_claude_tree.py --db data/fragments.db \
  --repair-history-structure

# 清理电话亭明确标记为未送达的 user 尝试；默认 dry-run。
# apply 前停 ingest/card watcher、确认无活锁并在线备份数据库；apply 后全量 ingest 重编号，
# 再运行 --rebuild-cards 重建零模型派生视图。覆盖失败轮次的旧卡会被删除，不自动付费重喂。
python3 scripts/repair_phone_failed_attempts.py
python3 scripts/repair_phone_failed_attempts.py --apply

# 只导入 Claude.ai 下载包里的 conversations.json（不碰 projects/users/memories）
python3 scripts/ingest_claude_ai_exports.py --dry-run
python3 scripts/ingest_claude_ai_exports.py

# 只将归档回填到 canonical History（默认 dry-run，显式 --apply 才写库）。
# 须在 config/rooms.json -> sources 授权 {"adapter": "claude-ai", "room": ROOM, "cards": false}；
# 固定 history-only，不写 turns/Cards，不跑模型。生产 apply 前仍须停 watcher、备份并检查活锁。
python3 scripts/backfill_claude_ai_history.py --room ROOM
python3 scripts/backfill_claude_ai_history.py --room ROOM --apply
```

实时文件监听与离线迁移边界：
- `--ingest-only`（或子命令 `bin/cli.py ingest`）默认**不再顺带执行 `reconcile_deleted_files`**；仅在明确传入 `--reconcile-deleted` 时才清理磁盘已删 JSONL 对应的旧 `turns`。
- `bin/watch.sh --mode ingest` 通过 `cli.py config sources --adapter claude-code --watch` 读取配置；若所有 Claude Code source 均为 `watch: false`（如改由 Porch 推送），会正常打印待命提示并退出码 0（不触发错误报警）。
- 当需要重新为历史库绑定树节点时，使用幂等数据脚本 `migrations/data/backfill_card_nodes.py`（默认 `--dry-run`，需 `--apply` 写入）。所有来源写入都在 `turns` 上维护无关来源的 `change_watermarks.turns` 水位，供独立白天 `watch-cards.sh` 轮询触发出卡。

## 增量 ingest（`settings.watcher.incremental_ingest`，默认开）

watcher 的全房间重读默认走增量：只重读 mtime 变过的文件，**外加与它们共享 session_id 的
文件**——因为 fork/续接会把一个 session 的行劈到多个文件（重放行保留原 sessionId），必须让
每个被触碰的 session 从它的全部文件一起重编号，否则 `assign_rounds` 会把局部重编号写坏库。
实现取 (文件 ↔ session) 二部图里含变化文件的连通分量（`src/incremental.py`）。

- 状态：`data/ingest-state.json`（{文件: mtime}），ingest 成功后才推进。
- **强制全量重读**：删掉 `data/ingest-state.json`，或把 `incremental_ingest` 设 false。
- 只作用于扫描模式（不给输入/session 的全房间重读）；显式 `cli.py x.jsonl` 手动调用照旧全读。
- fork/撤回零损失：编辑只落最近文件（必被重读），冷文件已在库，fork 检测只读库不读文件。

## 来源家族

加载按格式与 `config/rooms.json -> sources` 白名单路由（`load_sources_for_ingest`），三族规则见 [schema.md](../../schema.md)：

- **Claude Code JSONL** — `~/.claude/projects/<room>/*.jsonl`（以及 `phone-*.jsonl`）；按 `sources` 的 `watch` 控制是否常驻监听，`--ingest-claude-tree` 可同步写入仅用于历史浏览的 tree 节点（不重复出卡）。
- **Claude.ai 导出** — `backups/origin-data/**/conversations.json`（手动 backfill；另可 history-only 回填到 `conversation_nodes` 与 `archive-root`）。
- **conversation tree v1** — `neroli-conversation-tree-v1` envelope；adapter 交完整 `node + parent` 原文树、明确 `room` 与可选 observation。Neroli 用 `config/rooms.json -> sources` 校验 `(source, room)` 授权并按 `cards` 开关决定是否投影 `turns`。完整契约见 [docs/conversation-tree-adapter-contract.md](../../docs/conversation-tree-adapter-contract.md) 与 [docs/source-adapter-boundary.md](../../docs/source-adapter-boundary.md)。
- **已退役格式** — `neroli-normalized-v2` 已在 v1.1 退役，loader 会直接拒绝；legacy JSON 数组/`*.txt` 仅留作回归测试兼容，新 adapter 一律走 `neroli-conversation-tree-v1`。

> 接新来源优先产出 `neroli-conversation-tree-v1`，提交原汁原味 `node + parent` 树与它能权威观测的 runtime cursor，不在 adapter 里提交 main/active/abandoned 状态或猜测房间归属。

Tree v1 的 observation 只写 `conversation_observations`。验收时记录入库前后
`change_watermarks.turns`：只改 cursor/observation 时 revision 必须不变；`--render-history`
的 observed path 应更新。

Tree v1 的 Card 投影按每条分支组成完成的 user-led 逻辑轮：user 后至少有一条 portable
assistant message 才把该轮写入 `messages` / `turns`。中间的 tool/event 不参与配对；一轮可有
多条 assistant message。尾部悬空 user 与失败 assistant event 只留在 canonical tree/history，
不推进 Card watermark；后续成功回复到达时再把完整轮一起投影。

GUI/history reader 应先调用 bounded context list；统一列表可以不传 room，但每项必须保留返回的
room/source/context，再把三者明确传给 selected render。选中读取必须包含同一 root 下 sibling
branches，但不得带入其他 root；
contract test 用两个独立 context 检查分页、`has_more` 与 component 隔离。不要把不带 context 的
full-room diagnostic render 接成产品列表。

迁移期的 history-only ingest 还必须同时核对 `model_calls`、legacy message/turn/Card 计数和
watermark 均不变。`scripts/audit_claude_tree_adapter.py` 会在隔离库两次导入全部已配置
Claude corpus，并双向对照旧 loader 的 portable message identity/role/text；tree 多出或漏掉
message 都会失败；同时逐条核对 API retry 与 compact boundary 的 source-authoritative parent
normalization。它不输出正文，也不调用模型。
生产回填前先停两个 watcher 并备份数据库，回填后重复运行一次确认幂等，再按 common.md 起回。

## 新来源 / 清洗脚本

不同平台的导出结构、撤回/编辑语义、附件占位、时间戳和 fork 规则都可能不同。不要把新来源硬塞进现有 Claude.ai 脚本；先写一个小的 normalize/clean 脚本，把原始导出转成 loader 能稳定消费的记录，再接 `src/loaders.py`。

验收新来源时至少检查：

- dry-run 打印样本数、时间范围、会话数，不写库。
- `native_node_id` 在 `(source, room)` 内全局稳定；同一内容重放幂等，同 ID 改内容/parent 硬失败。
- `(source, room)` 必须在 `config/rooms.json -> sources` 授权白名单中，超出拒绝入库；写入的每张卡必须通过 `card_nodes` 绑定回 `conversation_nodes`。
- 清洗只去掉平台噪声（空消息、附件壳、系统占位等），不改写用户/agent 原话。
- phone journal 的 `phone-error.parentUuid` 明确表示对应 user 未成功送达；legacy turns 跳过该
  user，canonical tree 保留结构 event 但不投影 portable message。重试成功会以新的原生 UUID
  形成正常 user/assistant，不靠正文相似度判断。
- 导入后抽查 `messages` / `turns` 计数、首尾时间、几条原文内容；再跑一次 ingest，计数不应重复增长。
