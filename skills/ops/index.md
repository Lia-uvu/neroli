# 运维 · Index（Leiden 索引与显著度）

> 模块：`src/graph.py`、`src/community.py`、`src/embedding.py`、`src/entity_resolve.py`、`src/salience.py`。参数见 `config/settings.example.json`（`index` / `embedding`）。

## 命令

```sh
bin/cli.py --rebuild-index                              # 从 cards 重建实体、图、递归 Leiden、.npz 向量矩阵
<llm2jev-python> scripts/score_salience.py --force      # 全树重剥本地 Jev NONE-哨兵竞争并清理陈旧卡（默认 nightly_mode=full）
```

- 出卡后默认按 `index.rebuild_after_cards` 自动重建索引。
- `--rebuild-index` 收尾会零模型调用自动执行 `embedding.pack_vector_index()`，把 `.emb_cache/*.json` 打包成单份归一化 `float32` `.npz` 矩阵，供检索 `--mode auto/semantic` 点积加速。

## 关键行为与失败语义

- **全库合建一棵树**：图构建（`knn_k` 语义近邻 + 实体内 `entity_k` top-k 近邻，边序确定性排序）与递归 Leiden 对全库统一计算、每次从头重聚，不按房间拆图（设计与实测背景见 [ARCHITECTURE.md](../../ARCHITECTURE.md) 与 [DESIGN-HISTORY/experiments-and-audits.md](../../DESIGN-HISTORY/experiments-and-audits.md)）。
- **实体裁判 fail-closed、索引软降级**：`entity_resolve.py` 要求模型覆盖批内每个 tag；若单次回复合法但漏掉部分 tag，会自动仅对漏项局部补问最多 2 轮，仍缺项、重复或畸形 JSON 则整批硬失败（不把未覆盖 tag 写进 `tag_entity_map`），每次物理调用按 `entity_resolve_attempt*` 审计，索引本身仍照常完成而不阻塞出卡。
- **显著度夜间全树重剥**：`card_salience` 按 `card_id` 存储相对 `NONE` 哨兵的对数优势比与 `is_key`；未打分的刚入库新卡（`salience IS NULL`）在检索拼盘中受保底展示而不被折叠。`nightly.sh` 按 `salience.nightly_mode`（默认 `"full"`）在重聚类后跑一次全树 `--force` 重剥；`score_clusters` 开场一次性快照目标叶子并逐簇短事务提交，推理期间不持有 `ingest.lock.d`，全量完成后再原子清理已跌出有效叶簇的陈旧行。
