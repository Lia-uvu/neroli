"""Domain dataclasses and shared SQL/validation helpers for Neroli retrieval."""
from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from policy import View
from timefmt import format_local_timestamp

_NONASCII_GAP = re.compile(r"(?<=[^\x00-\x7f])\s+(?=[^\x00-\x7f])")
_SQLITE_IN_CHUNK = 500


def _require_view(view: Any) -> View:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    return view


def _until_bound(until: str | None) -> str | None:
    """Extend date-only bounds to end-of-day so single-day ranges stay inclusive."""
    if until and len(until) <= 10:
        return until + "T23:59:59Z"
    return until


def _clean_snip(snip: str) -> str:
    """Strip jieba token whitespace between adjacent CJK characters."""
    return _NONASCII_GAP.sub("", snip).strip()


def _time_filters(
    since: str | None, until: str | None, alias: str = "c"
) -> tuple[list[str], list[Any]]:
    pfx = f"{alias}." if alias else ""
    clauses: list[str] = []
    params: list[Any] = []
    if since:
        clauses.append(f"{pfx}timestamp >= ?")
        params.append(since)
    if until:
        clauses.append(f"{pfx}timestamp <= ?")
        params.append(_until_bound(until))
    return clauses, params


@dataclass
class Community:
    cluster_id: str
    summary: str
    level: int
    is_leaf: bool
    size: int
    t_start: str | None
    t_end: str | None


@dataclass
class RawTurn:
    round: int | None
    speaker: str
    timestamp: str | None
    text: str
    node_id: str | None = None

    @property
    def local_time(self) -> str:
        return format_local_timestamp(self.timestamp)


@dataclass
class CardHit:
    card_id: str
    timestamp: str | None
    headline: str
    room: str
    why: str = ""
    score: float = 0.0
    matched_via: str = ""

    @property
    def local_time(self) -> str:
        return format_local_timestamp(self.timestamp)


@dataclass
class SearchDiagnostics:
    """Observable route counts and scoring context for one search."""

    query_terms: list[str] | None = None
    exact_and_count: int = 0
    or_fallback_count: int = 0
    tag_fallback_count: int = 0
    semantic_count: int = 0
    strong_hit_ids: set[str] = field(default_factory=set)
    cluster_cz: dict[str, float] = field(default_factory=dict)
    top_semantic_z: float = 0.0


@dataclass
class CardDetail:
    card_id: str
    session_id: str
    timestamp: str | None
    room: str
    headline: str
    share: str
    private: str
    tags: list[str]
    turn_start: int | None = None
    turn_end: int | None = None
    source: str = "legacy"
    raw: list[RawTurn] | None = None
    raw_unavailable: str | None = None

    @property
    def local_time(self) -> str:
        return format_local_timestamp(self.timestamp)


@dataclass
class TrajectoryNode:
    node_id: str
    parent_node_id: str | None
    room: str
    occurred_at: str | None
    role: str
    text: str
    cards: list[CardDetail] = field(default_factory=list)


@dataclass
class Trajectory:
    """Minimal root-to-hit subtree unified across all canonical Card sources."""

    root_node_id: str
    hit_card_ids: list[str]
    tree_hit_count: int
    cards: list[CardDetail]
    nodes: list[TrajectoryNode] = field(default_factory=list)


@dataclass(frozen=True)
class SearchOpts:
    limit: int = 15
    since: str | None = None
    until: str | None = None
    rooms: Collection[str] | None = None
    diagnostics: SearchDiagnostics | None = None
    or_threshold: int | None = None
