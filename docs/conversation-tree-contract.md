# Conversation Tree Adapter Contract (`neroli-conversation-tree-v1`)

This document defines the boundary between external source adapters and Neroli's canonical conversation-tree store, plus the History rendering contract built on top of it.

```text
source harness logs
  -> adapter-normalized source facts (neroli-conversation-tree-v1)
  -> Neroli conversation tree (conversation_nodes + conversation_observations)
  -> Card generation and History rendering
```

## 1. Responsibility split

| Concern | Source adapter | Neroli tree layer | Downstream (Card Gen / History) |
|---|---|---|---|
| **Node identity** | Supply stable `native_node_id` within `(source, room)`; keep native session/file membership in adapter provenance | Namespace and store immutable nodes | Reference canonical node IDs via `card_nodes`; do not invent parallel transcript IDs |
| **Message content** | Preserve user/assistant text, role, and timestamp unchanged | Validate and persist portable text blocks | Read eligible nodes for Card generation or display |
| **Structure** | Normalize each node to at most one authoritative `native_parent_node_id` (resolving source-specific replay/retry/compaction bookkeeping) | Persist a plain forest of roots and single-parent edges; reject cycles or missing parents | Traverse ancestor paths for context and uncovered branch tails for Card generation |
| **UI branch state** | Do not encode runtime UI state as tree node status | Store no main/active/preferred/abandoned flags on nodes | Treat all captured branches equally during Card generation |
| **Observations** | Optionally emit `cursor` or `archive-root` facts (`native_context_id`, `native_node_id`, `observed_at`) | Store append-only in `conversation_observations`; never write `turns` or advance Card watermarks | History uses `cursor` to highlight a path and `archive-root` to group archive roots; Card Gen ignores observations |
| **Shared prefixes** | Reuse stable `native_node_id` instead of duplicating shared history | Deduplicate identical replay; hard-fail conflicting content or parent | Reuse ancestors as read-only context; do not re-trigger Card Gen solely for shared ancestors |
| **Non-chat records** | Emit `tool` / `checkpoint` / `event` skeletons only when needed to keep parent chains intact; keep raw payloads in native logs | Store structural skeletons without importing private payload schemas | Skip non-message nodes when counting completed conversation rounds |
| **Room authorization** | Submit the configured `room` the adapter served | Validate `(source, room)` against `config/rooms.json -> sources`; never remap or auto-create rooms | Apply local visibility rules through `src/policy.py` |

## 2. Envelope format

```json
{
  "format": "neroli-conversation-tree-v1",
  "source": "pi",
  "room": "main",
  "nodes": [
    {
      "native_node_id": "entry-17",
      "native_parent_node_id": null,
      "occurred_at": "2026-08-02T14:20:00Z",
      "kind": "message",
      "source_type": "message",
      "message": {
        "role": "user",
        "content": [
          {"type": "text", "text": "A source message, unchanged."}
        ]
      }
    },
    {
      "native_node_id": "entry-18",
      "native_parent_node_id": "entry-17",
      "occurred_at": "2026-08-02T14:20:02Z",
      "kind": "event",
      "source_type": "thinking_level_change"
    },
    {
      "native_node_id": "entry-19",
      "native_parent_node_id": "entry-18",
      "occurred_at": "2026-08-02T14:20:05Z",
      "kind": "message",
      "source_type": "message",
      "message": {
        "role": "assistant",
        "content": [
          {"type": "text", "text": "A source reply, unchanged."}
        ],
        "provider": "provider-name",
        "model": "provider/model-name"
      }
    }
  ],
  "observations": [
    {
      "native_context_id": "pi-session-123",
      "kind": "cursor",
      "native_node_id": "entry-19",
      "observed_at": "2026-08-02T14:20:06Z",
      "payload": {"runtime": "pi"}
    }
  ]
}
```

### Envelope fields

- `format`: must be `"neroli-conversation-tree-v1"`.
- `source`: stable adapter namespace.
- `room`: explicitly configured room name; Neroli validates `(source, room)` against `config/rooms.json -> sources` and rejects unauthorized pairs.
- `nodes`: additive, idempotent upsert batch (full tree or newly observed nodes only). Omitting previously ingested nodes does **not** delete them.
- `observations`: optional array (defaults to `[]`).

### Node rules

- `native_node_id`: stable within `(source, room)`. Scope session-local upstream IDs before submission if needed.
- `native_parent_node_id`: normalized single parent ID, or `null` for a root. After a batch commits, every non-root parent must exist in the same `(source, room)` forest and the forest must be acyclic.
- `occurred_at`: ISO 8601 UTC timestamp when available.
- `kind`: one of `message`, `tool`, `checkpoint`, `event`.
- `source_type`: original source event category string.
- `message`: present only for portable user/assistant text (`role` is `user` or `assistant`; `content` is ordered `text` blocks). Raw images, thinking traces, tool payloads, credentials, and extension state stay in the adapter's native log.
- **Immutability**: for `(source, room, native_node_id)`, content and normalized parent are immutable. Identical replay is idempotent; reusing an ID with different content or parent is a hard conflict.

### Observation rules

- `native_context_id`: source runtime/session context ID (does not own the canonical nodes it points to).
- `kind`: non-empty string. Currently consumed kinds:
  - `cursor`: authoritative selected node in a context; History rendering may highlight its ancestor path.
  - `archive-root`: authoritative membership of a cold-archive component root in a native conversation; multiple rows aggregate into one catalog item without highlighting a path.
  - Unknown kinds are stored and ignored by consumers that do not understand them.
- `native_node_id`: must resolve to a node in the same forest.
- `observed_at`: ISO 8601 UTC.
- `payload`: optional JSON object preserved as-is.
- Observation identity is derived from the full normalized fact (identical replay is idempotent). Observations never write `turns` or advance the Card-generation watermark.

## 3. Current source adapter mappings

### Pi / Porch drivers
- Entry `id` / `parentId` -> `native_node_id` / `native_parent_node_id`; session header remains adapter provenance.
- User/assistant text -> `message`; tool-only entries -> `tool`; compaction/branch summaries -> `checkpoint`; lifecycle entries -> `event` when needed to keep parent chains connected.
- `getLeafId()` -> optional `cursor` observation.
- Porch drivers submit under distinct namespaces (e.g. `pi`, `claude-code`, `droid`) authorized in `config/rooms.json -> sources`, where per-source `cards` and `min_first_session_turns` can differ (for example `0` for high-signal API sources vs `3` for CLI sources).

### Claude Code (`src/claude_code_adapter.py`)
- Top-level `uuid` and source-normalized parent facts -> node/parent identity (`sessionId` and file membership stay adapter provenance).
- Replayed identical UUIDs emit once; explicit lifecycle edges normalize before submission (successful API retry ordered `request -> api_error -> assistant -> stop_hook`; `compact_boundary` uses `logicalParentUuid`). Conflicting portable content or ambiguous non-compaction parents hard-fail.
- `last-prompt.leafUuid`, when paired with context and time, may emit as a `cursor` observation.
- Claude Code tree ingest (`cli.py --ingest-claude-tree` / `scripts/ingest_claude_tree.py`) writes directly to `conversation_nodes` and `conversation_nodes_fts` without writing legacy `turns`.

### Claude.ai archive (`src/claude_ai_adapter.py`)
- Conversation/message `uuid` and `parent_message_uuid` map directly; across multiple full exports of the same conversation, the adapter picks the latest `updated_at` (then fullest) snapshot and hard-fails on factual conflicts or dropped earlier nodes.
- Missing referenced parents become detached roots (no guessed edges from array order or timestamps).
- Each captured component root gets an `archive-root` observation under the conversation UUID.
- `scripts/backfill_claude_ai_history.py` ingests history-only (dry-run by default, `--apply` to write).

### Kelivo backup archive (`src/kelivo_adapter.py`)
- Reads `database/kelivo.db` inside `.zip` backups (or `.db` directly), filters to the configured assistant (default `Claude`), excludes assistant messages outside the allowed model substring (default `claude`), and picks the selected (or latest valid) revision per `group_id` slot.
- Linearly chains selected messages per conversation with portable `text` blocks (`kind="event"` when text is empty) and emits an `archive-root` observation under the conversation ID.
- `scripts/backfill_kelivo_history.py` is dry-run by default (`--apply` writes canonical nodes/observations).

## 4. Card generation on the conversation tree (`src/tree_cards.py`)

When a tree source has `cards: true`, `tree_cards.decompose_forest` deterministically partitions each `(source, room)` forest into single-chain branches and pairs completed user-led logical rounds (`user` followed on that branch by one or more portable `assistant` messages). Unanswered user messages and tool/event nodes remain in the canonical tree/history without entering Card material or advancing Card eligibility; structural updates never increment `change_watermarks('nodes')`.

For sibling branches, the continuing child retains the parent branch ID while sibling branches receive deterministic `sha256("card-branch|" || anchor_node_id)` IDs and reuse ancestor Cards/nodes as read-only context without re-triggering Card generation for shared ancestors. `card_nodes` allows inclusive rolling boundaries and fork context to map one canonical node to multiple Cards.

## 5. History rendering contract (`src/history.py`)

- `list_history_contexts` (`cli.py history list` / `--list-history-contexts`): bounded, recency-ordered catalog with one item per `(room, source, native_context_id)` — latest `cursor` or one representative `archive-root`. Supports optional `room` and `source` filters, `limit` (1–100), `offset`, `has_more`, first-user preview, and observed path length.
- `search_history_contexts` (`cli.py --search-history --history-query QUERY`): bounded owner-local search backed by `conversation_nodes_fts` (jieba FTS5 with automatic substring fallback; all whitespace-separated terms must match within the same referenced conversation component). Returns one item per context with a matching `snippet` and the same paging fields.
- `render_history` (`cli.py history render` / `--render-history`): requires an explicit `room`. With `native_context_id`, follows that context's latest observations to their roots and returns the complete referenced components (including sibling branches). Calling `--render-history` without `--history-context` returns the unbounded room forest for diagnostics only and is not a UI list contract.

## 6. Out of scope in v1

The following are intentionally not part of `neroli-conversation-tree-v1` and must not be inferred from its fields:

- branch withdrawal, tombstones, or source-side deletion;
- edit/retry/fork UI intent reason codes;
- multi-parent DAGs;
- portable raw tool payloads, thinking traces, and binary attachments.
