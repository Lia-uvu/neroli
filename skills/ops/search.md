# 运维 · Search（检索）

> 模块文件：`src/retrieval.py`（只读门面 + CLI）。库函数只读；唯一写例外是 CLI `--card` 往 `card_access` 记取用日志（`RECALL_NO_LOG=1` 跳过）。入口 wrapper 由安装环境提供。
> 模块全貌见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 命令

```sh
# 默认关键词搜
python3 src/retrieval.py --viewer main 关键词

# 关键词投票选命中最多的 canonical conversation tree，展开最小命中分支的前三张卡
python3 src/retrieval.py --viewer main 关键词 --branch --expand 3

# 顶层社区
python3 src/retrieval.py --viewer main --top

# 展开某社区的卡片时间线
python3 src/retrieval.py --viewer main --cluster CL_ID

# 展开完整卡片
python3 src/retrieval.py --viewer main --card CARD_ID

# 卡片 + 原始对话全文（turns 回溯，仅同房间的卡）
python3 src/retrieval.py --viewer main --card CARD_ID --turns

# 时间范围
python3 src/retrieval.py --viewer main --time 2026-06-01 2026-06-24

# 指定房间
python3 src/retrieval.py --viewer secondary 关键词
```

## Read-only MCP

```sh
bin/neroli-mcp.py --db /absolute/path/fragments.db
```

这是供 Codex、Porch 等 runtime 使用的 stdio MCP 搜索工具箱：

- `neroli_recall`：一次同时查可见 Card 与本机 canonical History 的有界片段；必填的
  `history_room` 指明本次要查哪间房，返回时保留 room/source/time，不把原文线索伪装成 Card；
- `neroli_search`：关键词检索，最多 20 条 Card refs，默认顺手展开前三条；
- `neroli_card`：展开一张可见 Card；`include_turns=true` 时附同房原始对话；
- `neroli_session_context`：同 session 的 `around` / `before`，按叙事顺序返回并可批量展开；
- `neroli_wander`：随机翻出较旧、较少展开的卡，默认三张并展开；
- `neroli_recent`：按时间范围列卡，默认展开前三条。

批量展开最多 5 张；Card/History 单字段最多 12,000 字符。raw turns 只允许同房 viewer，单条最多
12,000 字符、单次总计最多 48,000 字符。MCP 的展开保持纯只读，不写 `card_access`；因此
`wander` 会参考 CLI 的既有取用统计，但 MCP 自己不会把浏览记成新的取用。

每次成功调用同时返回机器可直接读取的 `structuredContent` 和内容相同的 JSON text，后者保留给
旧调用方；工具错误同样在 `structuredContent.error.message` 中给出稳定形状，并保留人类可读
text。`since` / `until` 只接受有效的 `YYYY-MM-DD` 或带时区 RFC 3339 timestamp，offset 会先
归一到 UTC；非法值和反向区间直接返回工具输入错误，不伪装成空结果。

各项工具都显式接受 `viewer`，由调用者声明本次检索采用哪个 room 的可见性；未注册的 viewer
自然只能读取各房间非空的 share。为兼容已有 runtime，server 仍接受可选 `--viewer ROOM` 作为
省略 tool argument 时的默认值，但显式参数可以覆盖它。数据库用 SQLite `mode=ro` 加
`PRAGMA query_only=ON` 打开。MCP 不暴露 semantic search、History 整树、ingest 或
Card generation；`neroli_recall` 只复用 owner-local History 的有界 context/snippet 投影，
不返回整树或 raw turns。它不会写 `card_access`、不会调用 embedding/model；viewer 身份本身是
调用者自觉遵守的边界。协议与回归在 `tests/search/test_mcp_server.py`。

## 本机 History 正文搜索

Porch GUI 的 owner-local 搜索走独立的 canonical History contract，不复用 Card Search/MCP：

```sh
python3 bin/cli.py --db /absolute/path/fragments.db \
  --search-history --history-query "关键词" --history-limit 20 --history-offset 0
```

它只读扫描 `conversation_nodes` 中 user/assistant 正文，多个空格分隔词必须在同一 conversation
component 内全部出现（可以分散在多条消息），按 context 折叠并返回 snippet。可加
`--history-room` / `--history-source`；继续翻页只增加 offset。第一版刻意不建 FTS 表、不迁移 schema、
不调用 embedding/model。它与下文 Card 关键词检索仍是两个读模型；MCP 的 `neroli_recall`
只是把两个有界结果并列返回，不把 History 正文加入 Cards FTS，也不改变 Card visibility。

## 一次调用拿全（agent 用户的回合经济）

- `关键词 --expand N`：搜完自动展开前 N 条命中全文（每张计一笔 card_access）。
- `关键词 --branch --expand N`：只让带 `card_nodes` membership 的命中卡参与；先选命中卡最多的
  canonical conversation tree，再在树内选覆盖命中最多、可见卡最少的 root-to-branch 轨迹，
  按叙事顺序列出并展开前 N 张。树、分支仍并列时按原搜索排名和稳定 ID 决定；旧卡不猜树。
- `--wander N --expand N`：列出冷卡后自动展开前 N 张全文；仅实际展开的卡计入 `card_access`。
- `--card ID --around`：列同 session 全部卡（turn 区间＋当前卡标记），可见性同 card_visible_clause。
- `--card ID --before N|all [--expand M]`：从锚点向前列同 session 最近 N 张或全部卡（按叙事顺序，不含锚点）；`--expand M` 顺手展开其中最近 M 张，主库 CLI 对实际展开逐张记 `card_access`。
- `关键词 --sem`：向量语义检索（`retrieval.semantic_search`）。卡片向量只读 `.emb_cache`（Leiden 建树产物），query 向量缺缓存时打一次 embedding API（settings.embedding）。**隐私**：同房间用全文向量；跨房间只用 headline+share 向量——share 向量由 `scripts/backfill_share_vecs.py` 预热（幂等，nightly 第 3 步补齐新卡），缺向量的卡静默跳过。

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

关键词检索的匹配范围（2026-07-15 起）三路合并：`{headline share}` 对全部可见卡；`{private}` 只对与 viewer 同房间的卡参与匹配（跨房间照旧不进匹配范围）；tags 走 `card_tags` 子串匹配、排在 FTS 命中后。`private` 全文仅在 `--card` 且 viewer 与 `cards.room` 相同时展示；`--turns` 原文（完整 transcript，隐私等级高于 share）同样仅限同房间。详见 [schema.md](../../schema.md) 的 `cards_fts` 一节。

已知边界（既有设计，非 bug）：tags 可能由 private 内容生成，而 tags 跨房间可见——跨房间关键词可经 tag 命中一张 private-only 内容的卡的 headline。要收紧需改 card_detail 与 search 的 tag 路径。

`neroli_recall` 的 History 路径是家用、本机、只读的原文定位入口，不复用 Card visibility；
调用者必须用 `history_room` 明确来源范围。它只返回 context preview/snippet 与来源元数据，
不授予跨房 `neroli_card(include_turns=true)`，也不改变 Curator/workbench 的隔离。
