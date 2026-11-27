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
