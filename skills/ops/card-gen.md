# 运维 · Card Gen（出卡）

> 模块：`src/gen_cards.py`、`src/card_queue.py`、`src/model.py`。可调参数见 `config/settings.example.json`（`card_gen` / `watcher`）。全景见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## 命令

```sh
bin/cli.py cards --auto                        # 双阈值自动出卡（兼容 --auto-cards）
bin/cli.py cards --auto --dry-run              # 只看是否触发与候选队列，不调模型
bin/cli.py cards --auto --dry-run --compare-turns  # 对照原生对话树与 legacy turns 待出卡队列
bin/cli.py cards --export-jobs [--profile NAME] [--queue-dir DIR] [--max-jobs N] [--ignore-threshold]
bin/cli.py cards --import-jobs [--profile NAME] [--queue-dir DIR] [--no-index]
bin/cli.py cards --process-existing --skip-processed [--session-id ID] [--dry-run]
```

## 运行机制与注意事项

1. **按 1 小时窗口攒批与不吞水位**
   - `bin/watch-cards.sh` 轮询 `change_watermarks(name='nodes')`（可通过 `CARD_WATCH_WATERMARK` 覆盖）；只在 message 业务字段变化时递增，结构性节点、observation、写卡与索引均不会自触发。
   - 候选分支与未覆盖轮次由 `src/tree_cards.py` 直接在 `conversation_nodes` + `card_nodes` 上拆解判断（无 `turns` 记录的纯 `turns` 旧样本保留兼容兜底）。
   - 全局未覆盖新轮数 ≥ `min_new_turns`（默认 5）且距上次尝试 ≥ `min_interval_minutes`（默认 60m）时触发；若已有达标候选但处于冷却期或尾卡静置期，`--auto-cards` 返回 `pending`，`watch-cards.sh` **保留旧水位不推进**，待期满统一出卡。
   - **出卡与 `cards-last-24.md` / `last24_summary` 解耦**：每条 session 出卡提交后立即刷新 `cards-last-24.md`（且 `finalize_card_updates` 亦先刷 `cards-last-24.md` 再建索引）；同一批里部分 session 或索引失败时，已成卡房间的 `cards-last-24.md` 与 `last24_summary` 仍独立照常更新，外层再返回非零退出码并保留水位等待重试。
2. **按来源控制 `min_first_session_turns`**
   - `config/rooms.json -> sources[].min_first_session_turns` 优先覆盖 `settings.json`（`0` 允许按量 API 等高信噪比来源 1–2 轮即出卡；订阅制 CLI/SDK 默认 `3` 过滤短碎句）。已有卡的 session 不受首次门槛限制；排队按真实消息发生时间倒序，避免补录旧历史插队。
3. **失败安全与审计**
   - 每轮滚动窗口的物理 subprocess 均先提交 `model_calls`（`gen_cards_attempt` / `gen_cards_attempt_error`）。
   - 解析失败或空输出为**硬失败**：**绝不删除旧尾卡**，且失败同样进入冷却计时而不阻塞下次重试。
4. **Prompt 与模型**
   - 模板取自 `prompts/gen-cards-prompt.md` 首个 code block，与对应房间的 `prompts/personas/<room>.md`（或 `rooms.json` 指定路径）组合注入；缺 persona 直接报错，绝不跨房回退。
   - CLI `reasoning_effort` 需使用 CLI 接受的合法值（如 `low`/`medium`/`high`），不支持界面别名（如 `"light"` 会静默拒掉）。
   - `provider: "queue"` 供外部异步执行器（如 Gemini App Scheduled Task）使用，配置在 `model_profiles.<name>.queue_dir`：
     - `--export-jobs` 按单窗（`init_rounds`）写出 `<job_id>.meta.json`（含 `expected_tail_card_id` 乐观锁）与 `<job_id>.prompt.md`，同一 `session_id` 在队列中未完成时不重复导出；
     - 外部执行器按 prompt 写出同前缀 `<job_id>.json` 后，`--import-jobs` 校验乐观锁与 `parse_cards()`、记审计并事务落库；加 `--no-index` 可跳过即时重聚类，留给夜间重建。
     - 若执行器在云端经 Google Drive 中转，`bin/sync-queue-drive.sh`（调用 `bin/sync-queue-drive.py`）通过 `rclone` 负责双向同步：只推未完成的 `*.prompt.md`（不推 `*.meta.json` 与 `*.json`）、拉回云端结果并立刻清理远端旧任务后触发 `bin/import-card-queue.sh`。目标远端与代理可通过 `.env` 中的 `NEROLI_DRIVE_REMOTE`（默认 `gdrive:neroli-queue`）和 `NEROLI_DRIVE_PROXY`（未设时在 macOS 自动读取 `scutil --proxy`）配置。
