# 运维 · Midlayer（夜间 curator：树快照 / `digest`）

> 模块：`src/treesnap.py`、`src/curator.py`、`src/submitcheck.py`、`src/workbench.py`。参数见 `config/settings.example.json`（`midlayer`）。

## 命令

```sh
bin/cli.py curate                              # 完整夜间 curator（快照 → 逐房工作台 + agent/队列导出 → 落盘）
bin/cli.py curate --import-jobs [--queue-dir DIR]  # 校验并导入队列完成的 digest 结果
bin/cli.py curate --snapshot                   # 无模型：仅保存今夜聚类树快照
bin/cli.py curate --dry-run --viewer ROOM      # 无模型：打印多尺度海马体全景树
bin/cli.py curate --export-workbench           # 无模型：仅导出工作台到 data/curator/<night>/<room>/
```

以上命令均支持 `--night YYYY-MM-DD` 覆盖日期，依赖配置见 `config/rooms.json -> outputs.midlayer`。

## 运行说明

1. **白纸重写 `digest.md`（不回喂昨晚文本）**
   curator 不接收上一版 `digest.md`（历史表 `digests` 仅作审计与新鲜度水位），每晚带着本房 `persona`、可选的 `curator_context`（如手动备忘、共享说明、`summary-last-24.md`，校验禁止包含 `digest.md`）、多尺度海马体全景树 `tree-view.md` 和只读 `./recall` 重写，防止措辞硬化与错误继承。`night-curator.md` 同时支持分块占位符（`{agent-persona}` / `{structure}` / `{long-term}` / `{summary-last-24}` / `{tree-view}`）与旧聚合占位符 `{room-context}`。该房间自上次成功落 `digest` 以来若无可见新卡，整晚跳过。
2. **多尺度海马体树素材（`treesnap.render_report`）**
   按当前视角过滤卡片与实体 tag（绝不跨房泄露私有词）；以本房亲历（1.0）vs 他房共享（0.4）、`card_salience`、幂律时间衰减、7 日局部高峰核与 `card_access` 翻阅回暖打分，通过同期共爆检验做互不重叠树割（避免超大事件被 Leiden 切碎稀释），再按相对印记分档与时间景深渲染（近焦 `🔥` / 中景 `🌤` / 远景虚化 `🌫` / 冷枝折叠 `🧊`）。
3. **直连只读工作台与提交复验**
   工作台导出在 `data/curator/<night>/<room>/`，包含 `tree-view.md`、3 行只读 `./recall` wrapper 和 `./submit` 门禁。主进程先看复验通过的 `submission.json`，无则用同一份 `submitcheck.py` 复验 stdout，空/超时/超预算均硬失败不落盘。JSON 可选附带 `"feedback"` 字符串（不计入 `digest` token 预算，也不写进 `digest.md`），非空时由主进程追加写入 `reports/curator-feedback.md`；`nightly.sh` 与 `import-card-queue.sh` 检测到新反馈时会通过 `bin/alert-lib.sh` 触发本地运维通知。
4. **异步队列（`provider: "queue"`）**
   房间 `midlayer_model` 指向 `provider: "queue"` 时，`curate` 自动导出工作台并写入 `<queue_dir>/<night>-<room>.meta.json`（`kind: "curate"`）与 `<night>-<room>.prompt.md`；外部执行器写回 `<night>-<room>.json` 后，`curate --import-jobs`（或 `watch-queue`）执行 `submitcheck.py` 校验并落盘 `digest.md`。
5. **时区假设**：`night` 取 `settings.timezone` 本地日期，假设与宿主机 launchd 时区一致。
