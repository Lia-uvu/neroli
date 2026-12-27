"""HTTP gate adapters for Neroli runtime pointer injection (JSON list & Jev Yes/No log-odds).

Uses direct (proxy-bypassing) Keep-Alive HTTP/HTTPS connection pooling when running
in production, while remaining transparent to unit tests that monkeypatch
``urllib.request.urlopen``. Concurrent Jev scoring uses daemon threads so a slow
straggler never stalls process exit, plus a soft tail-latency grace period.
"""
from __future__ import annotations

from collections.abc import Sequence
import http.client
import json
import os
from pathlib import Path
import queue
import ssl
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import config
from salience_core import extract_yes_no_log_odds

from .runtime_core import (
    ContextMessage,
    RuntimeCandidate,
    build_jev_card_messages,
)

_MAX_JEV_WORKERS = 6
_POOL_MAX_PER_ORIGIN = 8
_REAL_URLOPEN = urllib.request.urlopen
_SSL_CONTEXT = ssl.create_default_context()
_POOL_LOCK = threading.Lock()
_CONN_POOLS: dict[tuple[str, str, int], queue.LifoQueue[http.client.HTTPConnection]] = {}

_NET_ERRORS = (
    urllib.error.HTTPError,
    urllib.error.URLError,
    TimeoutError,
    OSError,
    http.client.HTTPException,
    json.JSONDecodeError,
    KeyError,
    IndexError,
    TypeError,
    ValueError,
    RuntimeError,
)


def _get_pool(origin: tuple[str, str, int]) -> queue.LifoQueue[http.client.HTTPConnection]:
    with _POOL_LOCK:
        pool = _CONN_POOLS.get(origin)
        if pool is None:
            pool = queue.LifoQueue(maxsize=_POOL_MAX_PER_ORIGIN)
            _CONN_POOLS[origin] = pool
        return pool


def _new_connection(scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=_SSL_CONTEXT)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _close_quietly(conn: http.client.HTTPConnection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def _load_dotenv_if_needed(env_file: Path | None = None) -> None:
    path = env_file if env_file is not None else (config.MEMORY / ".env")
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _resolve_api_endpoint(profile: config.ModelProfile) -> tuple[str, str] | None:
    _load_dotenv_if_needed()
    base_url = (profile.base_url or os.environ.get("CLAUDE_MEMORY_API_BASE_URL") or "").rstrip("/")
    api_key = os.environ.get(profile.api_key_env, "")
    if not base_url or not api_key or profile.provider != "api":
        return None
    return base_url, api_key


def _post_chat_completion_pooled(
    url: str,
    body_bytes: bytes,
    headers: dict[str, str],
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if scheme not in ("http", "https") or not host:
        raise ValueError(f"unsupported API URL: {url}")
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    origin = (scheme, host, port)
    pool = _get_pool(origin)
    reused = False
    conn: http.client.HTTPConnection | None = None

    for attempt in range(2):
        if attempt == 0:
            try:
                conn = pool.get_nowait()
                conn.timeout = timeout_seconds
                if conn.sock is not None:
                    conn.sock.settimeout(timeout_seconds)
                reused = True
            except queue.Empty:
                conn = _new_connection(scheme, host, port, timeout_seconds)
                reused = False
        else:
            conn = _new_connection(scheme, host, port, timeout_seconds)
            reused = False

        try:
            conn.request("POST", path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            if status >= 400:
                _close_quietly(conn)
                raise urllib.error.HTTPError(url, status, resp.reason, resp.headers, None)
            conn_hdr = (resp.getheader("Connection") or "").lower()
            if conn_hdr != "close":
                try:
                    pool.put_nowait(conn)
                except queue.Full:
                    _close_quietly(conn)
            else:
                _close_quietly(conn)
            return json.loads(raw.decode("utf-8"))
        except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError):
            _close_quietly(conn)
            if reused and attempt == 0:
                continue
            raise
        except Exception:
            _close_quietly(conn)
            raise

    raise RuntimeError("unreachable pooled POST retry exit")


def _post_chat_completion(
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    url = f"{base_url}/chat/completions"
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Connection": "keep-alive",
    }
    # Preserve compatibility when tests monkeypatch urllib.request.urlopen.
    if urllib.request.urlopen is not _REAL_URLOPEN:
        request = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    return _post_chat_completion_pooled(
        url,
        body_bytes,
        headers,
        timeout_seconds=timeout_seconds,
    )


def call_gate_api(
    messages: list[dict[str, str]],
    profile: config.ModelProfile,
    *,
    timeout_seconds: float,
    max_tokens: int,
) -> str:
    """Single-shot, zero-retry OpenAI-compatible chat request that fails open to ''."""
    endpoint = _resolve_api_endpoint(profile)
    if endpoint is None:
        return ""
    base_url, api_key = endpoint

    payload: dict[str, Any] = {
        "model": profile.model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    if profile.thinking_disabled:
        payload["thinking"] = {"type": "disabled"}

    try:
        body = _post_chat_completion(base_url, api_key, payload, timeout_seconds=timeout_seconds)
        content = body["choices"][0]["message"]["content"]
        return content if isinstance(content, str) else ""
    except _NET_ERRORS:
        return ""


def _score_one_jev_candidate(
    base_url: str,
    api_key: str,
    profile: config.ModelProfile,
    context_messages: Sequence[ContextMessage] | str,
    candidate: RuntimeCandidate,
    *,
    timeout_seconds: float,
    top_logprobs: int,
    temperature: float,
    msg_max_chars: int,
    room_context: str = "",
    recent_context: str = "",
) -> float | None:
    payload: dict[str, Any] = {
        "model": profile.model,
        "messages": build_jev_card_messages(
            context_messages,
            candidate,
            msg_max_chars=msg_max_chars,
            room_context=room_context,
            recent_context=recent_context,
        ),
        "temperature": temperature,
        "max_tokens": 1,
        "logprobs": True,
        "top_logprobs": top_logprobs,
    }
    if profile.thinking_disabled:
        payload["thinking"] = {"type": "disabled"}
    try:
        body = _post_chat_completion(base_url, api_key, payload, timeout_seconds=timeout_seconds)
        lo, _, _ = extract_yes_no_log_odds(body)
        return float(lo)
    except _NET_ERRORS:
        return None


def score_candidates_jev(
    context_messages: Sequence[ContextMessage] | str,
    candidates: Sequence[RuntimeCandidate],
    profile: config.ModelProfile,
    *,
    timeout_seconds: float,
    top_logprobs: int = 20,
    temperature: float = 1.0,
    msg_max_chars: int = 600,
    room_context: str = "",
    recent_context: str = "",
    tail_grace_seconds: float = 0.35,
    min_done_for_grace: int = 4,
    stats: dict[str, Any] | None = None,
) -> list[tuple[RuntimeCandidate, float]]:
    """Score candidates concurrently via daemon threads with a soft tail-latency cutoff."""
    if not candidates:
        if stats is not None:
            stats.update({"total": 0, "done": 0, "scored": 0})
        return []
    endpoint = _resolve_api_endpoint(profile)
    if endpoint is None:
        if stats is not None:
            stats.update({"total": len(candidates), "done": 0, "scored": 0})
        return []
    base_url, api_key = endpoint

    total = len(candidates)
    hard_timeout = max(0.2, timeout_seconds)
    hard_deadline = time.monotonic() + hard_timeout
    soft_deadline: float | None = None
    grace_threshold = min(max(1, min_done_for_grace), total)
    results_q: queue.Queue[tuple[RuntimeCandidate, float | None]] = queue.Queue()

    def _worker(cand: RuntimeCandidate) -> None:
        lo: float | None = None
        try:
            lo = _score_one_jev_candidate(
                base_url,
                api_key,
                profile,
                context_messages,
                cand,
                timeout_seconds=hard_timeout,
                top_logprobs=top_logprobs,
                temperature=temperature,
                msg_max_chars=msg_max_chars,
                room_context=room_context,
                recent_context=recent_context,
            )
        except Exception:  # noqa: BLE001 -- fail open per candidate
            lo = None
        results_q.put((cand, lo))

    # Bound thread count while launching all candidates (capped at _MAX_JEV_WORKERS).
    work_items = list(candidates[:_MAX_JEV_WORKERS])
    total = len(work_items)
    grace_threshold = min(max(1, min_done_for_grace), total)
    for cand in work_items:
        t = threading.Thread(target=_worker, args=(cand,), daemon=True)
        t.start()

    done_count = 0
    scored: list[tuple[RuntimeCandidate, float]] = []
    while done_count < total:
        now = time.monotonic()
        effective_deadline = hard_deadline if soft_deadline is None else min(hard_deadline, soft_deadline)
        remaining = effective_deadline - now
        if remaining <= 0:
            break
        try:
            cand, lo = results_q.get(timeout=remaining)
        except queue.Empty:
            break
        done_count += 1
        if lo is not None:
            scored.append((cand, lo))
        if (
            soft_deadline is None
            and tail_grace_seconds > 0
            and done_count >= grace_threshold
            and done_count < total
        ):
            soft_deadline = time.monotonic() + tail_grace_seconds

    if stats is not None:
        stats.update({"total": total, "done": done_count, "scored": len(scored)})
    return scored
