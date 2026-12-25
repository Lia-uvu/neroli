# Neroli 工程边界与设计取舍

[README](README.zh-CN.md) 顺着一张记忆卡从入库到唤醒的生命周期，讲了系统平时怎么转起来。这篇文档接着往下讲支撑这条生命周期的工程边界：每个环节面对什么实际矛盾、放弃了什么表面更顺手的做法，以及靠哪些不变量兜底。（表字段细节见 [schema.md](schema.md)，历史实测数据见 [DESIGN-HISTORY/](DESIGN-HISTORY/README.md)。）

## 1. 单库合建一棵树，权限收口在一处

一个人同时用几个 AI 房间（`room`）时，如果按房间拆成独立的数据库，跨房间的关联经历就永远串不到一条线索上；但如果照搬多租户系统的复杂权限，又完全超出了个人本地场景的必要。

因此全库所有卡片合建同一棵主题树，只在数据可见性上划出最薄的一道边界：原始对话与历史浏览严格归本房私有，事件卡只分跨房共享（`share`）和仅本房可见（`private`）两档。

为了防止过滤条件散落在各个业务查询里漏改，所有可见性 SQL 判断统一收口在 [src/policy.py](src/policy.py)。其他模块只传一个当前视角（`View`），读取或检索时再按视角切出该房间能看到的那部分树。

## 2. 原文树不绑客户端状态，业务模块只认 SQLite 表

不同聊天软件记录分支、重试和上下文压缩的方式千差万别。如果把某个客户端界面里的“当前激活分支”或“已放弃分支”写进节点状态，底层存储就会和特定前端绑死。

所以在存储契约（[docs/conversation-tree-contract.md](docs/conversation-tree-contract.md)）里，`conversation_nodes` 只存不可变的原始消息节点和单父边；客户端光标与归档根单独作为追加事实写进 `conversation_observations`，只供历史浏览高亮路径，不影响出卡水位。

目前原生对话树切换已完成前两步，早期遗留的 `turns` 等过渡表待短期观察后统一清理（见 [docs/roadmap.md](docs/roadmap.md)）。

往上的业务模块之间也守着同样的解耦边界：六个横向业务域之间禁止互相 `import`（仅保留 `search -> embedding`），纵向则按纯核（`PURE_CORE`）、基础设施（`INFRA_CORE`）和编排层严格单向依赖，由 `tests/contracts/test_architecture_invariants.py` 与 `./bin/gate.sh` 门禁守住（模块网格见 [AGENTS.md](AGENTS.md)）。各模块各自只读写自己负责的表，统一由顶层的 [src/cli.py](src/cli.py) 和 [src/pipeline.py](src/pipeline.py) 编排，任何上层算法随时可以停掉或重写，不会牵连底层已存的节点与卡片。

## 3. 带房间视角切卡，靠“冻结旧卡 + 先记后替”防写坏

出卡（以及下游的摘要和夜间整理）都没有采用冷冰冰的“客观第三方”口吻，而是带着归属房间的 `persona` 去写（[src/tree_cards.py](src/tree_cards.py)、[src/gen_cards.py](src/gen_cards.py)）。同一段聊天，写代码的搭档需要记住根因和接口约定，日常陪伴的伙伴留心的是情绪和生活脉络，客观中立反而会把两边真正在意的信息磨平。

调大模型出卡既有成本，也怕模型偶发抽风把写好的记忆冲掉。所以系统按时间窗口攒批时，前面已经落定的旧卡一律冻结，每次只把最后一张尾卡连同交界处的新对话重新喂进去微调边界；每次物理调用先留原始记录，只有新输出完整解析校验通过后，才会替换旧尾卡。

## 4. 宁可每晚从头重聚，也不让增量偏差越滚越深

卡片标签最初是自由生成的，混着大量同义词和只出现一次的长尾词（`df=1`），直接连边会把同一主题撕碎。[src/entity_resolve.py](src/entity_resolve.py) 先结合上下文做向量重排与长尾归并，再由 [src/graph.py](src/graph.py) 和 [src/community.py](src/community.py) 结合语义近邻与稀有实体共现构图，递归跑 Leiden 聚类。

这里放弃了看似更省算力的增量热启动，坚持每晚对全库从头重算。原因很实在：增量聚类会把早期数据少时的划分偏差一路锁死并放大；每晚白纸重聚让系统自带自愈能力，旧卡片能随着后续事情的发展自然重新归队。也因为 `cluster_id` 每晚都会重编，所有需要跨夜留存的标记都统一绑在永久的 `card_id` 上。

叶簇内的显著度打分（[src/salience.py](src/salience.py)）同样避开了“单尺零和竞争”的坑，拆成两条正交轴：公开里程碑轴只看 `headline` 与 `share`，防止私密细节把一张卡顶成跨房高亮。

另一条关系转折与严重危机轴允许读 `private`，既保证反复出现的危机不会被当成“日常重复”压低，也把凡是涉及 `private` 正文的高亮（`key_scope`）严格锁回本房间。

## 5. 既不回嚼旧摘要，也不在白纸重写时丢掉长线

常驻上下文在短期和中长期各解决一个具体的注意力问题。最近 24 小时（[src/last24.py](src/last24.py)）除了按时间列出完整可见底表 `cards-last-24.md`，还在上面多垫了一层 `summary-last-24.md`——实测小模型背着长设定文档直接扫几十张零散卡片时很容易走神，先给一层短摘要能明显稳住注意力。

到了跨周跨月的 `digest.md`，最容易踩的坑是把昨天的旧摘要喂给模型做增量修改：用不了几轮措辞就会僵死，某次偶然的误读也会像传话游戏一样永远留在里面。因此 [src/curator.py](src/curator.py) 每次只拿房间 `persona`（及可选的静态 `curator_context`），一律从白纸重写。

为了让白纸重写既看得见全局重点、又不漏掉慢热长线，系统用两样东西打配合：[src/treesnap.py](src/treesnap.py) 生成房间视角的多尺度树快照（近期、本房亲历、密集爆发或刚被翻阅的枝条清晰展开，冷门远景虚化，并用快照差值标出新卡以支持 `nightly_interval_days` 隔天调度）。

另一件是每房间一块绑在 `card_id` 上的独立图钉板（[src/pins.py](src/pins.py)），只记轻量指针与简短进展，在共享 token 预算下盯住跨月主线和重要承诺。

此外，`last24` 和 `curator` 都通过 agent harness 放进临时只读工作台（[src/workbench.py](src/workbench.py)）运行，拿不准背景时可调 `./recall --readonly` 查证旧卡，通过提交校验后才落盘。凡是改写持久化或对外结果的步骤遇异常一律放弃写入保原状，非关键环节（如向量暂不可用时退回词法检索）则平滑降级。

## 6. 昼夜分班与四维配置切分

日常运行按延迟和开销切成两班（轮询与锁见 `bin/` 与 [skills/ops/SKILL.md](skills/ops/SKILL.md)）：白天只跑收新节点、尾窗出卡、增量索引与 24 小时刷新；全库实体归并、Leiden 重聚、跨房向量补齐、不占写库锁的 `salience` 推理以及到期的 `midlayer` 整理全部归到夜里。

白天刚出的新卡有 `last-24` 兜底，在按需检索（[bin/recall.py](bin/recall.py) / [src/mcp_server.py](src/mcp_server.py)）里未打分新卡也默认保留展开，因此不需要白天高频重刷显著度。

落到 `config/rooms.json` 和 `config/settings.json` 里，整套系统的开关被拆成四个彼此独立的概念，改一处不会牵动其余部分：

- **Room**：AI 角色视角，定义工作目录、`persona` 与隐私视角，不绑定具体客户端。
- **Source**：外部日志接入规则，指定 adapter、归属 `room`、监听方式与出卡门槛，方便区分高信噪比聊天与高频命令行日志。
- **Output**：按房间独立开关的常驻产出与实时注入（`cards_last24`、`last24_summary`、`midlayer`、`runtime_inject`；其中 `runtime_inject` 走单次低延迟门控且失败放行，只吐精简指针以控制注入开销与误扰）。
- **ModelProfile**：封装模型与调用通道（CLI / API / Ollama），出卡、摘要、实体裁判与夜间整理按名取用，换模型不改代码。
