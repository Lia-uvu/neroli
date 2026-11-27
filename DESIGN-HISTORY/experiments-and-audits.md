# 实验与语料审计记录

> 本文归档驱动部分架构决策的实测数据与实验结论，供回溯背景使用；当前系统行为以 [ARCHITECTURE.md](../ARCHITECTURE.md)、[schema.md](../schema.md) 和源码为准。

---

## 1. 显著度竞争剥离与 LOO 因果增益实验（2026-11-26）

### 1.1 `NONE` 哨兵零和竞争（已落地为 `src/salience.py` / `card_salience`）

- **问题**：本地 4B 模型逐卡打分存在明显的“客气偏置”和“尾部偏置”，固定 `Top-K` 或固定阈值很难区分真正的关键转折和日常流水账。
- **做法**：把一条叶簇里的未剥离卡片与哨兵选项 `NONE`（“剩余卡片无明显关键转折点”）放进同一个 `choice` softmax 池里零和竞争；每轮剥离概率最高的卡并记 `is_key = 1`，直到 `P(NONE) >= max(P(card))` 自动停止；所有卡记相对哨兵的对数优势比 `salience = log(P(card) / P(NONE))`。
- **MLX KV 前缀缓存实测**（20 簇隔离基准，与无缓存基线 `is_key F1 = 1.0000`、`20/20` 簇完全一致）：
  1. 限制 MLX Metal buffer cache 上限（默认 `64 MB`），常驻显存从 `~11.5 GB` 降至 `~2.48 GB`（释放后 `~2.26 GB`）；
  2. Prefix 与中间 token 只跑 transformer backbone，仅对最后一个 token 投影 `lm_head`，省去全序列词表投影峰值；
  3. 每轮通过不可变 `(keys, values, offset)` 引用恢复 `KVCache` 与浅恢复 `ArraysCache` 替代 `copy.deepcopy`，并在 `finally` 中释放 suffix 计算图；
  4. 复用 `mlx_lm.load()` 的 tokenizer 并缓存簇级模板后缀，20 簇平均耗时约 `~1.7 秒/簇`（空闲基准提速 `1.49×`）。

### 1.2 留一法后向因果增益（LOO Causal Gain，未做单卡落地）

- **实验方法**：用本地 Qwen3.5-4B 原生 token log-prob 测算删除卡片 `i` 后，后续卡片每 100 token 的 NLL 增量。
- **观察结果**：
  - **真因果推进线**（项目/观念演进类事件线）会出现多张大正增益卡（核心转向节点删掉后，后续片段困惑度上升 `+11 ~ +31`），偏题插曲呈明显负值（`-28.57`）。
  - **松散日常碎片线**虽然话题相近、聚在一簇，但彼此独立、缺乏前后因果依存，LOO 增益全员为负（`-1.9` 到 `-45.7`）。
- **结论**：单卡粒度易受文风切换干扰、对末卡盲视，且算力开销是哨兵竞争的 3–4 倍，因此不用于线上单卡打标；其价值在于未来做事件树压缩时，作为零 prompt 的**事件线属性判别器**（区分值得压成浓缩元卡的闭环因果线与不该强压的松散日常线，见 [roadmap.md](../docs/roadmap.md)）。

---

## 2. Claude Code 语料结构审计（驱动 `neroli-conversation-tree-v1` 边界）

在不打印对话正文的前提下，对历史 Claude Code 日志做了全量结构扫描：

- **规模**：625 个 JSONL 文件，77,976 条有效记录，45,391 个独立 UUID 节点。
- **重放与跨文件**：存在 7,073 组重复出现的 UUID（10,541 次重复出现），其中 6,306 组跨多个 session 容器文件；便携正文、时间戳、角色和 provider/model 均无冲突。
- **显式生命周期边**：仅 1 个 UUID 存在父节点差异（重放将其挂到了 compaction summary 下，原非压缩父节点稳定）；另检出 28 次成功 API retry（错误与回复记为原始兄弟节点）、24 个仍挂在错误节点上的 retry stop hook，以及 11 个带权威 `logicalParentUuid` 的 `compact_boundary`。这 63 条显式生命周期边均可不读正文直接归一化。
- **结论**：原生 `sessionId` / 文件只是 adapter 侧的来源记录，不适合作为 Neroli 里的节点归属边界；重放去重与 retry/compaction 归一化由 Claude Code adapter 在入库前完成，Neroli 树层本身保持来源无关的单父森林模型。
