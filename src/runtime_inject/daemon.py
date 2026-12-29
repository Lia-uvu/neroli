"""Lightweight persistent Unix-domain-socket daemon for Neroli runtime_inject.

Keeps ``jieba`` dictionary, config (auto-reloaded on mtime change), and pooled
HTTPS Keep-Alive connections warm in memory so AGY PreInvocation hooks avoid
per-turn cold-start latency. Always fails open with ``{}`` on malformed requests.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socketserver
import sys
import threading
from typing import Any

import config
from db import DB
import policy

from .cooc import CooccurrenceCache
from .core import parse_runtime_config
from .orchestrator import open_readonly_db, run_runtime_inject

DEFAULT_SOCKET_PATH = config.MEMORY / "data" / "runtime-inject.sock"


class _ConfigCache:
    """Thread-safe mtime-keyed cache for ``config.load()``."""

    def __init__(self, settings_path: Path | None = None, rooms_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._settings_path = settings_path or (config.MEMORY / "config" / "settings.json")
        self._rooms_path = rooms_path or (config.MEMORY / "config" / "rooms.json")
        self._mtime_sig: tuple[float, float] | None = None
        self._cfg: config.Config | None = None

    def _current_sig(self) -> tuple[float, float]:
        def _mt(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return -1.0

        return (_mt(self._settings_path), _mt(self._rooms_path))

    def get(self) -> config.Config | None:
        with self._lock:
            sig = self._current_sig()
            if self._cfg is not None and self._mtime_sig == sig:
                return self._cfg
            try:
                cfg_obj = config.load()
            except (FileNotFoundError, ValueError, OSError):
                return self._cfg
            self._cfg = cfg_obj
            self._mtime_sig = sig
            return cfg_obj


def _build_agy_output(pointer_block: str) -> dict[str, Any]:
    if pointer_block:
        return {"injectSteps": [{"systemMessage": {"systemMessage": pointer_block}}]}
    return {}


class _RuntimeRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: RuntimeDaemonServer = self.server  # type: ignore[assignment]
        try:
            raw_line = self.rfile.readline(2 * 1024 * 1024)
            if not raw_line:
                return
            req = json.loads(raw_line.decode("utf-8"))
            if not isinstance(req, dict):
                self._send({"output": {}})
                return

            payload = req.get("payload")
            if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
                self._send({"output": {}})
                return

            viewer = str(req.get("viewer") or "").strip() or "share-only"
            if viewer == "share-only":
                self._send({"output": {}})
                return

            query = str(payload.get("lastUserInput") or "")
            conv_id = str(payload.get("conversationId") or req.get("conversation_id") or "default")
            raw_steps = payload.get("initialNumSteps")
            step_count = (
                raw_steps if isinstance(raw_steps, int) and not isinstance(raw_steps, bool) else None
            )

            raw_state = req.get("state_file")
            state_file: Path | None = Path(raw_state) if isinstance(raw_state, str) and raw_state else None
            transcript_path: Path | None = None
            art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
            if art_dir:
                if state_file is None:
                    state_file = Path(art_dir) / "scratch" / ".neroli_runtime_state.json"
                transcript_path = Path(art_dir) / ".system_generated" / "logs" / "transcript.jsonl"

            raw_muted = req.get("muted_file")
            muted_file = Path(raw_muted) if isinstance(raw_muted, str) and raw_muted else None

            res = run_runtime_inject(
                query,
                viewer,
                db_path=server.db_path,
                state_file=state_file,
                conversation_id=conv_id,
                step_count=step_count,
                transcript_path=transcript_path,
                muted_cards_file=muted_file,
                cfg_override=server.cfg_override if server.cfg_override is not None else server.cfg_cache.get(),
                cooc_cache=server.cooc_cache,
                via="daemon",
                log_path=server.log_path,
            )
            self._send({"output": _build_agy_output(res.pointer_block)})
        except Exception as exc:  # noqa: BLE001 -- daemon must fail open
            print(f"[runtime-inject-daemon] request error={type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            try:
                self._send({"output": {}})
            except OSError:
                pass

    def _send(self, obj: dict[str, Any]) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.wfile.write(data)
        self.wfile.flush()


class RuntimeDaemonServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        socket_path: Path = DEFAULT_SOCKET_PATH,
        *,
        db_path: Path = DB,
        cfg_override: config.Config | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.db_path = Path(db_path)
        self.cfg_override = cfg_override
        self.log_path = log_path
        self.cfg_cache = _ConfigCache()
        self.cooc_cache = CooccurrenceCache()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass
        super().__init__(str(self.socket_path), _RuntimeRequestHandler)
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass

    def cleanup_socket(self) -> None:
        try:
            if self.socket_path.exists():
                self.socket_path.unlink()
        except OSError:
            pass


def _warm_up() -> None:
    try:
        import jieba  # noqa: PLC0415

        jieba.setLogLevel(60)
        jieba.initialize()
    except Exception:  # noqa: BLE001 -- warm-up is best-effort
        pass


def serve_forever(
    socket_path: Path = DEFAULT_SOCKET_PATH,
    *,
    db_path: Path = DB,
) -> int:
    _warm_up()
    server = RuntimeDaemonServer(socket_path=socket_path, db_path=db_path)
    # Prime config and co-occurrence caches once before accepting connections.
    cfg = server.cfg_cache.get()
    if cfg is not None:
        rt_cfg = parse_runtime_config(cfg.settings)
        if rt_cfg.cooc_expand_top_k > 0:
            views = [
                policy.parse_view(r.name)
                for r in cfg.rooms
                if r.has_output("runtime_inject")
            ]
            server.cooc_cache.warm_up(
                server.db_path,
                views,
                min_count=rt_cfg.cooc_min_count,
                generic_frac=rt_cfg.cooc_generic_frac,
                opener=open_readonly_db,
            )

    def _stop(signum: int, _frame: Any) -> None:
        print(f"[runtime-inject-daemon] received signal {signum}, shutting down", file=sys.stderr, flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    print(
        f"[runtime-inject-daemon] listening on {server.socket_path} (db={server.db_path})",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        server.cleanup_socket()
    return 0
