"""Configuration topology (rooms + sources) and settings helpers.

Pure functions only: importing this module performs zero disk I/O and maintains
zero module-level caches.  Long-lived processes (MCP) load Config once at
startup; short-lived CLIs and scripts call config.load() per invocation.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from outputs import OUTPUTS

MEMORY = Path(__file__).resolve().parents[1]
ROOMS_FILE = MEMORY / "config" / "rooms.json"
SETTINGS_FILE = MEMORY / "config" / "settings.json"
PERSONAS_DIR = MEMORY / "prompts" / "personas"


@dataclass(frozen=True)
class RoomConfig:
    name: str
    dir: Path | None = None
    persona: Path = PERSONAS_DIR / "default.md"
    persona_explicit: bool = False
    outputs: frozenset[str] = frozenset()

    def has_output(self, name: str) -> bool:
        return name in self.outputs


@dataclass(frozen=True)
class SourceConfig:
    adapter: str
    rooms: tuple[str, ...]
    path: Path | None = None
    watch: bool = False
    cards: bool = True


@dataclass(frozen=True)
class Config:
    rooms: tuple[RoomConfig, ...]
    source_configs: tuple[SourceConfig, ...] = ()
    settings: dict[str, Any] = field(default_factory=dict)
    base_dir: Path = MEMORY

    @property
    def room_names(self) -> tuple[str, ...]:
        return tuple(room.name for room in self.rooms)

    def room(self, name: str) -> RoomConfig | None:
        for room in self.rooms:
            if room.name == name:
                return room
        return None

    def rooms_with(self, output: str) -> tuple[RoomConfig, ...]:
        if output not in OUTPUTS:
            raise ValueError(f"unknown output: {output!r}")
        return tuple(room for room in self.rooms if room.has_output(output))

    def rooms_with_dir(self) -> tuple[RoomConfig, ...]:
        return tuple(room for room in self.rooms if room.dir is not None)

    def sources(
        self,
        *,
        adapter: str | None = None,
        room: str | None = None,
        watch: bool | None = None,
        cards: bool | None = None,
    ) -> tuple[SourceConfig, ...]:
        matched: list[SourceConfig] = []
        for src in self.source_configs:
            if adapter is not None and src.adapter != adapter:
                continue
            if room is not None and room not in src.rooms:
                continue
            if watch is not None and src.watch != watch:
                continue
            if cards is not None and src.cards != cards:
                continue
            matched.append(src)
        return tuple(matched)

    def source_for(self, adapter: str, room: str) -> SourceConfig | None:
        for src in self.source_configs:
            if src.adapter == adapter and room in src.rooms:
                return src
        return None

    def validate_source_room(self, adapter: str, room: str) -> SourceConfig:
        if self.room(room) is None:
            raise ValueError(f"source={adapter!r} submitted unknown room {room!r}")
        src = self.source_for(adapter, room)
        if src is None:
            raise ValueError(
                f"no source authorization for adapter={adapter!r}, room={room!r}"
            )
        return src

    def room_for_source_path(
        self, source_file: str | Path | None, adapter: str = "claude-code"
    ) -> str | None:
        """Map a file path back to the configured room for that path-based source."""
        if not source_file:
            return None
        candidate = Path(source_file).expanduser()
        resolved_candidate: Path | None = None
        for src in self.sources(adapter=adapter):
            if src.path is None or len(src.rooms) != 1:
                continue
            if candidate.is_relative_to(src.path):
                return src.rooms[0]
            if resolved_candidate is None:
                resolved_candidate = candidate.resolve(strict=False)
            if resolved_candidate.is_relative_to(src.path.resolve(strict=False)):
                return src.rooms[0]
        return None


def default_persona_path(room_name: str, *, base_dir: Path = MEMORY) -> Path:
    return base_dir / "prompts" / "personas" / f"{room_name}.md"


def _parse_room(raw: Any, *, base_dir: Path) -> RoomConfig:
    if not isinstance(raw, dict):
        raise ValueError("each entry in rooms.json['rooms'] must be an object")
    raw_name = raw.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("room entry must have a non-empty string 'name'")
    name = raw_name.strip()
    if name == "*":
        raise ValueError("'*' is reserved and cannot be used as a room name")

    raw_dir = raw.get("dir")
    room_dir: Path | None = None
    if raw_dir is not None:
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            raise ValueError(f"room {name!r} 'dir' must be a non-empty string")
        room_dir = Path(raw_dir.strip()).expanduser()
        if not room_dir.is_absolute():
            room_dir = base_dir / room_dir

    raw_persona = raw.get("persona")
    if raw_persona is not None:
        if not isinstance(raw_persona, str) or not raw_persona.strip():
            raise ValueError(f"room {name!r} 'persona' must be a non-empty string")
        persona = Path(raw_persona.strip()).expanduser()
        if not persona.is_absolute():
            persona = base_dir / persona
        persona_explicit = True
    else:
        persona = default_persona_path(name, base_dir=base_dir)
        persona_explicit = False

    raw_outputs = raw.get("outputs", {})
    if raw_outputs is None:
        raw_outputs = {}
    if not isinstance(raw_outputs, dict):
        raise ValueError(f"room {name!r} 'outputs' must be an object")
    enabled_outputs: set[str] = set()
    for key, val in raw_outputs.items():
        if key not in OUTPUTS:
            raise ValueError(f"room {name!r} has unknown output {key!r}")
        if not isinstance(val, bool):
            raise ValueError(f"room {name!r} output {key!r} must be a boolean")
        if val:
            enabled_outputs.add(key)

    return RoomConfig(
        name=name,
        dir=room_dir,
        persona=persona,
        persona_explicit=persona_explicit,
        outputs=frozenset(enabled_outputs),
    )


def _parse_source(raw: Any, *, base_dir: Path) -> SourceConfig:
    if not isinstance(raw, dict):
        raise ValueError("each entry in rooms.json['sources'] must be an object")
    raw_adapter = raw.get("adapter")
    if not isinstance(raw_adapter, str) or not raw_adapter.strip():
        raise ValueError("source entry must have a non-empty string 'adapter'")
    adapter = raw_adapter.strip()

    has_room = "room" in raw and raw["room"] is not None
    has_rooms = "rooms" in raw and raw["rooms"] is not None
    if has_room and has_rooms:
        raise ValueError(f"source {adapter!r} cannot specify both 'room' and 'rooms'")
    if has_room:
        r = raw["room"]
        if not isinstance(r, str) or not r.strip():
            raise ValueError(f"source {adapter!r} 'room' must be a non-empty string")
        rooms = (r.strip(),)
    elif has_rooms:
        rs = raw["rooms"]
        if not isinstance(rs, list) or not rs:
            raise ValueError(f"source {adapter!r} 'rooms' must be a non-empty array")
        parsed: list[str] = []
        for item in rs:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"source {adapter!r} 'rooms' entries must be non-empty strings")
            parsed.append(item.strip())
        rooms = tuple(parsed)
    else:
        raise ValueError(f"source {adapter!r} must specify 'room' or 'rooms'")

    raw_path = raw.get("path")
    src_path: Path | None = None
    if raw_path is not None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"source {adapter!r} 'path' must be a non-empty string")
        src_path = Path(raw_path.strip()).expanduser()
        if not src_path.is_absolute():
            src_path = base_dir / src_path

    watch = raw.get("watch", False)
    if not isinstance(watch, bool):
        raise ValueError(f"source {adapter!r} 'watch' must be a boolean")
    cards = raw.get("cards", True)
    if not isinstance(cards, bool):
        raise ValueError(f"source {adapter!r} 'cards' must be a boolean")

    return SourceConfig(
        adapter=adapter,
        rooms=rooms,
        path=src_path,
        watch=watch,
        cards=cards,
    )


def validate_config(cfg: Config) -> None:
    """Fail-fast validation of room topology, outputs, personas, and sources."""
    if not cfg.rooms:
        raise ValueError("rooms.json must configure at least one room")

    seen_rooms: set[str] = set()
    for room in cfg.rooms:
        if not room.name or room.name == "*":
            raise ValueError(f"invalid room name: {room.name!r}")
        if room.name in seen_rooms:
            raise ValueError(f"duplicate room name: {room.name!r}")
        seen_rooms.add(room.name)

        if room.persona_explicit and not room.persona.is_file():
            raise ValueError(
                f"room {room.name!r} specifies missing persona file: {room.persona}"
            )
        for out_name in sorted(room.outputs):
            spec = OUTPUTS.get(out_name)
            if spec is None:
                raise ValueError(f"room {room.name!r} has unknown output {out_name!r}")
            if spec.needs_dir and room.dir is None:
                raise ValueError(
                    f"room {room.name!r} enables output {out_name!r} without 'dir'"
                )
            if spec.needs_persona and not room.persona.is_file():
                raise ValueError(
                    f"room {room.name!r} enables output {out_name!r} without persona file {room.persona}"
                )

    seen_pairs: set[tuple[str, str]] = set()
    for src in cfg.source_configs:
        if src.watch and src.path is None:
            raise ValueError(f"source {src.adapter!r} has watch=true without 'path'")
        for room_name in src.rooms:
            if room_name == "*":
                raise ValueError("'*' cannot be referenced by a source")
            room = cfg.room(room_name)
            if room is None:
                raise ValueError(
                    f"source {src.adapter!r} references unregistered room {room_name!r}"
                )
            pair = (src.adapter, room_name)
            if pair in seen_pairs:
                raise ValueError(
                    f"duplicate source declaration for adapter={src.adapter!r}, room={room_name!r}"
                )
            seen_pairs.add(pair)
            if src.cards and not room.persona.is_file():
                raise ValueError(
                    f"room {room_name!r} has cards=true source {src.adapter!r} "
                    f"without persona file {room.persona}"
                )


def from_dicts(
    rooms_data: dict[str, Any],
    settings_data: dict[str, Any] | None = None,
    *,
    base_dir: Path = MEMORY,
    validate: bool = True,
) -> Config:
    if not isinstance(rooms_data, dict):
        raise ValueError("rooms.json root must be an object")
    raw_rooms = rooms_data.get("rooms")
    if not isinstance(raw_rooms, list):
        raise ValueError("rooms.json must contain a 'rooms' array")
    raw_sources = rooms_data.get("sources", [])
    if not isinstance(raw_sources, list):
        raise ValueError("rooms.json 'sources' must be an array")

    rooms = tuple(_parse_room(item, base_dir=base_dir) for item in raw_rooms)
    sources = tuple(_parse_source(item, base_dir=base_dir) for item in raw_sources)
    cfg = Config(
        rooms=rooms,
        source_configs=sources,
        settings=dict(settings_data or {}),
        base_dir=base_dir,
    )
    if validate:
        validate_config(cfg)
    return cfg


def load_settings(settings_path: Path | None = None) -> dict[str, Any]:
    path = settings_path or SETTINGS_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} root must be a JSON object")
    return data


def load(
    rooms_path: Path | None = None,
    settings_path: Path | None = None,
    *,
    base_dir: Path | None = None,
    validate: bool = True,
) -> Config:
    r_path = rooms_path or ROOMS_FILE
    s_path = settings_path or SETTINGS_FILE
    resolved_base = base_dir or (
        r_path.resolve().parents[1]
        if r_path.parent.name == "config"
        else MEMORY
    )
    rooms_data = json.loads(r_path.read_text(encoding="utf-8"))
    settings_data = load_settings(s_path) if s_path.exists() else {}
    return from_dicts(
        rooms_data,
        settings_data,
        base_dir=resolved_base,
        validate=validate,
    )


# ── Model access helpers ─────────────────────────────────────────────────────

def model_provider(settings: dict[str, Any] | None = None) -> str:
    s = settings if settings is not None else load_settings()
    return str(s.get("model_access", {}).get("provider", "cli"))


def custom_cli_cmd(
    model_name: str, settings: dict[str, Any] | None = None
) -> str | None:
    s = settings if settings is not None else load_settings()
    tpl = s.get("model_access", {}).get("cli_cmd", "")
    return tpl.replace("{model}", model_name) if tpl else None


# ── Names & tag stop-lists (no module-level cache) ───────────────────────────

def user_name(settings: dict[str, Any] | None = None) -> str:
    s = settings if settings is not None else load_settings()
    return str(s.get("user", {}).get("name", "User"))


def agent_name(settings: dict[str, Any] | None = None) -> str:
    s = settings if settings is not None else load_settings()
    return str(s.get("agent", {}).get("name", "Assistant"))


def user_source_label(settings: dict[str, Any] | None = None) -> str:
    s = settings if settings is not None else load_settings()
    u = s.get("user", {})
    return str(u.get("source_label") or u.get("name", "user").lower())


_BASE_GENERIC = {
    "我", "你", "她", "他", "我们", "今天", "现在", "ai",
    "的", "了", "和", "是", "在", "有", "会", "要", "想", "事", "事情",
    "一个", "这个", "那个", "时候", "感觉", "觉得", "知道", "东西", "问题",
}


def blocked_names(settings: dict[str, Any] | None = None) -> set[str]:
    s = settings if settings is not None else load_settings()
    names: set[str] = set()
    for side in ("user", "agent"):
        cfg = s.get(side, {})
        names.update(a.lower() for a in cfg.get("aliases", []) if a)
        if cfg.get("name"):
            names.add(cfg["name"].lower())
    return names


def generic_tags(settings: dict[str, Any] | None = None) -> set[str]:
    s = settings if settings is not None else load_settings()
    extra = s.get("vocab", {}).get("generic_extra", [])
    return _BASE_GENERIC | blocked_names(s) | {w.lower() for w in extra if w}


def stop_tags(settings: dict[str, Any] | None = None) -> set[str]:
    s = settings if settings is not None else load_settings()
    affect = s.get("vocab", {}).get("affect", [])
    return generic_tags(s) | {w.lower() for w in affect if w}


_USERNAME_RE = re.compile(r"\{user[-_]?name\}")


def fill_username(text: str, settings: dict[str, Any] | None = None) -> str:
    return _USERNAME_RE.sub(user_name(settings), text)
