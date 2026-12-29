"""Neroli runtime_inject domain (PreInvocation hook, UDS daemon, tree index, mute, gate).

Boundary contract:
- External deps: config, db, policy, salience_core, retrieval.search.
- Public surface: strictly the 5 symbols listed in ``__all__`` below.
- Internal modules (core, tree_index, mute, gate, daemon, retrieval_io, state_io, cli, orchestrator)
  are private to this domain.
"""
from __future__ import annotations

from .cli import main
from .daemon import DEFAULT_SOCKET_PATH, serve_forever
from .orchestrator import RuntimeInjectResult, run_runtime_inject

__all__ = [
    "DEFAULT_SOCKET_PATH",
    "RuntimeInjectResult",
    "main",
    "run_runtime_inject",
    "serve_forever",
]
