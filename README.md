# Neroli

English | [中文](README.zh-CN.md)

**A local-first long-term memory system for AI agents**

Neroli turns conversations from multiple sources into durable event Cards in a local SQLite database, then builds rebuildable indexes, short-term summaries, and read-only recall tools on top. The goal is simple: keep everything instead of forcing models to forget, and surface the right level of detail when it is needed.

## How it is layered

```text
source adapters
  -> conversation tree (conversation_nodes + observations)   # durable store
       -> event Cards (cards + card_nodes)                   # durable store
            |-> derived index (FTS / entities / Leiden tree / salience)
            |-> consumption (last-24 / optional midlayer / recall CLI & MCP)
```

- **Stable storage, replaceable algorithms.** Raw conversation trees and event Cards are durable; indexing, salience scoring, summaries, and retrieval sit on top and can be rebuilt or swapped without touching stored memory.
- **Module isolation.** Modules communicate only through the SQLite schema rather than importing each other, with visibility rules centralized in `src/policy.py`.
- **Single-user, multi-AI friendly.** Designed for personal local setups where multiple AI rooms share one archive with simple `share` / `private` boundaries.

## Key design choices

- **Topic-boundary Cards over fixed chunks.** Models group dialogue along natural event shifts into Cards linked back to `conversation_nodes`, updating only the trailing boundary window so settled history stays frozen.
- **Stateless nightly rebuilds.** Entity resolution (`entity_resolve.py`) and recursive Leiden clustering (`graph.py`, `community.py`) rebuild from scratch each night instead of incremental warm-starts, preventing early clustering drift from compounding.
- **Dual-axis, privacy-scoped salience.** Separates public milestones (`headline`/`share` only) from relationship pivots and crises (`private`-aware), so private context never leaks across rooms via shared highlights.
- **Agentic curation with a read-only `recall` harness.** Rather than feeding a stale summary back into itself, `curator.py` rewrites each room's `digest.md` from a multi-scale tree snapshot (`treesnap.py`), a per-room `card_id` pin board (`pins.py`), and active `./recall` verification.

## Codebase map

| Layer | Key modules | Responsibility |
| --- | --- | --- |
| Ingest & Cards | `src/tree_cards.py`, `src/gen_cards.py`, `src/pipeline.py` | Normalize source trees, batch trailing windows, generate `share`/`private` Cards |
| Policy & DB | `src/policy.py`, `src/db.py`, `config/schema.sql` | Centralized room/visibility SQL filters and SQLite schema |
| Derived index | `src/entity_resolve.py`, `src/graph.py`, `src/community.py`, `src/salience.py` | Entity canonicalization, similarity graph, recursive Leiden tree, dual-axis salience |
| Short & mid-term | `src/last24.py`, `src/treesnap.py`, `src/pins.py`, `src/curator.py` | 24h summaries, multi-scale tree snapshots, per-room pin board, nightly digest |
| Retrieval & MCP | `src/retrieval/`, `src/mcp_server.py`, `bin/recall.py` | Hybrid lexical/semantic search, cross-branch `--tag` timelines, compact MCP output |

## Documentation

Current system (read these when working on the codebase):

- [Architecture](ARCHITECTURE.md) — system design, layering, and engineering trade-offs (Chinese)
- [SQLite schema](schema.md) — table map and invariants (`config/schema.sql` is canonical)
- [Conversation-tree contract](docs/conversation-tree-contract.md) — external source adapter & History contract
- [Operations](skills/ops/SKILL.md) — module runbooks, launchd/locks, and incident log

Planned work (not yet implemented):

- [Roadmap](docs/roadmap.md) — Phase 2 legacy table cleanup and future tree compaction

Archived context (past iterations and empirical notes, not current specs):

- [Design history](DESIGN-HISTORY/README.md) — v1, v2, and experiment/audit records

## Running and testing

Installation is agent-assisted rather than a fixed wizard. Hand [`skills/install/SKILL.md`](skills/install/SKILL.md) to a coding agent; it checks prerequisites, sets up private config, and verifies each checkpoint. Tasks that incur model cost start disabled until explicitly enabled.

Run the test suite:

```sh
python3 -m unittest discover -s tests -v
```

## License

Code: [PolyForm Noncommercial 1.0.0](LICENSE). Documentation and media: [CC BY-NC-SA 4.0](LICENSE-DOCS.md).
