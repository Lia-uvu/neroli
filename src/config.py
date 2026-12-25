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

from memory_types import OUTPUT_META as OUTPUTS

MEMORY = Path(__file__).resolve().parents[1]
ROOMS_FILE = MEMORY / "config" / "rooms.json"
SETTINGS_FILE = MEMORY / "config" / "settings.json"
PERSONAS_DIR = MEMORY / "prompts" / "personas"


VALID_MODEL_PROVIDERS = frozenset({"cli", "api", "ollama", "queue"})


@dataclass(frozen=True)
class ModelProfile:
    name: str
    provider: str
    model: str
    cli_cmd: str | None = None
    reasoning_effort: str | None = None
    base_url: str | None = None
    api_key_env: str = "CLAUDE_MEMORY_API_KEY"
    temperature: float = 0.0
    max_tokens: int | None = None
    timeout: float | None = None
    queue_dir: Path | None = None
    thinking_disabled: bool = False


@dataclass(frozen=True)
class RoomConfig:
    name: str
    dir: Path | None = None
    persona: Path = PERSONAS_DIR / "default.md"
    persona_explicit: bool = False
    outputs: frozenset[str] = frozenset()
    last24_max_chars: int | None = None
    last24_model: str | None = None
    midlayer_model: str | None = None
    curator_context: tuple[Path, ...] = ()

    def has_output(self, name: str) -> bool:
        return name in self.outputs


@dataclass(frozen=True)
class SourceConfig:
    adapter: str
    rooms: tuple[str, ...]
    path: Path | None = None
    watch: bool = False
    cards: bool = True
    card_model: str | None = None
    min_first_session_turns: int | None = None


@dataclass(frozen=True)
class Config:
    rooms: tuple[RoomConfig, ...]
    source_configs: tuple[SourceConfig, ...] = ()
    settings: dict[str, Any] = field(default_factory=dict)
    base_dir: Path = MEMORY
    model_profiles: tuple[ModelProfile, ...] = ()

    @property
    def room_names(self) -> tuple[str, ...]:
        return tuple(room.name for room in self.rooms)

    def model_profile(self, name: str) -> ModelProfile:
        for profile in self.model_profiles:
            if profile.name == name:
                return profile
        raise ValueError(f"unknown model profile: {name!r}")

    def has_model_profile(self, name: str) -> bool:
        return any(profile.name == name for profile in self.model_profiles)

    def profile_for_section(
        self, section: str, key: str = "model_profile"
    ) -> ModelProfile:
        sec = self.settings.get(section)
        if not isinstance(sec, dict):
            raise ValueError(f"settings.{section}.{key} is not configured")
        name = sec.get(key)
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"settings.{section}.{key} must be a non-empty profile name")
        return self.model_profile(name.strip())

    def card_profile_for(
        self, adapter: str | None = None, room: str | None = None
    ) -> ModelProfile:
        if adapter and room:
            src = self.source_for(adapter, room)
            if src is not None and src.card_model:
                return self.model_profile(src.card_model)
        return self.profile_for_section("card_gen", "model_profile")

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

    def source_for_path(
        self, source_file: str | Path | None, adapter: str | None = None
    ) -> SourceConfig | None:
        """Map a file path back to the configured path-based source."""
        if not source_file:
            return None
        candidate = Path(source_file).expanduser()
        resolved_candidate: Path | None = None
        for src in self.sources(adapter=adapter):
            if src.path is None or len(src.rooms) != 1:
                continue
            if candidate.is_relative_to(src.path):
                return src
            if resolved_candidate is None:
                resolved_candidate = candidate.resolve(strict=False)
            if resolved_candidate.is_relative_to(src.path.resolve(strict=False)):
                return src
        return None

    def room_for_source_path(
        self, source_file: str | Path | None, adapter: str = "claude-code"
    ) -> str | None:
        """Map a file path back to the configured room for that path-based source."""
        src = self.source_for_path(source_file, adapter=adapter)
        return src.rooms[0] if src is not None else None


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

    raw_last24_max = raw.get("last24_max_chars")
    last24_max_chars: int | None = None
    if raw_last24_max is not None:
        if (
            not isinstance(raw_last24_max, int)
            or isinstance(raw_last24_max, bool)
            or raw_last24_max <= 0
        ):
            raise ValueError(
                f"room {name!r} 'last24_max_chars' must be a positive integer"
            )
        last24_max_chars = raw_last24_max

    raw_last24_model = raw.get("last24_model")
    last24_model: str | None = None
    if raw_last24_model is not None:
        if not isinstance(raw_last24_model, str) or not raw_last24_model.strip():
            raise ValueError(
                f"room {name!r} 'last24_model' must be a non-empty string"
            )
        last24_model = raw_last24_model.strip()

    raw_midlayer_model = raw.get("midlayer_model")
    midlayer_model: str | None = None
    if raw_midlayer_model is not None:
        if not isinstance(raw_midlayer_model, str) or not raw_midlayer_model.strip():
            raise ValueError(
                f"room {name!r} 'midlayer_model' must be a non-empty string"
            )
        midlayer_model = raw_midlayer_model.strip()

    raw_ctx = raw.get("curator_context")
    curator_context: tuple[Path, ...] = ()
    if raw_ctx is not None:
        if not isinstance(raw_ctx, list):
            raise ValueError(f"room {name!r} 'curator_context' must be an array")
        ctx_base = room_dir if room_dir is not None else base_dir
        ctx_paths: list[Path] = []
        for item in raw_ctx:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"room {name!r} 'curator_context' entries must be non-empty strings"
                )
            p = Path(item.strip()).expanduser()
            if not p.is_absolute():
                p = ctx_base / p
            ctx_paths.append(p)
        curator_context = tuple(ctx_paths)

    return RoomConfig(
        name=name,
        dir=room_dir,
        persona=persona,
        persona_explicit=persona_explicit,
        outputs=frozenset(enabled_outputs),
        last24_max_chars=last24_max_chars,
        last24_model=last24_model,
        midlayer_model=midlayer_model,
        curator_context=curator_context,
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
    raw_card_model = raw.get("card_model")
    card_model: str | None = None
    if raw_card_model is not None:
        if not isinstance(raw_card_model, str) or not raw_card_model.strip():
            raise ValueError(f"source {adapter!r} 'card_model' must be a non-empty string")
        card_model = raw_card_model.strip()
    raw_min_first = raw.get("min_first_session_turns")
    min_first_session_turns: int | None = None
    if raw_min_first is not None:
        if (
            not isinstance(raw_min_first, int)
            or isinstance(raw_min_first, bool)
            or raw_min_first < 0
        ):
            raise ValueError(
                f"source {adapter!r} 'min_first_session_turns' must be a non-negative integer"
            )
        min_first_session_turns = raw_min_first

    return SourceConfig(
        adapter=adapter,
        rooms=rooms,
        path=src_path,
        watch=watch,
        cards=cards,
        card_model=card_model,
        min_first_session_turns=min_first_session_turns,
    )


def parse_model_profiles(
    settings: dict[str, Any] | None = None,
    *,
    base_dir: Path = MEMORY,
) -> tuple[ModelProfile, ...]:
    s = settings if settings is not None else load_settings()
    raw_profiles = s.get("model_profiles")
    if raw_profiles is None:
        return ()
    if not isinstance(raw_profiles, dict):
        raise ValueError("settings.json 'model_profiles' must be an object")
    profiles: list[ModelProfile] = []
    for raw_name, spec in raw_profiles.items():
        if isinstance(raw_name, str) and raw_name.startswith("_"):
            continue
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("model_profiles keys must be non-empty strings")
        name = raw_name.strip()
        if not isinstance(spec, dict):
            raise ValueError(f"model_profiles[{name!r}] must be an object")
        provider = spec.get("provider")
        if not isinstance(provider, str) or provider not in VALID_MODEL_PROVIDERS:
            raise ValueError(
                f"model_profiles[{name!r}] 'provider' must be one of {sorted(VALID_MODEL_PROVIDERS)}"
            )
        model = spec.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"model_profiles[{name!r}] 'model' must be a non-empty string")
        cli_cmd = spec.get("cli_cmd")
        if cli_cmd is not None and (not isinstance(cli_cmd, str) or not cli_cmd.strip()):
            raise ValueError(f"model_profiles[{name!r}] 'cli_cmd' must be a non-empty string")
        reasoning_effort = spec.get("reasoning_effort")
        if reasoning_effort is not None and (
            not isinstance(reasoning_effort, str) or not reasoning_effort.strip()
        ):
            raise ValueError(
                f"model_profiles[{name!r}] 'reasoning_effort' must be a non-empty string"
            )
        base_url = spec.get("base_url")
        if base_url is not None and (not isinstance(base_url, str) or not base_url.strip()):
            raise ValueError(f"model_profiles[{name!r}] 'base_url' must be a non-empty string")
        api_key_env = spec.get("api_key_env", "CLAUDE_MEMORY_API_KEY")
        if not isinstance(api_key_env, str) or not api_key_env.strip():
            raise ValueError(f"model_profiles[{name!r}] 'api_key_env' must be a non-empty string")
        temperature = spec.get("temperature", 0.0)
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            raise ValueError(f"model_profiles[{name!r}] 'temperature' must be a number")
        max_tokens = spec.get("max_tokens")
        if max_tokens is not None and (
            isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0
        ):
            raise ValueError(f"model_profiles[{name!r}] 'max_tokens' must be a positive integer")
        timeout = spec.get("timeout")
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0
        ):
            raise ValueError(f"model_profiles[{name!r}] 'timeout' must be a positive number")
        thinking_disabled = spec.get("thinking_disabled", False)
        if not isinstance(thinking_disabled, bool):
            raise ValueError(f"model_profiles[{name!r}] 'thinking_disabled' must be a boolean")
        raw_queue_dir = spec.get("queue_dir")
        resolved_queue_dir: Path | None = None
        if raw_queue_dir is not None:
            if not isinstance(raw_queue_dir, str) or not raw_queue_dir.strip():
                raise ValueError(f"model_profiles[{name!r}] 'queue_dir' must be a non-empty string")
            resolved_queue_dir = Path(raw_queue_dir.strip()).expanduser()
            if not resolved_queue_dir.is_absolute():
                resolved_queue_dir = base_dir / resolved_queue_dir
        if provider == "queue" and resolved_queue_dir is None:
            raise ValueError(
                f"model_profiles[{name!r}] with provider='queue' requires 'queue_dir'"
            )
        profiles.append(
            ModelProfile(
                name=name,
                provider=provider,
                model=model.strip(),
                cli_cmd=cli_cmd.strip() if cli_cmd else None,
                reasoning_effort=reasoning_effort.strip() if reasoning_effort else None,
                base_url=base_url.strip() if base_url else None,
                api_key_env=api_key_env.strip(),
                temperature=float(temperature),
                max_tokens=max_tokens,
                timeout=float(timeout) if timeout is not None else None,
                queue_dir=resolved_queue_dir,
                thinking_disabled=thinking_disabled,
            )
        )
    return tuple(profiles)


def resolve_model_profile(
    section: str,
    key: str = "model_profile",
    settings: dict[str, Any] | None = None,
) -> ModelProfile:
    s = settings if settings is not None else load_settings()
    profiles = {p.name: p for p in parse_model_profiles(s)}
    sec = s.get(section)
    if not isinstance(sec, dict):
        raise ValueError(f"settings.{section}.{key} is not configured")
    name = sec.get(key)
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"settings.{section}.{key} must be a non-empty profile name")
    profile = profiles.get(name.strip())
    if profile is None:
        raise ValueError(f"settings.{section}.{key} references unknown model profile {name!r}")
    return profile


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
        if room.last24_model is not None and not cfg.has_model_profile(room.last24_model):
            raise ValueError(
                f"room {room.name!r} 'last24_model' references unknown model profile {room.last24_model!r}"
            )
        if room.midlayer_model is not None and not cfg.has_model_profile(room.midlayer_model):
            raise ValueError(
                f"room {room.name!r} 'midlayer_model' references unknown model profile {room.midlayer_model!r}"
            )
        if room.dir is not None and room.curator_context:
            digest_path = (room.dir / "digest.md").resolve()
            for ctx_path in room.curator_context:
                if ctx_path.resolve() == digest_path:
                    raise ValueError(
                        f"room {room.name!r} 'curator_context' must not include digest.md"
                    )

    seen_pairs: set[tuple[str, str]] = set()
    for src in cfg.source_configs:
        if src.watch and src.path is None:
            raise ValueError(f"source {src.adapter!r} has watch=true without 'path'")
        if src.card_model is not None and not cfg.has_model_profile(src.card_model):
            raise ValueError(
                f"source {src.adapter!r} references unknown model profile {src.card_model!r}"
            )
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

    for section, key in (
        ("card_gen", "model_profile"),
        ("entity_resolve", "judge_profile"),
        ("last24_summary", "model_profile"),
        ("midlayer", "model_profile"),
    ):
        sec = cfg.settings.get(section)
        if not isinstance(sec, dict) or key not in sec or sec[key] is None:
            continue
        ref = sec[key]
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"settings.{section}.{key} must be a non-empty string")
        if not cfg.has_model_profile(ref.strip()):
            raise ValueError(
                f"settings.{section}.{key} references unknown model profile {ref!r}"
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
    settings_dict = dict(settings_data or {})
    profiles = parse_model_profiles(settings_dict, base_dir=base_dir)
    cfg = Config(
        rooms=rooms,
        source_configs=sources,
        settings=settings_dict,
        base_dir=base_dir,
        model_profiles=profiles,
    )
    if validate:
        validate_config(cfg)
    return cfg


def load_settings(settings_path: Path | None = None) -> dict[str, Any]:
    path = settings_path or SETTINGS_FILE
    if settings_path is None and not path.exists():
        return {}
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
_AGY_INCLUDE_RE = re.compile(r"^\s*@\[[^\]]+\]\([^)]+\)\s*$", re.MULTILINE)
_CC_INCLUDE_RE = re.compile(
    r"^\s*@(?:~|\.\.?|/)?[^\s]+(?:/[^\s]+|\.md)\s*$", re.MULTILINE
)
_EMPTY_TAG_RE = re.compile(r"<([A-Za-z_][\w-]*)>\s*</\1>")


def strip_file_includes(text: str) -> str:
    """Strip unexpanded @-include lines and resulting empty XML-like wrappers."""
    cleaned = _AGY_INCLUDE_RE.sub("", text)
    cleaned = _CC_INCLUDE_RE.sub("", cleaned)
    while True:
        updated = _EMPTY_TAG_RE.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def read_persona_text(path: Path) -> str:
    """Read a room persona/entry file with standalone @-includes stripped."""
    return strip_file_includes(path.read_text(encoding="utf-8"))


def fill_username(text: str, settings: dict[str, Any] | None = None) -> str:
    return _USERNAME_RE.sub(user_name(settings), text)
