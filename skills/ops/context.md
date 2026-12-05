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
- **队列模式（`provider="queue"`）**：`export_last24_job` 在 prompt 中直接内联近 24h 可见卡片正文（`render_cards_last_24(..., include_body=True)`，仍按 `policy.py` 剥离跨房 `private`），省略 `./recall` 与 `./submit` 本地指令，要求云端模型直接返回 `{"summary": "..."}` JSON 以支持 Drive 队列中转。
- **分房隔离**：`last24.run_summaries`（以及夜间 `curator.run_curation`）按房间独立执行与提交，任一房间失败只记录该房错误审计并保留其上一版产物，不阻塞同批其他房间更新，全部房间跑完后再统一抛出汇总异常。
