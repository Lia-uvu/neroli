# 运维 · Search（统一检索与只读 MCP）

> 入口：`bin/recall.py`（统一 CLI，逻辑在 `src/retrieval/`）、`bin/neroli-mcp.py`（只读 3 工具 MCP，实现在 `src/mcp_server.py`）。全景见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 统一 CLI 与 MCP 对齐（`bin/recall.py` / `src/mcp_server.py`）

- **同一核心 + 同一输出 + 同源引导**：CLI 和 MCP 共享 `src/retrieval/` 的检索引擎与紧凑文本渲染（`render_recall` / `render_cluster` / `format_card_detail`），MCP 直接返回与 CLI 一致的紧凑纯文本，不再输出冗余 JSON 字段；MCP `initialize.instructions` 与夜间 curator 的 `{recall-tools}` 共用 `src/workbench.py -> render_recall_guide()` 单一事实源，避免检索策略说明两头漂移。
- **视角解析**：CLI 在 `config/rooms.json` 已登记的房间 `dir` 内运行会自动按最长前缀推断 `--viewer`；在房间目录外未传 `--viewer` / `NEROLI_VIEWER` 时默认仅看各房 `share` 并在 stderr 打印提示（需要本房或全房视角时显式传 `--viewer <room|r1,r2|*>`）。
- **动态选枝与 salience 拼盘**：关键词/混合查询（默认 `mode="auto"`）按相关性动态选出 `1..max_lines` 根真正相关的聚类枝条（不会强行凑满 3 枝），集中展开主枝关键卡正文，并用 3 层 `salience` 拼盘折叠低显著度过程卡。CLI `--cluster` 与 MCP `neroli_cluster` 同样走 `cluster_view()` 拼盘 + 展开卡。

```sh
bin/recall.py "关键词" --readonly                         # 房间目录内自动推断 viewer
bin/recall.py --viewer ROOM --readonly "关键词" --expand 3 # 房间外显式传 viewer
bin/recall.py --viewer "*" --readonly --top
bin/recall.py --viewer ROOM --readonly --cluster CL_ID
bin/recall.py --viewer ROOM --readonly --card CARD_ID [--raw --raw-context 2]
bin/recall.py --viewer ROOM --readonly --hours 24 [--select platter|full]
bin/recall.py --viewer ROOM --readonly --time 2026-12-07 2026-12-08 --room ROOM
bin/recall.py --viewer ROOM --readonly --wander 3 --seed 42
```

- `--raw`（展开 R2 归属房原始对话节点）为可选、默认关闭；原文通常很长，默认尽量不开，先看卡片正文，确需核对逐字细节时再开。
- **访问热度记录（`card_access`）**：CLI（未传 `--readonly`）与 MCP 会在展开卡片正文或读取单卡时记录 `card_access`（`source='search'`）；工作台 `./recall --readonly`（以及 `RECALL_NO_LOG=1`）不写入。MCP 主连接仍保持 `mode=ro` + `PRAGMA query_only=ON`，写热度走独立短连接，遇锁静默跳过、绝不阻塞检索。

## 只读 MCP（`bin/neroli-mcp.py --db /abs/path/fragments.db [--viewer ROOM]`）

启动时若传了 `--viewer`，3 把工具的 `inputSchema` 会自动将 `viewer` 标为可选并填入默认值（调用方省略或传 `null` 时使用默认视角，显式传 `viewer` 时按传入值覆盖）；未传 `--viewer` 时 `viewer` 仍为必填。

对外暴露 3 把正交工具（具体参数约束以 `src/mcp_server.py -> TOOLS` 为正本）：

1. **`neroli_recall`**：纵搜（传 `query`，词法 + 全库 Z-score 语义校准，按相关性动态选枝）/ 横览（时间或 `cluster_id` 概览）/ 冷卡抽样（`select="sample"`）合一。默认 `select="platter"` 输出三层卡片粒度（展开正文 / headline / 折叠过程卡），不含原文；`include_raw` 与 `include_history` 均可选且默认 `false`。
2. **`neroli_card`**：单卡全文 + 主属簇/显著度元数据 + 可选兄弟卡 `context_window` 与默认关闭的 R2 `include_raw`。
3. **`neroli_cluster`**：省略 `cluster_id` 列顶层目录；传 ID 下钻祖先路径、子分支与拼盘时间线。

## 检索底座与隐私边界

- **词法 + Z-score 语义校准**：`mode="auto"` 融合精确 AND、去停用词后的 FTS OR 兜底、tag 匹配，以及当次查询在全库余弦分布上的 Z-score（`>= 3.2`）和簇质心 Z-score；按衰减 Top-k 卡片分 + 簇质心加成排枝并动态截断。跨房语义排序与簇质心仅使用 `headline+share` 向量（无向量或离线时静默降级 keyword+tag）。
- **原文历史检索（`history_search`）**：走 `conversation_nodes_fts`（jieba FTS5，无命中或特殊符号子串时自动退回 `INSTR` 扫描，零写入）。
- **唯一权限层（`src/policy.py`）**：`Field.CARD_ROW`（R1）放行本房卡与 `share` 非空的跨房卡；`private`、`RAW_NODES` 原文、`HISTORY` 与 `FULL_VECTOR`（全文向量）走 `Field.ROOM`（R2），请求跨房原文时提示切换视角。
