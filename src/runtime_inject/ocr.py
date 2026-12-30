"""Local macOS Vision OCR integration and in-memory LRU cache for runtime_inject.

Keeps subprocess execution strictly isolated from pure core logic. All errors
(missing binary, unreadable image, timeout, malformed JSON) fail open so the
PreInvocation hook degrades gracefully to text-only retrieval.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
import json
import os
from pathlib import Path
import subprocess
import threading

import config

from .core import ContextMessage, format_message_with_ocr

__all__ = [
    "DEFAULT_OCR_BINARY",
    "OcrCache",
    "enrich_messages_with_ocr",
    "ocr_images",
    "resolve_ocr_binary",
]

DEFAULT_OCR_BINARY = config.MEMORY / "data" / "vision-ocr"

_CacheKey = tuple[str, int, int]


class OcrCache:
    """Thread-safe LRU cache keyed by ``(path, mtime_ns, size_bytes)``."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[_CacheKey, str] = OrderedDict()

    def get(self, key: _CacheKey) -> str | None:
        with self._lock:
            val = self._entries.get(key)
            if val is None:
                return None
            self._entries.move_to_end(key)
            return val

    def put(self, key: _CacheKey, value: str) -> None:
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                self._entries[key] = value
                return
            self._entries[key] = value
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def resolve_ocr_binary(
    configured: str = "",
    *,
    base_dir: Path | None = None,
) -> Path | None:
    """Resolve and verify an executable OCR helper binary, or return ``None``."""
    raw = (configured or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = (base_dir if base_dir is not None else config.MEMORY) / candidate
    else:
        candidate = DEFAULT_OCR_BINARY
    try:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    except OSError:
        return None
    return None


def ocr_images(
    paths: Sequence[str],
    *,
    binary: Path | None = None,
    timeout_seconds: float = 1.2,
    cache: OcrCache | None = None,
) -> dict[str, str]:
    """Run OCR on image paths (with optional LRU cache). Strictly fail-open."""
    if not paths:
        return {}

    unique_paths: list[str] = []
    seen: set[str] = set()
    for p in paths:
        cleaned = (p or "").strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique_paths.append(cleaned)

    out: dict[str, str] = {}
    uncached: list[str] = []
    key_by_path: dict[str, _CacheKey] = {}

    for path_str in unique_paths:
        try:
            st = Path(path_str).stat()
        except OSError:
            continue
        key: _CacheKey = (path_str, st.st_mtime_ns, st.st_size)
        key_by_path[path_str] = key
        if cache is not None:
            cached = cache.get(key)
            if cached is not None:
                out[path_str] = cached
                continue
        uncached.append(path_str)

    if not uncached or binary is None:
        return out

    try:
        proc = subprocess.run(
            [str(binary), *uncached],
            capture_output=True,
            text=True,
            timeout=max(0.1, float(timeout_seconds)),
            check=False,
        )
        if proc.returncode != 0:
            return out
        payload = json.loads(proc.stdout)
        if not isinstance(payload, list):
            return out
        for item in payload:
            if not isinstance(item, dict):
                continue
            item_path = item.get("path")
            item_text = item.get("text")
            if not isinstance(item_path, str) or not isinstance(item_text, str):
                continue
            if item_path not in key_by_path:
                continue
            out[item_path] = item_text
            if cache is not None:
                cache.put(key_by_path[item_path], item_text)
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError, ValueError):
        return out

    return out


def enrich_messages_with_ocr(
    messages: Sequence[ContextMessage],
    *,
    binary_path: str = "",
    base_dir: Path | None = None,
    timeout_seconds: float = 1.2,
    max_images_per_message: int = 5,
    max_chars_per_image: int = 10000,
    max_total_chars_per_message: int = 10000,
    cache: OcrCache | None = None,
) -> list[ContextMessage]:
    """Attach OCR snippets to messages that carry ``media_paths`` (single batched call)."""
    if not messages or max_images_per_message <= 0 or max_total_chars_per_message <= 0:
        return list(messages)

    batch_paths: list[str] = []
    seen: set[str] = set()
    for msg in messages:
        for path_str in msg.media_paths[:max_images_per_message]:
            if path_str and path_str not in seen:
                seen.add(path_str)
                batch_paths.append(path_str)

    if not batch_paths:
        return list(messages)

    binary = resolve_ocr_binary(binary_path, base_dir=base_dir)
    if binary is None:
        return list(messages)

    ocr_by_path = ocr_images(
        batch_paths,
        binary=binary,
        timeout_seconds=timeout_seconds,
        cache=cache,
    )
    if not ocr_by_path:
        return list(messages)

    return [
        format_message_with_ocr(
            msg,
            ocr_by_path,
            max_images=max_images_per_message,
            max_chars_per_image=max_chars_per_image,
            max_total_chars=max_total_chars_per_message,
        )
        for msg in messages
    ]
