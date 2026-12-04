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

## Non-obvious edit targets

- Card prompt: `prompts/gen-cards-prompt.md` (edit inside the code block) — see [card-gen.md](card-gen.md).
- Agent persona: `prompts/personas/<room>.md` — see [card-gen.md](card-gen.md) / [midlayer.md](midlayer.md).
- Rooms / sources / thresholds: `config/rooms.json` (run `bin/cli.py config validate`) & `config/settings.json` — see [common.md](common.md).

For module boundaries, read [../../ARCHITECTURE.md](../../ARCHITECTURE.md). For schema invariants, read [../../schema.md](../../schema.md).
