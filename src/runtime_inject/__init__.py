"""Neroli runtime_inject domain (PreInvocation hook, UDS daemon, co-occurrence, mute, gate).

Boundary contract:
- External deps: config, db, policy, salience_core, retrieval.search.
- Public surface: strictly the symbols listed in ``__all__`` below.
- Internal modules (core, cooc, mute, gate, daemon, orchestrator) are private to this domain.
"""
from __future__ import annotations

from .cooc import CooccurrenceCache, load_cooccurrence_index
from .daemon import DEFAULT_SOCKET_PATH, RuntimeDaemonServer, serve_forever
from .gate import call_gate_api, score_candidates_jev
from .mute import (
    default_muted_cards_path,
    load_mute_state,
    load_muted_card_ids,
    propagate_hysteresis_mutes,
    save_mute_state,
    save_muted_card_ids,
    sync_hysteresis_mutes,
)
from .orchestrator import (
    RuntimeInjectResult,
    load_ledger,
    main,
    run_runtime_inject,
    save_ledger,
)

__all__ = [
    "CooccurrenceCache",
    "DEFAULT_SOCKET_PATH",
    "RuntimeDaemonServer",
    "RuntimeInjectResult",
    "call_gate_api",
    "default_muted_cards_path",
    "load_cooccurrence_index",
    "load_ledger",
    "load_mute_state",
    "load_muted_card_ids",
    "main",
    "propagate_hysteresis_mutes",
    "run_runtime_inject",
    "save_ledger",
    "save_mute_state",
    "save_muted_card_ids",
    "score_candidates_jev",
    "serve_forever",
    "sync_hysteresis_mutes",
]
