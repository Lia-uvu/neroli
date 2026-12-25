# Neroli

[English](README.md) | 中文

**本地运行的个人 AI 长期记忆系统**

Neroli 是一套跑在本地 SQLite 上的个人 AI 长期记忆系统。本地磁盘完全装得下几年的对话，没必要让模型真的“忘掉”什么；真正要解决的，是在有限的上下文注意力里，怎么在合适的时候把合适清晰度的记忆递到它面前。

它面向一个人同时使用几个 AI 角色（配置里叫不同 `room`，比如写代码的搭档和日常陪伴的伙伴）的场景。既然服务的都是同一个人，记忆默认可以跨房互通（`share`），只把私密心事或单房间上下文锁回本房（`private`，由 `src/policy.py` 统一把关）。

## 一张记忆卡的生命周期

```text
client logs ──► conversation_nodes ──► cards          (持久底账)
                                         ├── last-24  (当日近期层)
                                         ├── index    (夜间主题树与显著度)
                                         ├── midlayer (长期 digest 与图钉板)
                                         └── recall   (按需检索与原文下钻)
```

你在任意客户端聊完一段话，原始消息先经 adapter 收进追加式对话树（`conversation_nodes`）。后台顺着自然的话题转换把这件事切成一张事件卡（`Card`），按需分出公开摘要与本房私密记录并指回原始节点；话题还在继续时只微调末尾那张卡，前面落定的卡从此冻结不动。

卡片刚生成的头一天，会直接出现在白天持续刷新的 24 小时卡片列表和短摘要里。这期间重开会话接着聊，AI 醒来第一眼就能在常驻 Markdown 文件里接上刚发生的事。

跨过当天、汇入成百上千张旧卡后，夜里的后台任务先归并它身上的同义与长尾标签，再对全库从头重跑一遍递归 Leiden 聚类，把它挂上对应的主题枝条。每次全量重聚而不是在旧簇上打补丁，早期偏差就不会越滚越深，老记忆也能随新进展自然重新归队。

挂进主题簇的同时，系统按两把互不挤占的尺子给它打显著度（`salience`）：一把只看公开文本认项目决定与拐点，另一把单独认关系变化与严重危机。关键节点会被标亮；只要涉及私密正文，高亮就严格锁在原房间内。

往后的夜里，整理 agent（`curator`）读取远近景深分明的主题树快照，配合绑在永久 `card_id` 上的房间图钉板与只读 `./recall` 查证，从白纸状态重写长期背景 `digest.md`（不回喂旧稿，免得措辞僵化或误读传代）。这张卡只要推着主线动了，影响就会沉淀进常驻背景里。

哪怕过了大半年、早已退到远景，只要聊起相关话题，随时能用只读的 `recall`（CLI 或 MCP）按语义、关键词或 `--tag` 时间线把它捞出来——关键卡展开、日常卡折叠，还能下钻回最初的原话。也可按需开启 PreInvocation 实时召回钩子（`runtime_inject`），在本地检索命中相关旧卡时经防抖和单次 API 门控顺手注入精简的 `card_id`/标题指针（零重试、失败放行）。一旦被重新翻开，访问热度就会回升，下次夜间快照时自然浮回近景。

回头看这张卡走过的全过程，只有最开始落盘的原始对话树和事件卡是持久不变的底账。后面它怎么聚成树、怎么打分、怎么写进摘要和被检索，全是挂在 SQLite 表上互不耦合的派生层——想换算法随时推倒重算，底下的记忆永远不会坏。

## 代码与延伸阅读

顺着上面的生命周期，各环节对应的代码位置：

| 环节 | 代码入口 |
| --- | --- |
| 对话入库与切卡 | `src/*_adapter.py`, `src/tree_cards.py`, `src/gen_cards.py`, `src/pipeline.py` |
| 表结构与隐私收口 | `config/schema.sql`, `src/db.py`, `src/policy.py` |
| 夜间主题树与显著度 | `src/entity_resolve.py`, `src/graph.py`, `src/community.py`, `src/salience.py` |
| 24h 上下文与夜间整理 | `src/last24.py`, `src/treesnap.py`, `src/pins.py`, `src/curator.py`, `src/workbench.py` |
| 按需检索、实时注入与 MCP | `src/retrieval/`, `bin/recall.py`, `bin/runtime-inject.py`, `src/mcp_server.py` |

想细看背后的设计取舍、协议规格或日常维护：

- **当前系统**：[工程边界与设计取舍](ARCHITECTURE.md)、[SQLite 表分层地图](schema.md)（精确定义以 `config/schema.sql` 为准）、[外部对话树接入契约](docs/conversation-tree-contract.md)、[日常运维手册](skills/ops/SKILL.md)
- **后续与回溯**：[未来计划（Roadmap）](docs/roadmap.md)（尚未实现的设计草案）、[过往设计演变与实验记录](DESIGN-HISTORY/README.md)（历史归档，非当前规格）

## 安装与测试

安装由 coding agent 按步骤引导完成：把 [`skills/install/SKILL.md`](skills/install/SKILL.md) 交给 agent，它会检查本地环境、协助填写私有配置并逐项验收。所有会产生模型调用开销的任务默认关闭，确认无误后再按需开启。

运行测试套件：

```sh
python3 -m unittest discover -s tests -v
```

## License

代码采用 [PolyForm Noncommercial 1.0.0](LICENSE)；文档与媒体采用 [CC BY-NC-SA 4.0](LICENSE-DOCS.md)。
