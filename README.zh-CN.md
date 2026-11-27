# Neroli

[English](README.md) | 中文

**本地运行的 AI 长期记忆系统**

Neroli 把不同来源的对话整理成事件卡存进本地 SQLite，再在上面挂可重建的索引、近期摘要和只读检索工具。出发点很直接：没必要让模型真的忘掉什么事，关键是在需要的时候把合适清晰度的记忆递给它。

## 整体分层

```text
外部对话来源 (adapters)
  -> 对话树 (conversation_nodes + observations)   # 稳定存储层
       -> 事件卡 (cards + card_nodes)             # 稳定存储层
            |-> 索引与打分 (FTS / 实体 / Leiden 聚类树 / salience)
            |-> 消费与产出 (last-24 / 可选 midlayer / recall CLI & MCP)
```

- **底层稳定，上层可换**：原始对话树和事件卡长期稳定；聚类、显著度打分、摘要和检索都在上层，随时可以重算或替换算法。
- **模块解耦**：各业务模块不互相 `import`，只通过同一个 SQLite schema 交互；可见性过滤统一收口在 `src/policy.py`。
- **面向个人本地多 AI 场景**：同一个人的几个 AI（不同 `room`）共用一套记忆库，按 `share` / `private` 区分共享与私有内容。

## 文档导航

当前系统（平时干活只看这里）：

- [系统设计](ARCHITECTURE.md) — 整体架构、数据流与工程取舍
- [SQLite Schema](schema.md) — 表分层地图（精确字段以 `config/schema.sql` 为准）
- [外部接入契约](docs/conversation-tree-contract.md) — `neroli-conversation-tree-v1` 与 History 渲染契约
- [运维手册](skills/ops/SKILL.md) — 各模块常用命令、运行环境与事故记录

未来计划（尚未实现）：

- [Roadmap](docs/roadmap.md) — Phase 2 过渡表清理与后续事件树压缩蓝图

过往思路与实验记录（仅作回溯，不是当前规格）：

- [设计历史与实验记录](DESIGN-HISTORY/README.md) — v1、v2 演变及实测/审计记录

## 安装与测试

安装通过 coding agent 引导完成：把 [`skills/install/SKILL.md`](skills/install/SKILL.md) 交给 agent，它会完成环境检查、私有配置填写和分阶段验收。所有产生模型开销的开关默认关闭，需显式开启。

运行测试：

```sh
python3 -m unittest discover -s tests -v
```

## License

代码采用 [PolyForm Noncommercial 1.0.0](LICENSE)；文档与媒体采用 [CC BY-NC-SA 4.0](LICENSE-DOCS.md)。
