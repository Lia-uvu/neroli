# 运维 · Context（最近窗口事件卡原料）

> 模块文件：`src/context.py`（+ `src/tempo.py` 时间透镜原型）。读 `cards`/`turns`，写各房间目录下的 `cards-last-24.md`（文件，非表）。
> 模块全貌见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 命令

```sh
# 重建所有房间的 cards 文件
bin/cli.py --rebuild-cards

# 只重建某个房间的
bin/cli.py --rebuild-cards --context-room main
```

输出路径：`config/rooms.json` 里开启 `outputs.cards_last24: true` 的房间的 `<dir>/cards-last-24.md`（未声明的产出默认关闭）。`--rebuild-context` 与 `cli.py cards --rebuild` 保留为同一入口。出卡后默认随 `finalize_card_updates` 一起重建，并按 `outputs.last24_summary` 触发 summarizer。

日期和每条卡片前的时间按 `config/settings.json` 顶层的 `timezone` 渲染；每次重建都会重新读取该设置，无需重启 watcher。该时区下的当日标题会显示为 `--YYYY-MM-DD（今天）--`。

## 调参（config/settings.json → `context`）

| 参数 | 默认 | 说明 |
|------|------|------|
| `lookback_hours` | 24 | cards 窗口时长 |
| `max_cards` | 80 | cards 文件最多显示几张卡；只写 headline，不写 share/private 正文 |

跨房间可见性由 `policy.py`（`Field.CARD_ROW`）统一执行：cards 文件只展示 `headline`；某卡所属房间不在 `viewer` 内时带 `[room]` 标记，且只在该卡 `share` 非空时才跨房间出现（private-only 卡不跨房间）。

`src/last24.py` 把这份 headline 原料放进工作台目录（不复制 `view.db`），并提供 3 行只读 `./recall` wrapper 与 `./submit`。`last24` summarizer 必须把结果提交为 `{"summary": "..."}`；工作台门审和主进程复验共用 `summarycheck.py`，正文硬上限由 `last24_summary.max_chars` 配置（默认 700 字）。合法结果写 `<dir>/summary-last-24.md`；失败保留上一版。

```sh
bin/cli.py last24 --summarize           # 或旧 flag: --summarize-last24
bin/cli.py last24 --export-workbench    # 或旧 flag: --last24-export-workbench
```
