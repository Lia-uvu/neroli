# 运维 · Context（近期上下文与 `last24` 总结）

> 模块：`src/context.py`、`src/last24.py`、`src/summarycheck.py`、`src/tempo.py`。

## 命令

```sh
bin/cli.py --rebuild-cards [--context-room ROOM]   # 重建启用 outputs.cards_last24 房间的 cards-last-24.md
bin/cli.py last24 --summarize                      # 为启用 outputs.last24_summary 的房间生成 summary-last-24.md
bin/cli.py last24 --export-workbench               # 仅导出工作台（不调模型）
```

## 约束与渲染边界

- 所有房间开关由 `config/rooms.json -> rooms[].outputs` 显式声明（未写默认 `false`）；时间按 `config/settings.json -> timezone` 渲染，改完即生效。
- `cards-last-24.md` 只列 `headline`，按 `policy.py`（`Field.CARD_ROW`）过滤跨房卡片（非本房卡仅在 `share` 非空时出现并标 `[room]`）。
- `last24.py` 在工作台放入 `cards-last-24.md`、3 行只读 `./recall` wrapper 和 `./submit`；提交内容必须为 `{"summary": "..."}` 并通过 `summarycheck.py` 与主进程复验（受 `last24_summary.max_chars` / 房间级 `last24_max_chars` 限制），失败保留上一版 `summary-last-24.md`。
