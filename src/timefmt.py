"""Local-timezone timestamp formatting.

Leaf utility shared by the context, search, and tempo modules.
Reads the display timezone from settings.json ("timezone" key, default
Asia/Shanghai).  Callers can resolve it at the start of each operation so a
settings change takes effect without restarting a long-lived process.
"""
from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

from config import load_settings

DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def configured_timezone() -> ZoneInfo:
    """Return the timezone currently configured in settings.json."""
    return ZoneInfo(load_settings().get("timezone", "Asia/Shanghai"))


def parse_time_bound(
    value: str,
    *,
    end: bool = False,
    tz: dt.tzinfo | None = None,
    require_tz: bool = False,
) -> str:
    """Parse a date or ISO timestamp bound and normalize it to UTC ``Z``."""
    text = value.strip()
    if not text:
        raise ValueError("empty time bound")
    if DATE_ONLY_RE.fullmatch(text):
        day = dt.date.fromisoformat(text)
        boundary = dt.time(23, 59, 59, 999999) if end else dt.time(0, 0, 0)
        parsed = dt.datetime.combine(day, boundary, tzinfo=tz or configured_timezone())
    else:
        if require_tz and "T" not in text:
            raise ValueError("timestamp must include 'T' separator")
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            if require_tz:
                raise ValueError("timestamp must include timezone")
            parsed = parsed.replace(tzinfo=tz or configured_timezone())
    return parsed.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def normalize_time_bound(
    value: str | None,
    *,
    end: bool = False,
    tz: dt.tzinfo | None = None,
) -> str | None:
    """Normalize a time bound to UTC ``Z``, leaving invalid inputs unchanged."""
    if not value:
        return value
    try:
        return parse_time_bound(value, end=end, tz=tz, require_tz=False)
    except ValueError:
        return value


def format_local_timestamp(value: str | None, tz: dt.tzinfo | None = None) -> str:
    if not value:
        return ""
    try:
        normalized = value.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(tz or configured_timezone()).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value[:16].replace("T", " ")


def format_local_date_time(
    value: str | None,
    tz: dt.tzinfo | None = None,
) -> tuple[str, str]:
    if not value:
        return ("", "")
    try:
        normalized = value.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        local = parsed.astimezone(tz or configured_timezone())
        return (local.strftime("%Y-%m-%d"), local.strftime("%H:%M"))
    except ValueError:
        parts = value[:16].replace("T", " ").split(" ", 1)
        return (parts[0], parts[1] if len(parts) > 1 else "")
