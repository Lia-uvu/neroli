"""卡片文本 → 向量 + 共享词表（中性工具，无聚类算法依赖）。

原本这些 helper 住在 clustering.py（crel 聚类模块）里，v2 索引层（graph.py /
cooccur.py / tag_wash.py）只借用其中的 embedding / 文本 / STOP 部分。crel 退役后
把这些中性 helper 抽到这里，clustering.py 整体删除。

  - get_embedding + 磁盘缓存：卡片正文 / tag 文本 → 向量（ollama 或 api 后端）。
  - card_text / card_entities：从卡片行取正文 / 实体标签。
  - cosine / mean_vec / center_embeddings：向量运算 + mean-centering。
  - GENERIC / STOP：建图前过滤的背景词 / 情绪词（词表在 config，settings 可调）。
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

from config import MEMORY, generic_tags, load_settings

VENDOR = Path(__file__).resolve().parents[1] / "vendor"
if VENDOR.exists() and str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

CACHE_DIR = MEMORY / "data" / ".emb_cache"


def card_text(c: dict | sqlite3.Row) -> str:
    parts = [c["headline"] or "", c["share"] or "", c["private"] or ""]
    return "\n".join(p for p in parts if p).strip()


def share_text(c: dict | sqlite3.Row) -> str:
    """跨房间语义匹配用的文本（仅 headline + share，不含 private）。"""
    return "\n".join(p for p in (c["headline"] or "", c["share"] or "") if p).strip()


def card_entities(c: dict | sqlite3.Row) -> list[str]:
    if isinstance(c, sqlite3.Row):
        return []
    generic = generic_tags()
    ents = [t.strip().lower() for t in (c.get("tags") or []) if t.strip()]
    return [e for e in ents if e and e not in generic]


def _env_from_dotenv() -> None:
    env_file = MEMORY / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


# ---- Embedding ----

def _cache_key(backend: str, model: str, text: str) -> Path:
    h = hashlib.sha1(f"{backend}|{model}|{text}".encode()).hexdigest()
    return CACHE_DIR / f"{backend}_{h}.json"


_EMBED_API_TIMEOUT = 30.0
_EMBED_OLLAMA_TIMEOUT = 120.0
_EMBED_API_TRANSPORT_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_EMBED_API_RETRYABLE_STATUS = frozenset({400}) | _EMBED_API_TRANSPORT_STATUS
_EMBED_API_MAX_RETRIES = 2
_EMBED_API_BACKOFF_BASE = 1.0


class EmbeddingTransportError(RuntimeError):
    """Raised when the embedding API fails due to timeout, network, rate-limit, or 5xx errors."""


def _embed_ollama(
    text: str, model: str = "nomic-embed-text", *, timeout: float = _EMBED_OLLAMA_TIMEOUT
) -> list[float]:
    base = load_settings().get("embedding", {}).get("ollama_url", "http://localhost:11434").rstrip("/")
    payload = text if ":" in text[:20] else f"search_document: {text}"
    req = urllib.request.Request(
        f"{base}/api/embeddings",
        data=json.dumps({"model": model, "prompt": payload}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())["embedding"]


def _read_http_error_detail(exc: urllib.error.HTTPError, limit: int = 500) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace").strip()[:limit]
    except Exception:
        return ""
    finally:
        try:
            exc.close()
        except Exception:
            pass


def _embed_api(
    text: str,
    model: str = "BAAI/bge-m3",
    *,
    timeout: float = _EMBED_API_TIMEOUT,
    max_retries: int = _EMBED_API_MAX_RETRIES,
    backoff_base: float = _EMBED_API_BACKOFF_BASE,
) -> list[float]:
    _env_from_dotenv()
    base = os.environ["CLAUDE_MEMORY_API_BASE_URL"].rstrip("/")
    key = os.environ["CLAUDE_MEMORY_API_KEY"]
    req = urllib.request.Request(
        f"{base}/embeddings",
        data=json.dumps({"model": model, "input": text}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    for attempt in range(max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())["data"][0]["embedding"]
        except urllib.error.HTTPError as exc:
            detail = _read_http_error_detail(exc)
            if exc.code in _EMBED_API_RETRYABLE_STATUS and attempt < max_retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            err_cls = (
                EmbeddingTransportError
                if exc.code in _EMBED_API_TRANSPORT_STATUS
                else RuntimeError
            )
            raise err_cls(
                f"embedding API failed with HTTP {exc.code} "
                f"(model={model}, chars={len(text)}): {detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            if attempt < max_retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            raise EmbeddingTransportError(
                f"embedding API request failed (model={model}, chars={len(text)}): {exc}"
            ) from exc
    raise AssertionError("unreachable")


def _embed_api_batch(
    texts: list[str],
    model: str = "BAAI/bge-m3",
    *,
    timeout: float = _EMBED_API_TIMEOUT,
    max_retries: int = _EMBED_API_MAX_RETRIES,
    backoff_base: float = _EMBED_API_BACKOFF_BASE,
) -> list[list[float]]:
    if not texts:
        return []
    _env_from_dotenv()
    base = os.environ["CLAUDE_MEMORY_API_BASE_URL"].rstrip("/")
    key = os.environ["CLAUDE_MEMORY_API_KEY"]
    req = urllib.request.Request(
        f"{base}/embeddings",
        data=json.dumps({"model": model, "input": texts}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    for attempt in range(max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())["data"]
            data_sorted = sorted(data, key=lambda item: int(item.get("index", 0)))
            vecs = [item["embedding"] for item in data_sorted]
            if len(vecs) != len(texts):
                raise RuntimeError(
                    f"embedding batch size mismatch: sent {len(texts)}, got {len(vecs)}"
                )
            return vecs
        except urllib.error.HTTPError as exc:
            detail = _read_http_error_detail(exc)
            if exc.code in _EMBED_API_RETRYABLE_STATUS and attempt < max_retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            err_cls = (
                EmbeddingTransportError
                if exc.code in _EMBED_API_TRANSPORT_STATUS
                else RuntimeError
            )
            raise err_cls(
                f"embedding batch API failed with HTTP {exc.code} "
                f"(model={model}, count={len(texts)}): {detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            if attempt < max_retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            raise EmbeddingTransportError(
                f"embedding batch API request failed (model={model}, count={len(texts)}): {exc}"
            ) from exc
    raise AssertionError("unreachable")


def get_embedding(
    text: str,
    backend: str = "ollama",
    model: str = "",
    *,
    timeout: float | None = None,
) -> list[float]:
    if not model:
        model = "nomic-embed-text" if backend == "ollama" else "BAAI/bge-m3"
    effective_timeout = (
        (_EMBED_OLLAMA_TIMEOUT if backend == "ollama" else _EMBED_API_TIMEOUT)
        if timeout is None
        else timeout
    )
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ck = _cache_key(backend, model, text)
    if ck.exists():
        return json.loads(ck.read_text())
    vec = (
        _embed_ollama(text, model, timeout=effective_timeout)
        if backend == "ollama"
        else _embed_api(
            text,
            model,
            timeout=effective_timeout,
            max_retries=0 if effective_timeout <= 10.0 else _EMBED_API_MAX_RETRIES,
        )
    )
    ck.write_text(json.dumps(vec))
    return vec


def get_embeddings_batch(
    texts: Sequence[str],
    backend: str = "ollama",
    model: str = "",
    *,
    batch_size: int = 32,
    timeout: float | None = None,
) -> dict[str, list[float]]:
    """Fetch embeddings for multiple texts with disk cache and batch API fallback."""
    if not model:
        model = "nomic-embed-text" if backend == "ollama" else "BAAI/bge-m3"
    effective_timeout = (
        (_EMBED_OLLAMA_TIMEOUT if backend == "ollama" else _EMBED_API_TIMEOUT)
        if timeout is None
        else timeout
    )
    unique_texts = list(dict.fromkeys(texts))
    if not unique_texts:
        return {}

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    result: dict[str, list[float]] = {}
    missing: list[str] = []
    for text in unique_texts:
        ck = _cache_key(backend, model, text)
        if ck.exists():
            result[text] = json.loads(ck.read_text())
        else:
            missing.append(text)

    if not missing:
        return result

    if backend == "api":
        step = max(1, int(batch_size))
        for start in range(0, len(missing), step):
            chunk = missing[start:start + step]
            try:
                vecs = _embed_api_batch(
                    chunk,
                    model,
                    timeout=effective_timeout,
                    max_retries=0 if effective_timeout <= 10.0 else _EMBED_API_MAX_RETRIES,
                )
                for text, vec in zip(chunk, vecs):
                    _cache_key(backend, model, text).write_text(json.dumps(vec))
                    result[text] = vec
            except EmbeddingTransportError:
                raise
            except Exception:
                for text in chunk:
                    result[text] = get_embedding(
                        text, backend=backend, model=model, timeout=effective_timeout
                    )
    else:
        for text in missing:
            result[text] = get_embedding(
                text, backend=backend, model=model, timeout=effective_timeout
            )
    return result


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def mean_vec(vecs: list[list[float]]) -> list[float]:
    n = len(vecs)
    return [sum(v[i] for v in vecs) / n for i in range(len(vecs[0]))]


def center_embeddings(embs: dict[str, list[float]]) -> dict[str, list[float]]:
    vecs = list(embs.values())
    mean = mean_vec(vecs)
    return {k: [x - m for x, m in zip(v, mean)] for k, v in embs.items()}


# ---- Packed Vector Matrix Cache (.npz) ----

_VEC_INDEX_CACHE: dict[Path, tuple[tuple[int, int], dict]] = {}


def vector_index_path(backend: str, model: str) -> Path:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", model)
    return CACHE_DIR / f"vec_index_{backend}_{slug}.npz"


def _resolve_embedding_target(
    backend: str | None = None, model: str | None = None
) -> tuple[str, str]:
    emb = load_settings().get("embedding", {})
    b = backend or emb.get("backend", "api")
    m = model or emb.get("model") or ("nomic-embed-text" if b == "ollama" else "BAAI/bge-m3")
    return b, m


def _pack_rows(
    pairs: list[tuple[str, Path]],
) -> tuple[list[str], list[list[float]]]:
    ids: list[str] = []
    vecs: list[list[float]] = []
    dim: int | None = None
    for cid, ck in pairs:
        if not ck.exists():
            continue
        vec = json.loads(ck.read_text(encoding="utf-8"))
        if not isinstance(vec, list) or not vec:
            continue
        if dim is None:
            dim = len(vec)
        if len(vec) != dim:
            continue
        ids.append(cid)
        vecs.append(vec)
    return ids, vecs


def _normalize_matrix(vecs: list[list[float]]):
    import numpy as np

    if not vecs:
        return np.zeros((0, 0), dtype=np.float32)
    mat = np.asarray(vecs, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 0.0, norms, 1.0)
    return (mat / norms).astype(np.float32)


def pack_vector_index(
    conn: sqlite3.Connection,
    *,
    backend: str | None = None,
    model: str | None = None,
) -> dict:
    """将已有磁盘 JSON 向量打成单份 L2 归一化 .npz 矩阵（零 API 调用）。"""
    import numpy as np

    b, m = _resolve_embedding_target(backend, model)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    rows = conn.execute(
        "SELECT card_id, headline, share, private FROM cards ORDER BY card_id"
    ).fetchall()

    full_pairs: list[tuple[str, Path]] = []
    share_pairs: list[tuple[str, Path]] = []
    for row in rows:
        cid = row["card_id"]
        ft = card_text(row)
        if ft:
            full_pairs.append((cid, _cache_key(b, m, ft)))
        st = share_text(row)
        if st:
            share_pairs.append((cid, _cache_key(b, m, st)))

    full_ids, full_vecs = _pack_rows(full_pairs)
    share_ids, share_vecs = _pack_rows(share_pairs)

    target = vector_index_path(b, m)
    fd, tmp_name = tempfile.mkstemp(prefix=".vec_tmp_", suffix=".npz", dir=str(CACHE_DIR))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with open(tmp_path, "wb") as f:
            np.savez(
                f,
                full_ids=np.asarray(full_ids, dtype=np.str_),
                full_vecs=_normalize_matrix(full_vecs),
                share_ids=np.asarray(share_ids, dtype=np.str_),
                share_vecs=_normalize_matrix(share_vecs),
            )
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    _VEC_INDEX_CACHE.pop(target, None)
    return {
        "path": str(target),
        "backend": b,
        "model": m,
        "full_count": len(full_ids),
        "share_count": len(share_ids),
    }


def load_vector_index(backend: str | None = None, model: str | None = None) -> dict | None:
    """加载已打包向量矩阵（按文件 mtime_ns + size 做进程内热缓存）。"""
    import numpy as np

    b, m = _resolve_embedding_target(backend, model)
    target = vector_index_path(b, m)
    if not target.is_file():
        return None
    st = target.stat()
    sig = (st.st_mtime_ns, st.st_size)
    cached = _VEC_INDEX_CACHE.get(target)
    if cached is not None and cached[0] == sig:
        return cached[1]
    with np.load(target, allow_pickle=False) as data:
        full_ids = data["full_ids"].tolist()
        full_vecs = np.asarray(data["full_vecs"], dtype=np.float32)
        share_ids = data["share_ids"].tolist()
        share_vecs = np.asarray(data["share_vecs"], dtype=np.float32)
    bundle = {
        "full_idx": {cid: idx for idx, cid in enumerate(full_ids)},
        "full_vecs": full_vecs,
        "share_idx": {cid: idx for idx, cid in enumerate(share_ids)},
        "share_vecs": share_vecs,
    }
    _VEC_INDEX_CACHE[target] = (sig, bundle)
    return bundle
