# 运维 · Common（跨模块 / 运行环境）

> launchd 服务、运行锁、迁移协议、备份。模块专属细节以对应源码与 `config/*.example.json` 为准，全景地图见 [ARCHITECTURE.md](../../ARCHITECTURE.md)。

## launchd 定时任务

| Label（`bin/make-launchd.sh` 生成 `com.neroli.*`） | 调度 | 干什么 |
|---|---|---|
| `*-watch-ingest` | `KeepAlive.SuccessfulExit=false` | 监听 `watch: true` 的文件源；全为 `watch: false` 时打印待命提示并退出 0 |
| `*-watch-cards` | `KeepAlive` | 轮询 `change_watermarks('nodes')` → `cli.py --auto-cards` |
| `*-nightly` | 04:00 | 索引 + salience + `cards-last-24.md` + `last24_summary` + `curate`（`generate_missing_cards=true` 时才补漏出卡） |
| `*-backup` | 定时 | `bin/backup-db.sh`：SQLite `.backup` → 配置备份目录 |
| `*-watch-queue` | `WatchPaths` + 5m 兜底 | `bin/import-card-queue.sh`：消费 `data/{card,curate,last24}-queue` 中已完成的结果 JSON（`StartInterval=300` 兜底节流窗口漏触发） |
| `*-sync-drive` | 每 5 分钟 | `bin/sync-queue-drive.sh`：通过 `rclone` 双向同步本地 queue 与 Google Drive（需先完成 `rclone` OAuth 授权） |

- 日志统一落 `logs/{watch-ingest,watch-cards,nightly,backup,watch-queue,drive-sync}.log`；`bin/nightly.sh` 开跑前对超过 `2MB`（`NEROLI_LOG_MAX_BYTES`）的日志执行 copytruncate 轮转（保留 `.1`）。
- **本地报警（`bin/alert-lib.sh` + `bin/alert-local.sh`）**：`nightly.sh`、`watch-cards.sh`、`watch.sh`、`backup-db.sh` 与 `sync-queue-drive.sh` 统一经 `bin/alert-lib.sh` 触发本地 gitignored `bin/alert-local.sh`（macOS 通知 + Apple Reminder 双通道）。常驻 watcher 的同类连续失败通过 `data/alert-state/` 做冷却去重（默认 6 小时），恢复成功后自动清除去重状态；短时等锁（`< 1800s`）不误报。其中 `sync-queue-drive.sh` 对运行期失败默认连续失败 2 次才触发报警（防 DarkWake / 网络瞬态误报），静态配置错误（`rc=2`）立即报警。
- **改 `src/` 或做迁移前必停两个白天 watcher**，防止 watcher 拿改到一半的代码或旧 schema 跑生产库：

```sh
launchctl bootout gui/$(id -u)/<ingest-label>
launchctl bootout gui/$(id -u)/<cards-label>
# 完成后重新拉起：
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist
```

## 运行时依赖与隐藏坑

- `fswatch`：文件型 watcher 依赖；`codex` / `agy` 等 CLI harness 按 `config/settings.json -> model_profiles` 选用。
- **静默失败高发点**：当 `model_profiles` 中某个 profile 指向的 CLI 丢失或路径失效时，ingest 与 `cards-last-24.md` 仍正常刷新，但对应模块的 `auto-cards`、`last24_summary`、`entity_resolve` 与 `curate` 会全停（查 `logs/` 与 `model_calls`）。
- 默认 codex 命令会自动通过 `model_instructions_file` 挂载 `prompts/minimal-instructions.txt` 替代自带 base instructions，任务 prompt 仍走 stdin。

## 运行锁（`bin/lock-lib.sh`）

- 两个白天 watcher 与 `nightly.sh` 共用 `data/ingest.lock.d`，内含 `owner`（PID + token）。
- **PID 仍存活绝不抢锁**（`curator` 单次超时可达 900s，不按时长强杀）；仅当 `kill -0 PID` 失败且 token 匹配时才清理旧锁。`nightly.sh` 设为持续排队等待，避免白天才刚抢到锁或 Mac 休眠导致整晚维护超时跳过。

## 备份与 Schema 迁移

```sh
bin/backup-db.sh                                   # 在线 .backup + 有 dir 房间的 kept.md
sqlite3 data/fragments.db ".backup '/abs/path.db'" # 迁移前仓库外显式快照
```

- **版本机制**：当前为 **v18**（`PRAGMA user_version = 18`），`db.connect()` 只校验不做运行时迁移。
- **标准迁移顺序**：停两个白天 watcher → 确认无活跃 `data/ingest.lock.d` → 在线备份到仓库外 → `sqlite3 data/fragments.db < migrations/NNN-*.sql` → 检查 `PRAGMA user_version; PRAGMA quick_check; PRAGMA foreign_key_check;` → 拉起 watcher。

## 核心布局

- `config/rooms.json`、`config/settings.json`：本机私有配置（模板见 `*.example.json`），改动热生效，无需重启 launchd。
- `config/schema.sql`：v18 建表唯一正本；`migrations/`：手工 SQL 迁移脚本。
- `prompts/personas/<room>.md`、`prompts/gen-cards-prompt.md`、`prompts/structure.md`：本机私有 prompt 与房间结构。
- `data/fragments.db`、`logs/`、`reports/`：本机运行产物（全部 gitignored）。
