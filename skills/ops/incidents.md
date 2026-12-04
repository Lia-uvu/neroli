# 运维 · Incidents（高频排障剧本）

> 只留**可能复发、靠静态测试抓不住**的运行期故障剧本。已修复并有回归测试的历史事故复盘归档在
> [DESIGN-HISTORY/incidents-archive.md](../../DESIGN-HISTORY/incidents-archive.md)。
> 日常巡检入口：`bin/status.sh`（只读体检，专抓“该发生的没发生”）。

## 1. CLI / Codex 静默失败与 launchd PATH 漂移

- **症状**：`ingest` 与 `cards-last-24.md` 照常刷新，但不再产出新卡；`auto-cards` / `last24_summary` / `entity_resolve` / `curate` 静默停摆，甚至误报 `No such file or directory: 'codex'`。
- **排障**：
  - 直接跑 `bin/status.sh`（近 24h 有新消息但 0 卡 = 红灯；CLI 可达性单独一项）。
  - 查 `logs/watch-cards.log`、`logs/nightly.log` 与 `model_calls` 表。
  - **禁止只用交互 shell 的 `which codex` 证明定时任务可达**：launchd 固定 PATH 不含 NVM bin，必须按 launchd 同款极简 PATH 复现；App 更新也会改内置二进制布局（查找顺序见 `src/model.py:_codex_bin`）。
- **处置**：恢复对应 CLI 的 PATH 或修改 `config/settings.json -> model_profiles.<name>.cli_cmd` 指向可用路径，确认后补跑积压任务。

## 2. `nightly done` 掩盖软降级（`resolve_failed` / `pack_failed`）

- **症状**：nightly 进程退出码为 0、卡片与聚类看似正常，但索引里的 `resolve` 连续落入 `resolve_failed` 或 `pack_failed`，新 tag 长期未归并进规范实体。
- **排障与处置**：`nightly done` 只代表主流程收尾，不等于所有可降级子模块成功。排障时检查 `nightly.log` 里 `rebuild index` 的 `resolve.status`、`model_calls` 中对应报错，以及本地报警记录（`bin/alert-lib.sh` 会在软降级时发告警）。修复模型或配置后，在线备份并在持锁下执行 `bin/cli.py index` 重建索引。

## 3. “成功缺席”而非“显式报错”（`digest` 超 28h 未刷新）

- **症状**：没有任何异常报错，但 `digest.md` 或 `summary-last-24.md` 停在旧内容（常见于上游某环静默未触发或跳过）。
- **排障与处置**：`bin/status.sh` 会检查 `digests` 新鲜度（超过 28h 标红）；对照 `logs/nightly.log` 与 `tree_snapshots` / `digests` 表按日核对缺失环节，再手工补跑对应步骤。

## 4. 系统时区漂移导致排程误判

- **症状**：`nightly.log` mtime 看起来像“昨天没跑”，或疑心定时任务提前/延后触发。
- **排障原则**：**时间判断一律用 epoch/UTC + 宽容窗（如 28h），不要靠裸钟点目测**。launchd 的 `StartCalendarInterval` 按机器系统本地时区解释 Hour（`/etc/localtime`），唤醒后会补跑睡眠错过的班次；确认当前系统时区是否由部署方有意调整，再决定改系统时区还是改 plist Hour，不要擅自改用户时区。

## 5. `ingest.lock.d` 锁竞争与睡眠持锁

- **症状**：白天 watcher 或 nightly 日志报等锁超时或正在排队。
- **硬原则**：**只要 `data/ingest.lock.d/owner` 里的 PID 仍存活（`kill -0` 成功），绝不抢锁**（`curator` 或跨睡眠的模型调用可持续很久；并发写库会破坏一致性）。仅当 PID 已死且 token 匹配时，由 `bin/lock-lib.sh` 自动回收。`nightly.sh` 采用无 deadline 排队等锁，等待前序任务释锁后自动继续。
