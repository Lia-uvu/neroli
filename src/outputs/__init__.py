"""Registry of per-room memory outputs.

Metadata (``needs_dir``, ``needs_persona``) is defined once in
``memory_types.OUTPUT_META`` so ``config.py`` never imports this orchestrator
package. This module attaches the executable runners and asserts exact key
alignment at import time.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

from memory_types import OUTPUT_META

if TYPE_CHECKING:
    import sqlite3
    from config import Config


@dataclass(frozen=True)
class OutputSpec:
    name: str
    needs_dir: bool
    needs_persona: bool
    runner: Callable[..., Any]


def _run_cards_last24(conn: sqlite3.Connection, cfg: Config, *, viewer: str | None = None, **_kw: Any) -> Any:
    import context
    return context.rebuild_context(conn, viewer=viewer, cfg=cfg)


def _run_last24_summary(conn: sqlite3.Connection, cfg: Config, *, model_factory: Callable[..., Any], viewer: str | None = None, db_path: Any = None, **_kw: Any) -> Any:
    import last24
    kwargs: dict[str, Any] = {"viewer": viewer, "cfg": cfg}
    if db_path is not None:
        kwargs["db_path"] = db_path
    return last24.run_summaries(conn, model_factory, **kwargs)


def _run_midlayer(conn: sqlite3.Connection, cfg: Config, *, model_factory: Callable[..., Any], night: str | None = None, db_path: Any = None, **_kw: Any) -> Any:
    import curator
    kwargs: dict[str, Any] = {"night": night, "cfg": cfg}
    if db_path is not None:
        kwargs["db_path"] = db_path
    return curator.run_curation(conn, model_factory, **kwargs)


def _run_runtime_inject(conn: sqlite3.Connection, cfg: Config, *, query: str = "", viewer: str | None = None, db_path: Any = None, **_kw: Any) -> Any:
    if not query or not viewer:
        raise ValueError("runtime_inject requires non-empty query and viewer")
    from retrieval.runtime import run_runtime_inject
    kwargs: dict[str, Any] = {"cfg_override": cfg}
    if db_path is not None:
        kwargs["db_path"] = db_path
    for key in ("state_file", "conversation_id", "step_count", "no_llm", "dry_run"):
        if key in _kw:
            kwargs[key] = _kw[key]
    return run_runtime_inject(query, viewer, **kwargs)


_RUNNERS: dict[str, Callable[..., Any]] = {
    "cards_last24": _run_cards_last24,
    "last24_summary": _run_last24_summary,
    "midlayer": _run_midlayer,
    "runtime_inject": _run_runtime_inject,
}

assert set(_RUNNERS) == set(OUTPUT_META), (
    f"outputs runners out of sync with memory_types.OUTPUT_META: "
    f"runners={sorted(_RUNNERS)} meta={sorted(OUTPUT_META)}"
)

OUTPUTS: dict[str, OutputSpec] = {
    name: OutputSpec(
        name=meta.name,
        needs_dir=meta.needs_dir,
        needs_persona=meta.needs_persona,
        runner=_RUNNERS[name],
    )
    for name, meta in OUTPUT_META.items()
}


def run_output(name: str, conn: sqlite3.Connection, cfg: Config, **kwargs: Any) -> Any:
    spec = OUTPUTS.get(name)
    if spec is None:
        raise ValueError(f"unknown output: {name!r}")
    return spec.runner(conn, cfg, **kwargs)
