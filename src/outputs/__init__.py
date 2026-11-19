"""Registry of per-room memory outputs.

Each registered output declares whether it requires a room directory (`needs_dir`)
and/or a room persona file (`needs_persona`), so config validation checks every
enabled output uniformly without hardcoding output names in config.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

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


OUTPUTS: dict[str, OutputSpec] = {
    "cards_last24": OutputSpec(
        name="cards_last24",
        needs_dir=True,
        needs_persona=False,
        runner=_run_cards_last24,
    ),
    "last24_summary": OutputSpec(
        name="last24_summary",
        needs_dir=True,
        needs_persona=True,
        runner=_run_last24_summary,
    ),
    "midlayer": OutputSpec(
        name="midlayer",
        needs_dir=True,
        needs_persona=True,
        runner=_run_midlayer,
    ),
}


def run_output(name: str, conn: sqlite3.Connection, cfg: Config, **kwargs: Any) -> Any:
    spec = OUTPUTS.get(name)
    if spec is None:
        raise ValueError(f"unknown output: {name!r}")
    return spec.runner(conn, cfg, **kwargs)
