# Neroli Agent Map

Public repository (`Lia-uvu/neroli`). Never commit local paths, secrets, `.env`, `config/rooms.json`, `config/settings.json`, `*.local.md`, `skills/design/`, or private persona files. Never touch live `data/` or launchd jobs during refactors or tests (restarting an affected daemon's launchd service *after* a verified change to load the new code is fine).

## 1. Architecture Grid (7 Horizontal Domains × 3 Vertical Layers)

Horizontal domains isolate pipeline stages (no cross-domain imports except `search -> embedding` and `runtime_inject -> retrieval`, enforced by `tests/contracts/test_architecture_invariants.py`). Vertical layers isolate side effects so dependencies flow strictly downward:

| Vertical Layer | Modules | Rule |
|---|---|---|
| **Green · `PURE_CORE` (black-box)** | `entity_resolve_core`, `memory_types`, `salience_core`, `submitcheck`, `summarycheck`, `timefmt`, `treesnap_core` · pure submodules: `retrieval/render.py`, `retrieval/types.py`, `runtime_inject/core.py` | Pure computation/formatting. Forbidden to import `db`, `policy`, `model`, `workbench`, `tree_topology`, any domain/orchestrator, or `sqlite3`/`urllib`/`http`/`requests`/`httpx`/`socket`/`subprocess`. Safe to rewrite as a black box against I/O contracts. |
| **Red · `INFRA_CORE` (high-risk I/O)** | `config`, `db`, `policy`, `model`, `workbench`, `tree_topology` | Single exits for configuration, SQLite/migrations, privacy visibility, LLM/network calls, sandboxed runs, and raw tree topology. Strictly forbidden to import any domain or orchestrator module. |
| **Gray · `ORCHESTRATORS` & Domain Glue** | Orchestrators: `cli`, `pipeline`, `card_queue`, `outputs` | Wire `INFRA_CORE` and `PURE_CORE` together. Keep thin; extract pure logic into `PURE_CORE` when modifying fat modules. |

Horizontal business domains:

1. **`ingest`** (`agy_adapter`, `claude_ai_adapter`, `claude_code_adapter`, `kelivo_adapter`, `loaders`, `incremental`) — Normalize client logs into immutable `conversation_nodes` + observations.
2. **`card_gen`** (`gen_cards`, `tree_cards`) — Plan tree windows and turn conversations into persona-voiced event cards.
3. **`index`** (`embedding`, `entity_resolve`, `graph`, `community`, `salience`) — Embed cards, resolve entities, run Leiden clustering, and score per-leaf salience.
4. **`context`** (`context`, `last24`, `summarycheck`) — Build `cards-last-24.md` and `summary-last-24.md`.
5. **`midlayer`** (`treesnap`, `curator`, `submitcheck`, `tempo`, `pins`) — Render multi-scale tree snapshots, maintain pins, and rewrite `digest.md` from scratch.
6. **`search`** (`retrieval`, `history`, `mcp_server`) — Hybrid recall, platter rendering, room-owned history lookup, and MCP tool server.
7. **`runtime_inject`** (`runtime_inject`) — PreInvocation hook, UDS daemon, co-occurrence expansion, mute filtering, and Jev log-odds gating.

## 2. Two-Tier Tests

- **Locked layer (`tests/contracts/`)**: High-bar invariants (`test_architecture_invariants.py`, `test_policy.py`, `test_locking.py`, `test_conversation_tree_contract.py`, `test_unified_pool.py`, `test_source_independence.py`, `test_turns_watermark.py`, `test_smoke_pipeline.py`). **Never delete or weaken existing assertions** to make a change pass.
- **Free layer (all other `tests/*/` dirs)**: Add freely for new features and bug fixes; treat implementation-coupled tests as disposable during dedicated cleanup refactors.

## 3. Red / Green Change Policy & Local Gate

Red-zone paths (require independent read-only Verify review of `git diff` before merging):
- `src/db.py`, `src/policy.py`, `src/config.py`, `src/model.py`, `src/workbench.py`, `src/tree_topology.py`
- `migrations/`
- `tests/contracts/`
- `.gitignore`, `bin/gate.sh`, `scripts/check_gate.py`, `.github/workflows/`, `.githooks/`

Always run the local gate before pushing or merging (hard-enforced by local hooks):

```sh
./bin/gate.sh          # diff-routed tests + risk report + stamp
./bin/gate.sh --full   # force full test suite
```

When red-zone files change, obtain an independent read-only Verify review of `git diff` following [docs/verify-rubric.md](docs/verify-rubric.md) and stamp the red-zone content hash (unchanged red-zone hashes are cached and skip re-review):

```sh
python3 scripts/check_gate.py --stamp-verify --note "<summary>"
```

`scripts/check_gate.py --check-ready` verifies both the gate pass stamp and (when red-zone files changed) the independent Verify stamp.

## 4. Base Capabilities Index

Pointing only — inspect each module's `__all__` and top signatures directly rather than copying APIs here:

| Need | Module | Key constraint |
|---|---|---|
| SQLite connection & jieba query tokenization | `src/db.py` | Read-only consumers open `mode=ro` + `PRAGMA query_only=ON` |
| Room visibility SQL / card redaction | `src/policy.py` | Never hand-write visibility SQL |
| Settings & room config | `src/config.py` | Never commit local config or secrets |
| LLM API calls & model profiles | `src/model.py` | Keep all calls audited |
| Keyword / hybrid card search | `src/retrieval/search.py` | Always pass `policy.View` |
| Yes/No log-odds scoring | `src/salience_core.py` | Pure function, zero I/O |

## 5. Isolated Business Domains & Refactoring Taste

Business domains are the isolation boundaries (max 2 levels: top-level domain package + flat internal modules). External callers import only the domain's `__init__.py` public surface; cross-domain boundaries are enforced by `tests/contracts/test_architecture_invariants.py`.

Refactoring taste (for both working agent and independent structure reviewer):
- Trade off persistence vs on-the-fly computation by long-term total cost and evolution consequences, not rigid dogma.
- New concepts with independent state, algorithms, or dataflow get their own module instead of appending to an already-large file.
- Keep pure logic strictly separated from I/O glue.
- Prefer clean structural splits over minimal-diff glue patches.
- Inside an isolated domain whose external contract stays unchanged, make local refactoring decisions autonomously; pause to discuss with Lia when a new feature grows an independent business surface or a module starts mixing unrelated responsibilities.
- Do not pursue structural symmetry across domains or split cohesive files by line count; only promote a domain into a multi-file package when it holds genuinely independent subsystems — small domains should stay 1–2 flat files.
- In tests, prefer parameter injection or mocking at true external I/O boundaries (e.g. `urllib.request.urlopen`, `config.load`) rather than hardcoding `patch(...)` paths through internal domain submodules.
- When writing LLM prompts, treat the model like a peer colleague rather than a rigid classifier: briefly explain the goal and how the mechanism works so it has context for what it is doing, then leave judgment to it instead of prescribing step-by-step rules or exclusion checklists (same rationale as [ARCHITECTURE.md](ARCHITECTURE.md) §7).
