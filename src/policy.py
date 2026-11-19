"""Single visibility and access-policy layer for Neroli.

All room/share visibility rules live exclusively here as Field -> Level -> Rule
mappings, with paired Python and SQL implementations verified equivalent by tests.
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, is_dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, ClassVar

if TYPE_CHECKING:
    from config import Config


@dataclass(frozen=True)
class View:
    all_rooms: bool = False
    rooms: frozenset[str] = frozenset()

    ALL: ClassVar[View]  # assigned below class definition

    def includes(self, room: str | None) -> bool:
        if self.all_rooms:
            return True
        return bool(room) and room in self.rooms

    def unknown(self, cfg: Config) -> tuple[str, ...]:
        if self.all_rooms:
            return ()
        return tuple(sorted(name for name in self.rooms if cfg.room(name) is None))

    def covers_all_rooms(self, cfg: Config) -> bool:
        if self.all_rooms:
            return True
        return all(room.name in self.rooms for room in cfg.rooms)

    def label(self) -> str:
        if self.all_rooms:
            return "*"
        return ",".join(sorted(self.rooms))


View.ALL = View(all_rooms=True, rooms=frozenset())


def parse_view(raw: Any) -> View:
    """Parse '*', a room name, comma-separated rooms, list/set, or dict into View."""
    if isinstance(raw, View):
        if not raw.all_rooms and not raw.rooms:
            raise ValueError("viewer must specify at least one room or '*'")
        return raw
    if isinstance(raw, dict):
        if raw.get("all_rooms") is True:
            return View.ALL
        if "rooms" in raw:
            return parse_view(raw["rooms"])
        raise ValueError("structured viewer dict must include 'rooms' or 'all_rooms'")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("viewer must be a non-empty room name, list, or '*'")
        if text == "*":
            return View.ALL
        parts = [part.strip() for part in text.split(",")]
        if any(not part for part in parts):
            raise ValueError(f"invalid viewer string: {raw!r}")
        if "*" in parts:
            return View.ALL
        return View(all_rooms=False, rooms=frozenset(parts))
    if isinstance(raw, (Sequence, set, frozenset)) and not isinstance(raw, (bytes, bytearray)):
        items: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("viewer list entries must be non-empty strings")
            items.append(entry.strip())
        if not items:
            raise ValueError("viewer list must not be empty")
        if "*" in items:
            return View.ALL
        return View(all_rooms=False, rooms=frozenset(items))
    raise ValueError(f"invalid viewer: {raw!r}")


class Field(str, Enum):
    HEADLINE = "headline"
    SHARE = "share"
    CARD_TAGS = "card_tags"
    ENTITIES = "entities"
    CLUSTER_SUMMARY = "cluster_summary"
    SHARED_CONSTANT = "shared_constant"
    CARD_ROW = "card_row"
    PRIVATE = "private"
    RAW_NODES = "raw_nodes"
    HISTORY = "history"
    FULL_VECTOR = "full_vector"
    PRIVATE_CONSTANT = "private_constant"
    CONSTANT_ROW = "constant_row"
    CARD = "card"


class Level(str, Enum):
    PUBLIC = "public"
    SHARED_OR_ROOM = "shared_or_room"
    ROOM = "room"
    SHARED_CONSTANT_OR_ROOM = "shared_constant_or_room"


FIELDS: dict[Field, Level] = {
    Field.HEADLINE: Level.PUBLIC,
    Field.SHARE: Level.PUBLIC,
    Field.CARD_TAGS: Level.PUBLIC,
    Field.ENTITIES: Level.PUBLIC,
    Field.CLUSTER_SUMMARY: Level.PUBLIC,
    Field.SHARED_CONSTANT: Level.PUBLIC,
    Field.CARD_ROW: Level.SHARED_OR_ROOM,
    Field.PRIVATE: Level.ROOM,
    Field.RAW_NODES: Level.ROOM,
    Field.HISTORY: Level.ROOM,
    Field.FULL_VECTOR: Level.ROOM,
    Field.PRIVATE_CONSTANT: Level.ROOM,
    Field.CONSTANT_ROW: Level.SHARED_CONSTANT_OR_ROOM,
    Field.CARD: Level.ROOM,
}


@dataclass(frozen=True)
class Rule:
    allows_py: Callable[[View, Any], bool]
    where_sql: Callable[[View, str], tuple[str, list[Any]]]


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def _has_share_py(row: Any) -> bool:
    return bool(str(_row_get(row, "share", "") or "").strip())


def _prefix(alias: str) -> str:
    return f"{alias}." if alias else ""


def _room_in_view_sql(view: View, alias: str) -> tuple[str, list[Any]]:
    pfx = _prefix(alias)
    rooms = sorted(view.rooms)
    if len(rooms) == 1:
        return f"{pfx}room = ?", [rooms[0]]
    placeholders = ", ".join("?" for _ in rooms)
    return f"{pfx}room IN ({placeholders})", list(rooms)


def _public_where(_view: View, _alias: str) -> tuple[str, list[Any]]:
    return "1=1", []


def _shared_or_room_where(view: View, alias: str) -> tuple[str, list[Any]]:
    if view.all_rooms:
        return "1=1", []
    pfx = _prefix(alias)
    room_sql, params = _room_in_view_sql(view, alias)
    share_sql = f"NULLIF(TRIM(COALESCE({pfx}share, '')), '') IS NOT NULL"
    return f"({room_sql} OR {share_sql})", params


def _room_where(view: View, alias: str) -> tuple[str, list[Any]]:
    if view.all_rooms:
        return "1=1", []
    return _room_in_view_sql(view, alias)


def _shared_constant_or_room_where(view: View, alias: str) -> tuple[str, list[Any]]:
    if view.all_rooms:
        return "1=1", []
    pfx = _prefix(alias)
    room_sql, params = _room_in_view_sql(view, alias)
    return f"({pfx}shared = 1 OR {room_sql})", params


RULES: dict[Level, Rule] = {
    Level.PUBLIC: Rule(
        allows_py=lambda _view, _row: True,
        where_sql=_public_where,
    ),
    Level.SHARED_OR_ROOM: Rule(
        allows_py=lambda view, row: view.includes(_row_get(row, "room")) or _has_share_py(row),
        where_sql=_shared_or_room_where,
    ),
    Level.ROOM: Rule(
        allows_py=lambda view, row: view.includes(_row_get(row, "room")),
        where_sql=_room_where,
    ),
    Level.SHARED_CONSTANT_OR_ROOM: Rule(
        allows_py=lambda view, row: bool(_row_get(row, "shared", 0)) or view.includes(_row_get(row, "room")),
        where_sql=_shared_constant_or_room_where,
    ),
}


def allows(view: View, field: Field, row: Any) -> bool:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    level = FIELDS[field]
    return RULES[level].allows_py(view, row)


def where(view: View, field: Field, alias: str = "") -> tuple[str, list[Any]]:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    level = FIELDS[field]
    return RULES[level].where_sql(view, alias)


def redact(view: View, field: Field, row: Any) -> Any:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    if field not in (Field.CARD, Field.PRIVATE):
        raise ValueError(f"redact does not apply to {field!r}")
    if allows(view, Field.PRIVATE, row):
        return dict(row) if isinstance(row, dict) else row
    if isinstance(row, dict):
        return {**row, "private": ""}
    if is_dataclass(row):
        return replace(row, private="")
    raise TypeError(f"cannot redact {type(row).__name__}")


def card_filter_sql(view: View, alias: str = "c") -> tuple[str, list[Any]]:
    return where(view, Field.CARD_ROW, alias)


def can_read_private(view: View, row: Any) -> bool:
    return allows(view, Field.PRIVATE, row)


def node_filter_sql(view: View, alias: str = "") -> tuple[str, list[Any]]:
    return where(view, Field.HISTORY, alias)


def room_filter_sql(rooms: Collection[str] | None, alias: str = "") -> tuple[str, list[Any]]:
    """Optional result-filtering predicate for explicit room subsets (never grants access)."""
    if not rooms:
        return "1=1", []
    selected = sorted({r.strip() for r in rooms if isinstance(r, str) and r.strip()})
    if not selected or "*" in selected:
        return "1=1", []
    pfx = _prefix(alias)
    if len(selected) == 1:
        return f"{pfx}room = ?", [selected[0]]
    placeholders = ", ".join("?" for _ in selected)
    return f"{pfx}room IN ({placeholders})", selected
