# Neroli 历史事故归档（已修复）

> 本文件归档**已定位、已修复并补齐回归测试**的历史事故复盘，供后续考古背景参考。
> 现役高频故障排查与日常巡检见 [skills/ops/incidents.md](../skills/ops/incidents.md)。

## 2026-11-29 跨房出卡连坐卡住 `summary-last-24.md` 与白天 watcher 报警失灵

**症状**：Room A 对话已成功出卡并写入 `cards-last-24.md`，但同批循环里 Room B 的出卡模型全部失败，导致 Room A 的 `summary-last-24.md` 停在上一轮未刷新；同时白天 `watch-cards.sh` 连续失败近 9 小时，电脑端没有任何弹窗或提醒通知。

**根因**：
1. `pipeline.auto_generate_cards` 只要同批里有任意 session 失败就抛出 `RuntimeError`，使 `cli._run_auto_cards` 直接异常退出，跳过后面的 `run_last24_summary`；`last24.run_summaries` 与 `curator.run_curation` 同样按循环串行执行且在第一个失败房间立即 `raise`，未隔离房间；`finalize_card_updates` 先建索引再刷 `cards-last-24.md`。
2. `bin/alert-local.sh` 只接在 `nightly.sh` 里，`watch-cards.sh`、`watch.sh`、`backup-db.sh` 均未接报警，`nightly.sh` 也没有检查索引软降级（`resolve_failed` / `pack_failed`）。

**修复**：
1. **三段解耦与分房隔离**：`auto_generate_cards` 每条 session 出卡提交后立即刷新 `cards-last-24.md`，`finalize_card_updates` 改为先刷 `cards-last-24.md` 再重建索引；部分或索引失败改为抛出 `AutoCardsPartialError`，`cli._run_auto_cards` 只要有卡更新就独立继续跑 `run_last24_summary`，最后返回非零退出码保住水位。`last24.run_summaries` 与 `curator.run_curation` 改为逐房隔离执行，全部房间跑完后再抛出聚合异常（`Last24SummaryError` / `CurationError`）。
2. **全链路统一报警**：新增跨 bash/zsh 的 `bin/alert-lib.sh`（支持 `data/alert-state/` 冷却去重与恢复清零、短时锁冲突降噪），接入 `nightly.sh`（含索引软降级告警）、`watch-cards.sh`、`watch.sh` 和 `backup-db.sh`，并加固 `bin/alert-local.sh` 对多行消息的转义。

## 2026-11-18 `watch-cards.sh` 冷却期吞水位导致出卡与 `last24` 永远慢一场对话

**症状**：下午某房间聊完 11 轮并停手几个小时后，`cards-last-24.md` 和 `summary-last-24.md` 仍停在
14:00（只补出了前一天晚上的尾卡，当天下午的对话完全没出卡、没进 summary）。

**根因**：
1. `bin/watch-cards.sh` 在调用 `--auto-cards` **之前**就无条件把最新 `turns` revision 写进了
   `data/card-watch-watermark`。当新对话在 60 分钟冷却期内进行并结束时，每次触发都因 `too soon`
   返回 0，而水位已被提前消费；冷却到期后因无新 `turns` 写入，`revision == previous` 恒成立，
   导致整场对话卡在库里，直到下一次开口说话才补出上一场对话的卡、并再次开启 60 分钟冷却把新对话挡住。
2. `check_card_gen_threshold` 仅按 `turns.created_at > last_success` 统计新轮数，并混入了冗余的
   per-source 二次门控：上一轮出卡运行期间新进来的轮次因 `created_at < last_success` 被漏计，
   且结束时不足 5 轮的候选会话被永久卡在待处理队列中。

**修复**：
1. `cli.py --auto-cards` 在有达标候选会话（`sessions_needing_update` 非空）但因冷却/攒批未触发时输出
   `; N pending`；`watch-cards.sh` 见到 `pending` 不推进 `card-watch-watermark`（同一 revision 只记一次日志），
   等 1 小时窗口到期后自动完成批处理再推进水位。
2. `check_card_gen_threshold` 合并统计候选会话的实际未覆盖轮数（uncovered rounds），并在候选会话静置满
   `min_interval_minutes` 后自动收尾不足 `min_new_turns` 的尾卡；清理多余的 per-source 重复门控与全表扫描。

## 2026-10-31 中文复合词使 MCP 误报 `Neroli retrieval failed`

**症状**：MCP 查询「蜈蚣 吸尘器 尘盒」只返回笼统的 retrieval failed；健康检查、单词查询、
摄入、索引和 nightly 全部正常，容易误判为数据库或 MCP server 整体离线。

**根因**：查询侧 jieba 把「吸尘器」扩展为整词或子词的括号 OR 表达式，`search()` 又用空格
拼接多个主词，生成 `"蜈蚣" ("吸尘器" OR ("吸尘"))`。FTS5 接受普通 phrase 间的隐式
AND，却不接受这种 phrase 后直接跟括号 OR 的语法。协议边界再把 `OperationalError` 压成了
无细节的通用失败。

**修复**：AND-first 查询显式写 `AND`；新增复合词回归。MCP Card 搜索遇到
`OperationalError` 时有界逐词降级并返回 `search_mode` / `warning`，协议边界保留异常类型与
消息。另新增只读 `neroli_recall`，Card 失手时可同时从 home History 的有界 context/snippet
定位未出卡原话。

**教训**：自然语言查询编译器不能依赖数据库的隐式布尔语法；单个查询失败也不能伪装成服务
整体故障。降级结果必须明示自己走了哪条路径，不能静默改变匹配语义。

## 2026-09-27 ChatGPT.app 更新后内置 Codex 路径变化

**症状**：白天 auto-cards 从 01:03 起连续报 `No such file or directory: 'codex'`；13:00
nightly 的 last24 summary 同型失败并保留上一版，但其余步骤正常收尾。交互 shell 运行
`bin/status.sh` 又显示 codex 可达，容易误判为瞬时故障。

**根因**：ChatGPT.app 更新把内置 CLI 从旧的 `Contents/Resources/codex` 移到
`Contents/Resources/codex-cli/bin/codex`（实际二进制位于内层 CodexCLI.app）。launchd 的
固定 PATH 不含交互 shell 的 NVM bin；`_codex_bin` 不认识新 App 布局后回退成裸 `codex`。
因此 shell 体检能找到 NVM 安装，launchd 任务却找不到同名命令。

**修复**：`_codex_bin` 同时识别 ChatGPT.app / Codex.app 的当前 wrapper、内层二进制和旧路径，
保持显式环境变量与 PATH 的既有优先级；新增无 PATH 时发现当前 App 布局的回归测试。修复后补跑
积压 auto-cards，并重建 last24 summary。

**教训**：运行时依赖排障必须用服务同款 PATH 复现；交互 shell 的 `which codex` 不能证明
launchd 可达。App 内置路径属于会随版本漂移的兼容面，至少要覆盖当前与前一布局。

## 2026-09-18 实体裁判模型失效，索引连续软降级

**症状**：nightly 连续正常收尾，但 `rebuild index` 的 `resolve` 从 9 月 11 日起一直是
`resolve_failed`；新卡和聚类仍产出，因此表面上系统正常，实际新 tag 没有进入规范实体映射。

**根因**：`entity_resolve.judge_model` 仍指向 `gpt-5.4-mini`，Codex ChatGPT 账户已不支持
该模型。IDX-001 的失败软降级正确保护了 cards 和既有实体，但也让故障不阻断 nightly。

**修复**：裁判默认与本机配置改为成本敏感的 `gpt-5.6-luna`，保留 low reasoning、完整
batch 和保守合并门；在线备份后经共享锁重建索引，24 个待决 tag 中 5 个合并、19 个新建，
待决归零，数据库完整性和全套 143 测通过。

**教训**：`nightly done` 只表示主流程完成，不等于所有软降级模块成功；排障时必须展开
`rebuild index` 的 `resolve.status`，不能只看进程退出码。

## 2026-07-12 curator 连续三晚未真正运行

**症状**：digest / constants 停在旧状态好几天（表现为"改名成 neroli 这么大的事 curator 居然没记住"），
但没有任何报警——当时 nightly 失败还没接报警通道。

**排查路径**：`data/nightly.log` 逐晚回看 + `tree_snapshots` / `digests` 表按 night 对账
（哪晚有快照没 digest、哪晚整个缺席）。

**根因**：不是模型判断失误，是三个平庸故障刚好排成一列——
1. 改名发生在当日 nightly **之后**（旧状态多存一晚属正常）；
2. 次日出卡管线故障；
3. 第三晚 curator 因 CLI stdout 为空、输出解析崩溃（submission 其实已落盘）。

**修复**：curator 在 stdout 为空时回收已落盘的 submission；nightly 失败接
`bin/alert-local.sh`（sticky note + Apple Reminder 双通道）；补跑遗漏的整理。

**教训**：报警抓的是 presence-of-error，抓不住 absence-of-success。
`bin/status.sh` 的 curator 检查（digest 超过 28h 没产出就红灯）就是为这类死法加的。

## 2026-07-15 系统时区漂移导致排程误判

**症状**：凌晨看 `nightly.log` mtime 是"昨天 04:17"，差点判成"今晨那班没跑"。

**真相**：机器系统时区与 `settings.timezone` / 运维人员预期的展示时区不一致，预期中的
定时点按系统本地时间其实还没到。

**教训**：时间判断一律用 epoch/UTC 加宽容窗（status.sh 用 28h 而非 24h），
不要用"日期看起来对不对"目测。人和 agent 都会犯这个错。

**排查与处理**：先查 `/etc/localtime`、系统自动时区开关和 plist 的
`StartCalendarInterval`。launchd 按系统本地时区解释 Hour；机器睡眠错过时会在唤醒后补跑，
这与会跳过错过间隔的 `StartInterval` 不同。确认时区变化是否为部署方有意设置，再决定是
恢复系统时区还是同步调整 plist Hour；不要擅自“纠正”用户有意选择的时区。日志时间戳保留
`%z` 后缀，避免再次靠裸钟点目测。

## 2026-07-15 短对话 fork 漏检 → 同一事件出两张卡

**症状**：同一段短对话事件在 cards-last-24 里出现两张几乎相同的卡
（父/子 session 各一张，相隔很短），用户确认自己没有主动 rewind/fork。

**排查路径**：`--card` 展开两张卡 → 定位两份 JSONL（`~/.claude/projects/<room>/`）→
逐行对比 uuid 与 sessionId → 查 `session_forks` 表（空）→ 读 `refresh_session_forks`。

**根因**：desktop 里"打断回复 + 改词重发"会**静默 fork**：新建 session 文件、复制历史行、
且**重放行重新盖新 sessionId 的章**（与 Claude Code CLI 保留原 sessionId 不同），于是两个
session 各拥有一整份 turns。fork 检测靠跨 session 共享 source_uuid 行数 ≥
`ingest.fork_min_shared_turns`（当时 6）判定；这场对话只共享 4 行（纯 thinking 消息不入库），
从门槛底下漏过 → 两个 session 都被当独立会话全量出卡。

**修复**：阈值 6→2（settings.json / settings.example.json / db.py 默认值三处同步）。
安全性论证：真 uuid 跨 session 相同只可能来自复制历史；legacy normalized/test 的确定性哈希
含 `source_file`，不跨文件撞——低阈值没有误判面。`--rebuild-forks` 后补出了此前漏掉的
多对短 fork。本次重复卡按"留子删父"清理（删父卡，FK 级联零残留，
`--rebuild-cards` 刷新热层）——`sessions_needing_update` 里本就有"无卡父 + 子卡覆盖分叉前
则不重出"的防护，这是设计内的清理路径。

**遗留**：历史重复卡背账见 `data/duplicate-card-candidates.md`（含 [KEEP] 标记），待批量清理。

**教训**：门槛型判定要问"漏检的代价落在哪"——这里漏检的恰好是"整场对话都被复制"的
最短场景，正是重复卡最严重的形态。另外：用户说"我没 fork"时要信——入口在 GUI 里
隐蔽到用户自己都不知道 fork 过（打断+重发、编辑消息都算）。

## 2026-07-17 curator 成功提交后被判失败、30/60/120s 重复调用

**现象**：night-curator prompt 要求"submit 通过后不再输出别的"，agent 照做 → stdout 为空；
CLIModel 把 rc=0 + 空 stdout 当失败，按退避重试，同一晚 curator 被重复调用多次。
prompt 写得越听话，runner 越觉得它失败——协议冲突，不是模型问题。

**修复**：build_model/CLIModel 新增显式 `success_artifact` 参数，curator 传
`submission.json`；rc=0 且产物文件存在则首次调用即返回，上层照旧复验。新增
tests/runtime/test_model.py 守住两侧："有产物一次返回、无产物照旧四次重试"。实跑验收时运行时长
未出现退避。注意：当时两个房间的 `model_calls` 各 1 行只代表逻辑完成，旧审计还不能证明物理调用次数；同日后续
加固才新增 `:attempt` 逐次记录。

**教训**："成功"的判据要跟协议对齐：当 prompt 约定"完成即沉默"，runner 就不能拿 stdout
非空当成功信号，得看产物。改 prompt 的沉默约定或改 runner 的判据，二者必须动一个。

## 2026-07-17 模型调用链二次审计：空卡破坏、失败风暴与活锁误抢

**发现**：沿上案继续审计所有模型入口，临时库复现多条同级故障；部署库也发现同一
session 多次 `rewrite: -1 +0 cards` 后反复重出，watch.log 中还有大量 auto-cards 启动失败；
后者没产生模型费用，但证明“失败不冷却、每次文件事件重撞”的风暴通道真实存在。

**根因与修复**：
1. 出卡非空垃圾会解析成 `[]`，仍删旧尾卡并 commit；现改为任一窗口零卡即硬失败，旧卡
   不动。每窗口/每物理 CLI attempt 的 prompt/raw 在业务替换前独立留档，后窗失败不再把
   前窗付费输出一起 rollback。
2. auto-cards/手工批处理曾吞 session 异常并返回 0，失败也不进冷却；现任一失败返回非零，
   `gen_cards_attempt_error` 也参与调用间隔，但待处理 turns 仍以上次成功为界，冷却后可重试。
3. `success_artifact` 只在 rc=0 检查；现 timeout/非零退出后同样先认本轮新 artifact，再由
   curator 复验，submit 后 cleanup 出错不会重跑四次。
4. curator 的垃圾 stdout 会变 `{}` 后 digest 0 假成功；现 stdout fallback 也走 submitcheck，
   无合法结果硬失败。fresh 分界改为每房间上次成功 digest，而非树快照，失败夜的卡次晚仍交。
5. watcher/nightly 把年龄 >300s 的锁当死锁，但 curator 合法运行可远超 300s；现 owner 文件
   记录实际子进程 PID+token，活 PID 永不抢，死 owner 才回收，且只释放自己的 token。
6. entity judge 的残缺 JSON 曾把遗漏 tag 静默当“新实体”；现要求 batch 完整覆盖，缺项/
   重复/非法候选硬失败，并新增 `entity_resolve_attempt*` 原始审计。

**回归**：新增空输出保旧卡、后窗失败审计、timeout/nonzero+artifact、curator 无合法提交、
失败传播、失败夜 fresh 续交、活/死 owner 锁回收、entity verdict 完整性测试。修复时全套
64 测通过。

## 2026-07-17 auto-cards 跨过 nightly 时段持锁，13:11 nightly 等锁超时中断

**现象**：13:11 nightly 在 `[2/5] rebuild index` 等锁 60s 超时，`set -e` 中断于第 45 行
（rebuild-index 无 continuing 兜底），报警发出。步骤 2–5 全部未跑（当日 03:05 班次正常）。

**根因（后续校正）**：11:09 watch 触发的 `cli.py --auto-cards`（PID 92920）先拿锁，
数据库审计显示该 run 的最后模型结果到 18:23 才落下，因此无法支持“业务早已完成、
只是解释器退出挂死”的旧判断。更符合证据的解释是模型任务在 Mac 睡眠期间被整体
挂起，醒来后继续完成；13:11 nightly 只等 60 秒就放弃，把一次正常串行竞争变成整班缺席。

**处置**：进程自退、锁自动释放后，18:2x 手动补跑 nightly.sh 一班补齐索引/context/curate。

**教训**：活 owner 不能被抢锁，否则会并发写库；但 nightly 是每日成功水位，也不应
用普通前台调用的 60 秒等待上限。报警信息应带 owner PID 与持锁时长以便区分活工作和死锁。

## 2026-07-20 同型复发：auto-cards 与 nightly 竞争，睡眠拉长持锁时间

**症状**：13:11 nightly 再次在 `[2/5] rebuild index` 等锁 60 秒后中断，
报警仍显示“第 45 行意外退出”。

**排查**：对齐数据库审计与 `nightly.log`：auto-cards run 于 12:07 启动，
两个模型结果分别在 16:23、16:57 落下；nightly 于 13:11 启动并在 60 秒后放弃。
对照 07-19：当天 13:03 nightly 启动前最后一轮 auto-cards 已在 10:35 完成，因此没有锁竞争。

**根因**：故障需要两个条件同时成立：auto-cards 先拿到全局锁，且运行窗口因
模型调用/机器睡眠跨过 nightly 定时点。nightly 的 60 秒等待策略才是可稳定修复的缺口。

**修复**：nightly 共享锁改为无 deadline 排队，醒来后等 auto-cards 释锁再继续；
普通调用仍保留 60 秒上限，超时日志补 owner PID 与持锁秒数。不抢活锁，也不强杀模型任务。

**回归**：锁专项 3 测通过（活 owner 不抢、死 owner 回收、nightly 无 deadline 排队）；
全套 70 测通过。
