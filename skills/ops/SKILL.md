---
name: neroli-ops
description: Operate and maintain an existing Neroli installation. Use for running or configuring the pipeline; inspecting production state; backups, locks, migrations, scheduling, and incidents; tuning modules; or editing implementation and operational procedures. Route to the smallest relevant ops note, and use neroli-design first when deterministic behavior or a long-lived boundary may change.
---

# Neroli OPS — instructions for the maintaining agent

You are a coding agent maintaining an existing Neroli install. Start here when the user asks to run the pipeline, tune behavior, troubleshoot output, or change a module.

## Rules

1. Read only the smallest relevant module note first; do not load the whole ops set unless the task crosses module boundaries.
2. For passwords, API keys, and authorization prompts, stop and call the user instead of trying increasingly indirect workarounds.
3. Do not call Claude or any other paid model/agentic CLI unless the user has explicitly allowed that action for this task.
4. Before finishing, inspect the diff. If behavior, architecture, schema, contracts, configuration,
   or an operational procedure changed, update the owning documentation and tests in the same pass.

## Route by module

| Module | Read | Command keywords |
|---|---|---|
| Ingest | [ingest.md](ingest.md) | `bin/cli.py ingest`, `--ingest-only`, Claude.ai import |
| Card Gen | [card-gen.md](card-gen.md) | `bin/cli.py cards`, `--process-existing`, `--auto-cards`, models, prompts |
| Index | [index.md](index.md) | `bin/cli.py index`, `--rebuild-index`, Leiden, embeddings |
| Context | [context.md](context.md) | `bin/cli.py last24`, `--rebuild-cards`, `--summarize-last24`, last-24 |
| Search | [search.md](search.md) | `bin/recall.py`, `bin/neroli-mcp.py`, `src/retrieval/` |
| Midlayer | [midlayer.md](midlayer.md) | `bin/cli.py curate`, `--curate-snapshot`, `--curate-dry-run`, tree snapshots, per-room switches |
| Cross-module / runtime | [common.md](common.md) | `bin/cli.py config validate`, launchd, `logs/`, migrations, backups, file layout |
| Health check / incidents | [incidents.md](incidents.md) | `bin/status.sh`, `logs/`, silent failures, 事故复盘 |
| Schema | [../../schema.md](../../schema.md) | 表分层地图与数据不变量（列名以 `config/schema.sql` 为准） |

## What to edit

| Change | Edit | Ops note |
|---|---|---|
| Card prompt | `prompts/gen-cards-prompt.md` inside the code block | [card-gen.md](card-gen.md) |
| Agent persona | `prompts/personas/<room>.md` | [card-gen.md](card-gen.md) |
| Night curator prompt / room persona | `prompts/night-curator.md` + `prompts/personas/<room>.md` | [midlayer.md](midlayer.md) |
| Thresholds, clustering, context parameters | `config/settings.json` | Relevant module note |
| Add a room or source | `config/rooms.json` + `bin/cli.py config validate` | [common.md](common.md) |
| Card-generation logic | `src/gen_cards.py` | [card-gen.md](card-gen.md) |
| Clustering / index behavior | `src/graph.py`, `src/community.py`, etc. | [index.md](index.md) |
| Search behavior | `src/retrieval/` + `bin/recall.py` + `src/mcp_server.py` | [search.md](search.md) |
| `cards-last-24.md` / `summary-last-24.md` behavior | `src/context.py` + `src/last24.py` | [context.md](context.md) |
| Night tree snapshots, digests, outputs | `src/treesnap.py`, `src/curator.py`, `config/rooms.json` (`outputs`) + `config/settings.json` (`midlayer`) | [midlayer.md](midlayer.md) |
| SQLite connections, ingest writes, FTS, audit | `src/db.py` | [common.md](common.md) |
| Visibility policy (`View`, R1/R2 SQL & Python rules) | `src/policy.py` | [search.md](search.md) |

For the module boundary map, read [../../ARCHITECTURE.md](../../ARCHITECTURE.md). For schema details, read [../../schema.md](../../schema.md).
