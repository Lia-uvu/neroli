"""Unified view-first retrieval facade for Neroli.

Every library function in this package takes ``view: policy.View`` explicitly as
its second argument (right after ``conn``), enforces all visibility rules via
``policy``, and treats all Card sources as a single canonical pool linked to
``conversation_nodes`` via ``card_nodes``.
"""
from __future__ import annotations

from pathlib import Path

from .cards import (
    _load_card_details,
    card,
    card_metadata,
    card_siblings,
    communities,
    history_search,
    timeline,
    trajectory,
)
from .cli import _infer_viewer_from_cwd, _main
from .platter import (
    SHORT_LINE_NO_FOLD,
    TIER1_SALIENCE,
    TIER2_SALIENCE,
    cluster_view,
    recall_platter,
)
from .access import _db_path_from_conn, record_card_access
from .render import (
    format_card_detail,
    render_cluster,
    render_recall,
)
from .search import RETRIEVERS, resolve_tag_terms, search, search_resilient
from .types import (
    CardDetail,
    CardHit,
    Community,
    RawTurn,
    SearchDiagnostics,
    SearchOpts,
    Trajectory,
    TrajectoryNode,
    _until_bound,
)

__all__ = [
    "CardDetail",
    "CardHit",
    "Community",
    "Path",
    "RETRIEVERS",
    "RawTurn",
    "SHORT_LINE_NO_FOLD",
    "SearchDiagnostics",
    "SearchOpts",
    "TIER1_SALIENCE",
    "TIER2_SALIENCE",
    "Trajectory",
    "TrajectoryNode",
    "_db_path_from_conn",
    "_infer_viewer_from_cwd",
    "_load_card_details",
    "_main",
    "_until_bound",
    "card",
    "card_metadata",
    "card_siblings",
    "cluster_view",
    "communities",
    "format_card_detail",
    "history_search",
    "recall_platter",
    "record_card_access",
    "render_cluster",
    "render_recall",
    "resolve_tag_terms",
    "search",
    "search_resilient",
    "timeline",
    "trajectory",
]
