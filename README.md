# Neroli

English | [中文](README.zh-CN.md)

**A local-first long-term memory system for personal AI agents**

Neroli is a long-term memory system for personal AI agents backed by a single local SQLite database. Local disk easily holds years of conversation, so an agent never needs to truly forget—the real problem is handing the right memory to a finite context window at the level of detail the moment calls for.

It is built for one person working across several AI roles (configured as separate `rooms`, such as a coding partner and a daily companion). Because every room serves the same person, memories can be shared openly by default (`share`), while personal or room-specific context stays locked to its own room (`private`, enforced centrally in `src/policy.py`).

## Lifecycle of a memory

```text
client logs ──► conversation_nodes ──► cards          (durable floor)
                                         ├── last-24  (same-day context)
                                         ├── index    (nightly topic tree & salience)
                                         ├── midlayer (long-term digest & pin board)
                                         └── recall   (on-demand search & drill-down)
```

When you finish talking through something in any connected client, an adapter records the raw messages as immutable nodes in a local conversation tree (`conversation_nodes`). Rather than slicing transcripts every N turns, an LLM follows natural topic shifts to turn that completed exchange into an event Card—carrying a shared summary, an optional room-private note, and links back to the source nodes. If the topic keeps going, only the trailing Card adjusts its boundary; settled Cards freeze permanently.

For its first 24 hours, the new Card sits directly in the rolling daily list and short summary refreshed throughout the day. Start a new session an hour later, and the agent wakes up with that recent context already waiting in plain Markdown.

Once the Card ages into a growing archive of hundreds or thousands of past events, nightly jobs fold it into long-term structure. Noisy or one-off tags are canonicalized into entities, and the entire archive is re-clustered from scratch into a recursive Leiden topic tree—avoiding incremental warm-starts so early grouping errors never compound and older memories can regroup naturally as life moves on.

Inside its topic branch, the Card is scored for `salience` along two independent scales: one reads only shared text to spot project decisions and milestones, while the other flags relationship shifts and acute personal crises. Turning points stand out clearly, and any highlight involving private text stays locked to its own room.

On subsequent nights, a room's `curator` agent scans a multi-scale snapshot of that topic tree—where recent or room-lived branches stay sharp while distant cold branches fade into outline—alongside a per-room `card_id` pin board for multi-month threads and a read-only `./recall` sandbox for fact-checking. Working from a blank slate rather than editing yesterday's file, it rewrites `digest.md`, folding whatever moved a storyline forward into the agent's always-on background.

Months later, long after the Card has faded from active summaries, any related conversation can pull it back on demand through `recall` (CLI or MCP) via hybrid lexical/semantic search or cross-branch `--tag` timelines—unfolding key Cards, collapsing routine ones, and drilling down to verbatim source messages when exact words matter. An optional PreInvocation hook (`runtime_inject`) can also surface brief `card_id`/headline pointers automatically when local recall spots a relevant older Card (debounced, single-shot API gate, fails open). Opening a Card bumps its access heat, warming that branch back into focus in the next nightly snapshot.

Looking back across that entire path, only the initial conversation tree and the event Cards are permanent state. Everything that happens to a Card afterward—clustering, salience, digests, search—lives in decoupled, rebuildable SQLite layers, so you can swap models or redesign upper algorithms anytime without putting stored memories at risk.

## Code and documentation

Where each step of that lifecycle lives in the repository:

| Step | Entry points |
| --- | --- |
| Ingest & Card slicing | `src/*_adapter.py`, `src/tree_cards.py`, `src/gen_cards.py`, `src/pipeline.py` |
| Schema & visibility | `config/schema.sql`, `src/db.py`, `src/policy.py` |
| Nightly tree & salience | `src/entity_resolve.py`, `src/graph.py`, `src/community.py`, `src/salience.py` |
| 24h context & curation | `src/last24.py`, `src/treesnap.py`, `src/pins.py`, `src/curator.py`, `src/workbench.py` |
| Search, runtime inject & MCP | `src/retrieval/`, `bin/recall.py`, `bin/runtime-inject.py`, `src/mcp_server.py` |

For deeper design rationale, contracts, and day-to-day maintenance:

- **Current system**: [Engineering boundaries & trade-offs](ARCHITECTURE.md) (Chinese), [SQLite schema map](schema.md) (`config/schema.sql` is canonical), [Conversation-tree adapter contract](docs/conversation-tree-contract.md), and [Operations runbook](skills/ops/SKILL.md)
- **Future plans & archive**: [Roadmap](docs/roadmap.md) (planned work, not yet implemented) and [Design history & experiments](DESIGN-HISTORY/README.md) (past iterations and empirical audits, not current specs)

## Setup and testing

Installation is guided by a coding agent rather than a fixed setup wizard. Hand [`skills/install/SKILL.md`](skills/install/SKILL.md) to your agent; it checks prerequisites, walks through private configuration, and verifies each stage. Any scheduled task that incurs model cost starts disabled until you explicitly turn it on.

Run the test suite:

```sh
python3 -m unittest discover -s tests -v
```

## License

Code: [PolyForm Noncommercial 1.0.0](LICENSE). Documentation and media: [CC BY-NC-SA 4.0](LICENSE-DOCS.md).
