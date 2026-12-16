"""在线实体去重：把新卡带来的新 tag 归并到已有规范实体（增量、幂等）。

每出新卡后在 rebuild_index 建图前跑一遍（也支持 --rewash 全量重洗）：

  1. 对 df >= min_df（默认 2）的未映射 tag，按 df 从高到低分波次处理：
     - 用裸词 embedding（宽召回）+ 字面包含 + 卡片上下文质心重排取 top_k 候选；
     - 波内防碰撞延迟：高相似/字面包含的同波词推迟到下一波，确保先建后合；
     - 有候选时附代表卡片 headline 送裁判判定是否同指/同义合并；无候选直接建新实体。
  2. 对 df < min_df（即 df = 1）的未映射 tag，做两阶段归并与互碰：
     - 阶段 1：尝试单向归并到已有实体（已审过的老 df=1 仅在新增实体命中候选时重检）；
     - 阶段 2：新 df=1 在高相似/字面包含近邻小组内互碰，确认同指即一起晋升为正式实体；
     - 未合并的 df=1 在 tag_resolve_state 记录审查水位，稳态零 LLM 调用。

绝不修改 card_tags 原文；所有映射仅写入 entities / tag_entity_map，随时可无损重洗。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import random
import re
import sqlite3
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor"))

from config import load_settings, resolve_model_profile  # noqa: E402
from db import DB, connect, create_pipeline_run, record_model_call  # noqa: E402
from embedding import _env_from_dotenv, get_embedding, get_embeddings_batch, load_vector_index  # noqa: E402
from model import APIChatModel, build_model_from_profile, model_attempts  # noqa: E402

DEFAULT_JUDGE_PROFILE = "default"
_WAVE_SIZE = 120
_PAIR_BATCH_SIZE = 6
_PAIR_MAX_GROUP_SIZE = 8
_PAIR_WAVE_BATCHES = 10

PROMPT_HEADER = """你在帮个人记忆系统做标签实体去重。下面每条是一个【新标签】（附代表卡片标题）和若干【候选已有实体】（附代表卡片标题）。
判断新标签在她的语境下，是否与某个候选指向同一个对象、事件或同义议题；只有真正同指或同义换说法才填 merge_into，否则填 null。

判断参考：
- 应合并（同指/同义换说法）：「求职焦虑 / 找工作焦虑 / 就业焦虑」、「模型下架 / 模型退役 / 模型下线」、「经期 / 姨妈」、「ai伴侣 / companion」；
- 不合并（上下位、具体与笼统大类、仅相关或不同对象）：「求职」vs「求职焦虑」、「蒸蛋」vs「做饭」、「身体不适」vs「健康」、「邮箱」vs「邮件」、「agents.md」vs「claude.md」；
- 同词异义请结合标题判断（例如去年初识的旧回忆 vs 明年二月退役倒计时），拿不准就填 null。

只输出 JSON 数组，必须覆盖全部待判条目（不可遗漏或改名），每条一个元素：{"tag":"新标签","merge_into":"某个候选 或 null"}；merge_into 只能原样填该条自己「候选」里的某一项或 null，不能填同批其他待判标签，也不能自造新词。不要解释。

待判：
"""

PAIR_CLUSTER_PROMPT_HEADER = """你在帮个人记忆系统整理只出现过一次的零散标签。下面每个【小组】包含若干字面或语义相近的标签及其卡片标题。
如果组内有 2 个或以上标签在她的语境下指向同一个对象、事件或同义议题，请把它们归成一簇，并从该簇里挑一个最自然简洁的词作为 canonical；如果组内标签其实各指各的事、只是相关或宽窄不同，就让 groups 为空数组 []。
注意不要把意思相反、指代对象不同或只是共享词根但主题不同的词强行合并（例如「反模板」vs「模板」、「别人家的claude」vs「我的claude」、「前端设计」vs「材料设计」）。

只输出 JSON 数组，必须覆盖全部小组 id，每项格式：
{"group_id": 1, "groups": [{"canonical": "规范名", "members": ["标签1", "标签2"]}]}
注意：members 里的每个标签必须来自该小组且不可重复，每簇至少 2 个标签，canonical 必须是 members 之一。不要解释。

待判小组：
"""


def _er_settings() -> dict:
    return load_settings().get("entity_resolve", {})


def _blob(vec: list[float] | np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def _unblob(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)


def _embed_settings() -> tuple[str, str]:
    es = load_settings().get("embedding", {})
    return es.get("backend", "api"), es.get("model", "")


def _clean_headline(text: str | None, max_chars: int) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if not s or max_chars <= 0:
        return ""
    if len(s) <= max_chars:
        return s
    return s[: max(1, max_chars - 1)].rstrip() + "…"


def _unit_vec(vec: np.ndarray | list[float]) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    return (arr / norm).astype(np.float32) if norm > 1e-12 else arr


def populate_embeddings(conn: sqlite3.Connection) -> int:
    """Fill name_embedding for entities missing it. Returns count embedded."""
    backend, model = _embed_settings()
    rows = conn.execute(
        "SELECT entity_id, canonical_name FROM entities WHERE name_embedding IS NULL"
    ).fetchall()
    if not rows:
        return 0
    vecs = get_embeddings_batch(
        [r["canonical_name"] for r in rows], backend=backend, model=model
    )
    for r in rows:
        vec = vecs[r["canonical_name"]]
        conn.execute(
            "UPDATE entities SET name_embedding = ? WHERE entity_id = ?",
            (_blob(vec), r["entity_id"]),
        )
    conn.commit()
    return len(rows)


def _entity_matrix(conn: sqlite3.Connection):
    rows = conn.execute(
        "SELECT entity_id, canonical_name, name_embedding FROM entities "
        "WHERE name_embedding IS NOT NULL ORDER BY entity_id"
    ).fetchall()
    if not rows:
        return [], [], None
    ids = [int(r["entity_id"]) for r in rows]
    names = [r["canonical_name"] for r in rows]
    mat = np.vstack([_unblob(r["name_embedding"]) for r in rows]).astype(np.float32)
    mat /= np.clip(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12, None)
    return ids, names, mat


def _unresolved_tag_dfs(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    rows = conn.execute(
        """
        SELECT ct.tag AS tag, COUNT(DISTINCT ct.card_id) AS df
        FROM card_tags ct
        LEFT JOIN tag_entity_map m ON m.tag = ct.tag
        WHERE m.tag IS NULL
        GROUP BY ct.tag
        ORDER BY df DESC, ct.tag ASC
        """
    ).fetchall()
    return [(r["tag"], int(r["df"])) for r in rows]


def _unresolved_tags(conn: sqlite3.Connection, min_df: int | None = None) -> list[str]:
    if min_df is None:
        min_df = int(_er_settings().get("min_df", 2))
    return [tag for tag, df in _unresolved_tag_dfs(conn) if df >= min_df]


# ---- 上下文向量与标题聚合 ----

def _load_card_context_vecs(backend: str, model: str) -> dict[str, np.ndarray]:
    """从预打包 vector_index 加载 mean-centered 卡片向量；缺失时返回空字典。"""
    vi = load_vector_index(backend, model)
    if vi is None:
        return {}
    full_vecs = vi.get("full_vecs")
    full_idx = vi.get("full_idx")
    if full_vecs is None or full_idx is None or getattr(full_vecs, "size", 0) == 0:
        return {}
    centered = full_vecs.astype(np.float32) - full_vecs.mean(axis=0, keepdims=True)
    norms = np.clip(np.linalg.norm(centered, axis=1, keepdims=True), 1e-12, None)
    unit = (centered / norms).astype(np.float32)
    return {cid: unit[pos] for cid, pos in full_idx.items()}


class _ContextStore:
    """维护 tag 与实体的代表 headline 和卡片上下文质心，并在合并/建新时增量更新。"""

    def __init__(
        self,
        conn: sqlite3.Connection,
        card_vecs: dict[str, np.ndarray],
        *,
        headline_samples: int = 2,
        headline_max_chars: int = 48,
    ) -> None:
        self.card_vecs = card_vecs
        self.headline_samples = max(0, int(headline_samples))
        self.headline_max_chars = max(8, int(headline_max_chars))

        self.tag_cards: dict[str, list[str]] = defaultdict(list)
        self.tag_headlines: dict[str, list[str]] = {}
        self.tag_ctx: dict[str, np.ndarray | None] = {}

        self.ent_cards: dict[int, set[str]] = defaultdict(set)
        self.ent_headlines: dict[int, list[str]] = {}
        self.ent_ctx: dict[int, np.ndarray | None] = {}

        self._load(conn)

    def _mean_card_vec(self, cids: list[str] | set[str]) -> np.ndarray | None:
        vecs = [self.card_vecs[cid] for cid in cids if cid in self.card_vecs]
        if not vecs:
            return None
        return _unit_vec(np.mean(np.stack(vecs, axis=0), axis=0))

    def _dedup_append_headlines(
        self, target: list[str], incoming: list[str]
    ) -> list[str]:
        seen = set(target)
        out = list(target)
        for hl in incoming:
            if hl and hl not in seen:
                seen.add(hl)
                out.append(hl)
                if len(out) >= self.headline_samples:
                    break
        return out[: self.headline_samples]

    def _load(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            """
            SELECT ct.tag AS tag, c.card_id AS card_id, c.headline AS headline
            FROM card_tags ct
            JOIN cards c ON c.card_id = ct.card_id
            ORDER BY c.timestamp DESC, c.card_id DESC
            """
        ).fetchall()
        tag_hl: dict[str, list[str]] = defaultdict(list)
        for r in rows:
            tag = r["tag"]
            cid = r["card_id"]
            self.tag_cards[tag].append(cid)
            if self.headline_samples > 0:
                hl = _clean_headline(r["headline"], self.headline_max_chars)
                if hl and len(tag_hl[tag]) < self.headline_samples and hl not in tag_hl[tag]:
                    tag_hl[tag].append(hl)

        for tag, cids in self.tag_cards.items():
            self.tag_headlines[tag] = tag_hl.get(tag, [])
            self.tag_ctx[tag] = self._mean_card_vec(cids)

        ent_rows = conn.execute(
            """
            SELECT m.entity_id AS entity_id, m.tag AS tag
            FROM tag_entity_map m
            """
        ).fetchall()
        for r in ent_rows:
            eid = int(r["entity_id"])
            tag = r["tag"]
            self.ent_cards[eid].update(self.tag_cards.get(tag, ()))
            if self.headline_samples > 0:
                self.ent_headlines[eid] = self._dedup_append_headlines(
                    self.ent_headlines.get(eid, []),
                    self.tag_headlines.get(tag, []),
                )
        for eid, cids in self.ent_cards.items():
            self.ent_ctx[eid] = self._mean_card_vec(cids)

    def bind_tag_to_entity(self, tag: str, entity_id: int) -> None:
        cids = self.tag_cards.get(tag, ())
        if cids:
            self.ent_cards[entity_id].update(cids)
            self.ent_ctx[entity_id] = self._mean_card_vec(self.ent_cards[entity_id])
        elif entity_id not in self.ent_ctx:
            self.ent_ctx[entity_id] = None
        if self.headline_samples > 0:
            self.ent_headlines[entity_id] = self._dedup_append_headlines(
                self.ent_headlines.get(entity_id, []),
                self.tag_headlines.get(tag, []),
            )


class _EntityIndex:
    """内存规范实体索引：维护向量矩阵与上下文映射，随建新/合并即时更新。"""

    def __init__(self, conn: sqlite3.Connection, ctx: _ContextStore) -> None:
        ids, names, mat = _entity_matrix(conn)
        self.ids: list[int] = ids
        self.names: list[str] = names
        self.mat: np.ndarray | None = mat
        self.name_to_id: dict[str, int] = dict(zip(names, ids))
        self.ctx = ctx
        self._pending_rows: list[np.ndarray] = []

    def _flush(self) -> None:
        if not self._pending_rows:
            return
        added = np.vstack(self._pending_rows).astype(np.float32)
        self._pending_rows.clear()
        self.mat = added if self.mat is None else np.vstack([self.mat, added])

    def entity_ctx_list(self, start_idx: int = 0) -> list[np.ndarray | None]:
        return [self.ctx.ent_ctx.get(eid) for eid in self.ids[start_idx:]]

    def add_entity(self, name: str, raw_vec: list[float] | np.ndarray, conn: sqlite3.Connection) -> int:
        existing = self.name_to_id.get(name)
        if existing is not None:
            return existing
        cur = conn.execute(
            "INSERT INTO entities (canonical_name, name_embedding) VALUES (?, ?)",
            (name, _blob(raw_vec)),
        )
        eid = int(cur.lastrowid)
        self.ids.append(eid)
        self.names.append(name)
        self.name_to_id[name] = eid
        self._pending_rows.append(_unit_vec(raw_vec))
        return eid

    def get_matrix(self) -> np.ndarray | None:
        self._flush()
        return self.mat


def _rank_candidates(
    tag: str,
    t_vec: np.ndarray,
    t_ctx: np.ndarray | None,
    e_names: list[str],
    e_mat: np.ndarray | None,
    e_ctx_list: list[np.ndarray | None],
    *,
    cosine_min: float,
    recall_k: int,
    top_k: int,
    ctx_weight: float,
) -> list[str]:
    """裸词宽召回 + 字面包含补召回 + 上下文质心重排。"""
    if e_mat is None or not e_names:
        return []
    name_sims = e_mat @ t_vec
    cand_idxs: set[int] = set()

    n_recall = min(max(1, recall_k), len(e_names))
    order = np.argsort(-name_sims)[:n_recall]
    for i in order:
        if float(name_sims[i]) >= cosine_min:
            cand_idxs.add(int(i))

    tag_l = tag.strip().lower()
    sub_idxs: set[int] = set()
    if len(tag_l) >= 2:
        for i, en in enumerate(e_names):
            en_l = en.strip().lower()
            if len(en_l) >= 2 and (tag_l in en_l or en_l in tag_l):
                if float(name_sims[i]) >= 0.35:
                    cand_idxs.add(i)
                    sub_idxs.add(i)

    if not cand_idxs:
        return []

    scored: list[tuple[float, int]] = []
    for i in cand_idxs:
        ns = float(name_sims[i])
        e_ctx = e_ctx_list[i]
        cs = (
            float(np.dot(t_ctx, e_ctx))
            if (t_ctx is not None and e_ctx is not None)
            else 0.0
        )
        score = (1.0 - ctx_weight) * ns + ctx_weight * max(0.0, cs) + (0.05 if i in sub_idxs else 0.0)
        scored.append((score, i))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [e_names[i] for _, i in scored[:top_k]]


# ---- 单向归并裁判 ----

def _format_judge_prompt(
    items: list[tuple[str, list[str]]],
    *,
    tag_ctx: dict[str, list[str]] | None = None,
    cand_ctx: dict[str, list[str]] | None = None,
) -> str:
    if tag_ctx is None and cand_ctx is None:
        lines = [
            f'{i + 1}. "{tag}" 候选: {", ".join(cands)}'
            for i, (tag, cands) in enumerate(items)
        ]
        return PROMPT_HEADER + "\n".join(lines)

    lines: list[str] = []
    t_map = tag_ctx or {}
    c_map = cand_ctx or {}
    for i, (tag, cands) in enumerate(items):
        t_hls = t_map.get(tag) or []
        if t_hls:
            lines.append(f'{i + 1}. "{tag}" [例: {"; ".join(t_hls)}]')
        else:
            lines.append(f'{i + 1}. "{tag}"')
        lines.append("   候选:")
        for cand in cands:
            c_hls = c_map.get(cand) or []
            if c_hls:
                lines.append(f'   - {cand} [例: {"; ".join(c_hls)}]')
            else:
                lines.append(f"   - {cand}")
    return PROMPT_HEADER + "\n".join(lines)


def _parse_judge_partial(
    out: str, items: list[tuple[str, list[str]]]
) -> tuple[dict[str, str | None], list[tuple[str, list[str]]]]:
    """解析一次裁判输出并逐条校验合法性，返回 (已合法判出的映射, 漏掉的待判项)。"""
    m = re.search(r"\[.*\]", out, re.S)
    if not m:
        raise RuntimeError("entity judge output did not contain a JSON array")
    try:
        verdicts = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise RuntimeError("entity judge output contained invalid JSON") from exc
    if not isinstance(verdicts, list):
        raise RuntimeError("entity judge verdict must be a JSON array")
    result: dict[str, str | None] = {}
    valid = {tag: set(cands) for tag, cands in items}
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            raise RuntimeError("entity judge verdict item must be an object")
        tag = verdict.get("tag")
        into = verdict.get("merge_into")
        if tag not in valid or tag in result:
            raise RuntimeError(f"entity judge returned unknown/duplicate tag: {tag!r}")
        if into is not None and into not in valid[tag]:
            raise RuntimeError(f"entity judge returned invalid candidate for {tag!r}: {into!r}")
        result[tag] = into
    missing = [(tag, cands) for tag, cands in items if tag not in result]
    return result, missing


def _parse_judge_output(out: str, items: list[tuple[str, list[str]]]) -> dict[str, str | None]:
    """严格解析一个完整 batch；缺项/重复/非法候选都视为失败，不静默建新实体。"""
    result, missing = _parse_judge_partial(out, items)
    if missing:
        raise RuntimeError(
            "entity judge omitted tags: " + ", ".join(sorted(tag for tag, _ in missing))
        )
    return result


def _record_judge_attempt(
    conn: sqlite3.Connection,
    run_id: str,
    step_base: str,
    prompt: str,
    out: str,
    error: Exception | None,
    attempts: list[dict[str, object]],
    *,
    missing_meta_key: str | None = None,
    missing_vals: list[Any] | None = None,
) -> None:
    resolved_attempts = attempts or [{
        "attempt": 1,
        "status": "error" if error else "success",
        "returncode": None,
        "stdout": out,
        "stderr": str(error) if error else "",
    }]
    step = f"{step_base}_error" if error else step_base
    for attempt in resolved_attempts:
        stdout = str(attempt.get("stdout") or "")
        stderr = str(attempt.get("stderr") or "")
        meta = {k: v for k, v in attempt.items() if k not in ("stdout", "stderr")}
        if missing_meta_key and missing_vals and not error:
            meta[missing_meta_key] = missing_vals
        record_model_call(
            conn,
            run_id,
            step,
            prompt,
            stdout or (f"(error: {stderr or error})" if error or stderr else ""),
            meta,
        )
    conn.commit()


def _call_judge_once(
    judge,
    items: list[tuple[str, list[str]]],
    conn: sqlite3.Connection,
    run_id: str,
    *,
    tag_ctx: dict[str, list[str]] | None = None,
    cand_ctx: dict[str, list[str]] | None = None,
) -> tuple[dict[str, str | None], list[tuple[str, list[str]]]]:
    """单次调用裁判模型并做局部校验与审计落库。"""
    prompt = _format_judge_prompt(items, tag_ctx=tag_ctx, cand_ctx=cand_ctx)
    out = ""
    error: Exception | None = None
    missing: list[tuple[str, list[str]]] = []
    try:
        out = judge.run(prompt)
        partial, missing = _parse_judge_partial(out, items)
        return partial, missing
    except Exception as exc:
        error = exc
        raise
    finally:
        _record_judge_attempt(
            conn,
            run_id,
            "entity_resolve_attempt",
            prompt,
            out,
            error,
            model_attempts(judge),
            missing_meta_key="missing_tags",
            missing_vals=[tag for tag, _ in missing],
        )


def _judge(
    judge,
    items: list[tuple[str, list[str]]],
    conn: sqlite3.Connection,
    run_id: str,
    *,
    max_repairs: int = 2,
    tag_ctx: dict[str, list[str]] | None = None,
    cand_ctx: dict[str, list[str]] | None = None,
) -> dict[str, str | None]:
    """items: (new_tag, [candidate names]); returns new_tag -> chosen candidate or None."""
    merged: dict[str, str | None] = {}
    remaining = list(items)
    for _ in range(max_repairs + 1):
        partial, missing = _call_judge_once(
            judge, remaining, conn, run_id, tag_ctx=tag_ctx, cand_ctx=cand_ctx
        )
        merged.update(partial)
        if not missing:
            return merged
        remaining = missing
    raise RuntimeError(
        "entity judge omitted tags: " + ", ".join(sorted(tag for tag, _ in remaining))
    )


def _run_prompt_concurrent(judge, prompts: list[str], max_workers: int) -> list[tuple[str, Exception | None]]:
    def _one(p: str) -> tuple[str, Exception | None]:
        try:
            return judge.run(p), None
        except Exception as exc:  # noqa: BLE001
            return "", exc

    with ThreadPoolExecutor(max_workers=min(max_workers, len(prompts))) as pool:
        return list(pool.map(_one, prompts))


def _should_split_chunk(exc: Exception) -> bool:
    msg = str(exc)
    return "invalid candidate" in msg or "unknown/duplicate tag" in msg


def _judge_batches(
    judge,
    chunks: list[list[tuple[str, list[str]]]],
    conn: sqlite3.Connection,
    run_id: str,
    *,
    max_workers: int = 1,
    max_repairs: int = 2,
    tag_ctx: dict[str, list[str]] | None = None,
    cand_ctx: dict[str, list[str]] | None = None,
) -> tuple[dict[str, str | None], int]:
    """Batch-run _judge; uses thread concurrency for stateless APIChatModel."""
    if not chunks:
        return {}, 0
    verdicts: dict[str, str | None] = {}
    before_total = int(
        conn.execute("SELECT COUNT(*) FROM model_calls WHERE run_id = ?", (run_id,)).fetchone()[0]
    )

    def _run_items_individually(items: list[tuple[str, list[str]]]) -> None:
        for item in items:
            try:
                verdicts.update(
                    _judge(
                        judge,
                        [item],
                        conn,
                        run_id,
                        max_repairs=max_repairs,
                        tag_ctx=tag_ctx,
                        cand_ctx=cand_ctx,
                    )
                )
            except RuntimeError:
                # 审计误差已由 _record_judge_attempt 落库；单条解析失败时保守留作不合并
                verdicts[item[0]] = None

    if max_workers > 1 and isinstance(judge, APIChatModel) and len(chunks) > 1:
        prompts = [
            _format_judge_prompt(ch, tag_ctx=tag_ctx, cand_ctx=cand_ctx)
            for ch in chunks
        ]
        responses = _run_prompt_concurrent(judge, prompts, max_workers)
        for ch, prompt, (out, exc) in zip(chunks, prompts, responses):
            if exc is not None:
                _record_judge_attempt(
                    conn, run_id, "entity_resolve_attempt", prompt, out, exc, []
                )
                raise exc
            partial: dict[str, str | None] = {}
            missing: list[tuple[str, list[str]]] = []
            parse_err: Exception | None = None
            try:
                partial, missing = _parse_judge_partial(out, ch)
            except Exception as pexc:
                parse_err = pexc
                if not isinstance(pexc, RuntimeError):
                    raise
            finally:
                _record_judge_attempt(
                    conn,
                    run_id,
                    "entity_resolve_attempt",
                    prompt,
                    out,
                    parse_err,
                    [],
                    missing_meta_key="missing_tags",
                    missing_vals=[t for t, _ in missing],
                )
            if parse_err is not None:
                if len(ch) > 1:
                    _run_items_individually(ch)
                else:
                    verdicts[ch[0][0]] = None
                continue
            verdicts.update(partial)
            if missing:
                repaired = _judge(
                    judge,
                    missing,
                    conn,
                    run_id,
                    max_repairs=max_repairs,
                    tag_ctx=tag_ctx,
                    cand_ctx=cand_ctx,
                )
                verdicts.update(repaired)
    else:
        for ch in chunks:
            try:
                verdicts.update(
                    _judge(
                        judge,
                        ch,
                        conn,
                        run_id,
                        max_repairs=max_repairs,
                        tag_ctx=tag_ctx,
                        cand_ctx=cand_ctx,
                    )
                )
            except RuntimeError:
                if len(ch) > 1:
                    _run_items_individually(ch)
                else:
                    verdicts[ch[0][0]] = None

    after_total = int(
        conn.execute("SELECT COUNT(*) FROM model_calls WHERE run_id = ?", (run_id,)).fetchone()[0]
    )
    return verdicts, after_total - before_total


# ---- df=1 内部互碰裁判 ----

def _format_pair_judge_prompt(
    groups: list[tuple[int, list[str]]],
    *,
    tag_ctx: dict[str, list[str]] | None = None,
) -> str:
    t_map = tag_ctx or {}
    lines: list[str] = []
    for gid, members in groups:
        lines.append(f"小组 {gid}:")
        for tag in members:
            hls = t_map.get(tag) or []
            if hls:
                lines.append(f'  - "{tag}" [例: {"; ".join(hls)}]')
            else:
                lines.append(f'  - "{tag}"')
    return PAIR_CLUSTER_PROMPT_HEADER + "\n".join(lines)


def _parse_pair_judge_partial(
    out: str, groups: list[tuple[int, list[str]]]
) -> tuple[dict[int, list[tuple[str, list[str]]]], list[tuple[int, list[str]]]]:
    m = re.search(r"\[.*\]", out, re.S)
    if not m:
        raise RuntimeError("pair judge output did not contain a JSON array")
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise RuntimeError("pair judge output contained invalid JSON") from exc
    if not isinstance(items, list):
        raise RuntimeError("pair judge verdict must be a JSON array")

    valid_members = {gid: set(members) for gid, members in groups}
    result: dict[int, list[tuple[str, list[str]]]] = {}

    for item in items:
        if not isinstance(item, dict):
            raise RuntimeError("pair judge item must be an object")
        raw_gid = item.get("group_id")
        if isinstance(raw_gid, bool):
            raise RuntimeError(f"pair judge returned invalid group_id: {raw_gid!r}")
        if isinstance(raw_gid, int):
            gid = raw_gid
        elif isinstance(raw_gid, str) and raw_gid.strip().isdigit():
            gid = int(raw_gid.strip())
        else:
            raise RuntimeError(f"pair judge returned invalid group_id: {raw_gid!r}")

        if gid not in valid_members or gid in result:
            raise RuntimeError(f"pair judge returned unknown/duplicate group_id: {gid!r}")

        raw_clusters = item.get("groups")
        if not isinstance(raw_clusters, list):
            raise RuntimeError(f"pair judge groups must be a list for group_id={gid}")

        used_in_group: set[str] = set()
        parsed_clusters: list[tuple[str, list[str]]] = []
        for cl in raw_clusters:
            if not isinstance(cl, dict):
                raise RuntimeError(f"pair judge cluster must be an object for group_id={gid}")
            canonical = cl.get("canonical")
            members = cl.get("members")
            if not isinstance(canonical, str) or not isinstance(members, list):
                raise RuntimeError(f"pair judge cluster invalid fields for group_id={gid}")
            if len(members) < 2:
                raise RuntimeError(f"pair judge cluster has <2 members for group_id={gid}")
            if any(not isinstance(t, str) for t in members):
                raise RuntimeError(f"pair judge member must be string for group_id={gid}")
            if len(set(members)) != len(members):
                raise RuntimeError(f"pair judge duplicate member inside cluster for group_id={gid}")
            for t in members:
                if t not in valid_members[gid]:
                    raise RuntimeError(
                        f"pair judge member {t!r} not in group {gid}"
                    )
                if t in used_in_group:
                    raise RuntimeError(
                        f"pair judge member {t!r} repeated across clusters in group {gid}"
                    )
                used_in_group.add(t)
            if canonical not in members:
                raise RuntimeError(
                    f"pair judge canonical {canonical!r} not in members for group_id={gid}"
                )
            parsed_clusters.append((canonical, list(members)))
        result[gid] = parsed_clusters

    missing = [(gid, members) for gid, members in groups if gid not in result]
    return result, missing


def _call_pair_judge_once(
    judge,
    groups: list[tuple[int, list[str]]],
    conn: sqlite3.Connection,
    run_id: str,
    *,
    tag_ctx: dict[str, list[str]] | None = None,
) -> tuple[dict[int, list[tuple[str, list[str]]]], list[tuple[int, list[str]]]]:
    prompt = _format_pair_judge_prompt(groups, tag_ctx=tag_ctx)
    out = ""
    error: Exception | None = None
    missing: list[tuple[int, list[str]]] = []
    try:
        out = judge.run(prompt)
        partial, missing = _parse_pair_judge_partial(out, groups)
        return partial, missing
    except Exception as exc:
        error = exc
        raise
    finally:
        _record_judge_attempt(
            conn,
            run_id,
            "entity_resolve_pair_attempt",
            prompt,
            out,
            error,
            model_attempts(judge),
            missing_meta_key="missing_group_ids",
            missing_vals=[gid for gid, _ in missing],
        )


def _judge_pairs(
    judge,
    groups: list[tuple[int, list[str]]],
    conn: sqlite3.Connection,
    run_id: str,
    *,
    max_repairs: int = 2,
    tag_ctx: dict[str, list[str]] | None = None,
) -> dict[int, list[tuple[str, list[str]]]]:
    merged: dict[int, list[tuple[str, list[str]]]] = {}
    remaining = list(groups)
    for _ in range(max_repairs + 1):
        partial, missing = _call_pair_judge_once(
            judge, remaining, conn, run_id, tag_ctx=tag_ctx
        )
        merged.update(partial)
        if not missing:
            return merged
        remaining = missing
    raise RuntimeError(
        "pair judge omitted group_ids: " + ", ".join(str(gid) for gid, _ in remaining)
    )


def _judge_pair_batches(
    judge,
    chunks: list[list[tuple[int, list[str]]]],
    conn: sqlite3.Connection,
    run_id: str,
    *,
    max_workers: int = 1,
    max_repairs: int = 2,
    tag_ctx: dict[str, list[str]] | None = None,
) -> dict[int, list[tuple[str, list[str]]]]:
    if not chunks:
        return {}
    verdicts: dict[int, list[tuple[str, list[str]]]] = {}

    def _run_groups_individually(items: list[tuple[int, list[str]]]) -> None:
        for item in items:
            gid = item[0]
            try:
                verdicts.update(
                    _judge_pairs(
                        judge,
                        [item],
                        conn,
                        run_id,
                        max_repairs=max_repairs,
                        tag_ctx=tag_ctx,
                    )
                )
            except RuntimeError:
                verdicts[gid] = []

    if max_workers > 1 and isinstance(judge, APIChatModel) and len(chunks) > 1:
        prompts = [_format_pair_judge_prompt(ch, tag_ctx=tag_ctx) for ch in chunks]
        responses = _run_prompt_concurrent(judge, prompts, max_workers)
        for ch, prompt, (out, exc) in zip(chunks, prompts, responses):
            if exc is not None:
                _record_judge_attempt(
                    conn, run_id, "entity_resolve_pair_attempt", prompt, out, exc, []
                )
                raise exc
            partial: dict[int, list[tuple[str, list[str]]]] = {}
            missing: list[tuple[int, list[str]]] = []
            parse_err: Exception | None = None
            try:
                partial, missing = _parse_pair_judge_partial(out, ch)
            except Exception as pexc:
                parse_err = pexc
                if not isinstance(pexc, RuntimeError):
                    raise
            finally:
                _record_judge_attempt(
                    conn,
                    run_id,
                    "entity_resolve_pair_attempt",
                    prompt,
                    out,
                    parse_err,
                    [],
                    missing_meta_key="missing_group_ids",
                    missing_vals=[gid for gid, _ in missing],
                )
            if parse_err is not None:
                _run_groups_individually(ch)
                continue
            verdicts.update(partial)
            if missing:
                try:
                    verdicts.update(
                        _judge_pairs(
                            judge,
                            missing,
                            conn,
                            run_id,
                            max_repairs=max_repairs,
                            tag_ctx=tag_ctx,
                        )
                    )
                except RuntimeError:
                    _run_groups_individually(missing)
        return verdicts

    for ch in chunks:
        try:
            verdicts.update(
                _judge_pairs(
                    judge,
                    ch,
                    conn,
                    run_id,
                    max_repairs=max_repairs,
                    tag_ctx=tag_ctx,
                )
            )
        except RuntimeError:
            _run_groups_individually(ch)
    return verdicts


# ---- 辅助：防碰撞检测与 df=1 近邻小组构建 ----

def _shares_or_contains_pair(a: str, b: str, cos_val: float) -> bool:
    if cos_val >= 0.72:
        return True
    al = a.strip().lower()
    bl = b.strip().lower()
    if len(al) >= 2 and len(bl) >= 2 and (al in bl or bl in al) and cos_val >= 0.35:
        return True
    return False


def _build_df1_pair_groups(
    pool_tags: list[str],
    brand_new_set: set[str],
    unit_vecs: dict[str, np.ndarray],
    ctx_vecs: dict[str, np.ndarray | None],
    *,
    pair_cos_min: float,
) -> list[list[str]]:
    """在未映射 df=1 池上按高裸词余弦/字面包含建稀疏近邻图，输出包含新词的小组。"""
    n = len(pool_tags)
    if n < 2:
        return []

    mat = np.vstack([unit_vecs[t] for t in pool_tags]).astype(np.float32)
    adj: list[dict[int, float]] = [{} for _ in range(n)]

    # 1. 分块矩阵乘法找高余弦近邻
    chunk = 512
    for start in range(0, n, chunk):
        end = min(n, start + chunk)
        sims = mat[start:end] @ mat.T
        rows_i, cols_j = np.where(sims >= pair_cos_min)
        for ri, cj in zip(rows_i.tolist(), cols_j.tolist()):
            gi = start + ri
            if cj <= gi:
                continue
            ci = ctx_vecs.get(pool_tags[gi])
            cj_ctx = ctx_vecs.get(pool_tags[cj])
            if ci is not None and cj_ctx is not None and float(np.dot(ci, cj_ctx)) < -0.05:
                continue
            w = float(sims[ri, cj])
            adj[gi][cj] = w
            adj[cj][gi] = w

    # 2. 用 2-char bigram 倒排索引补字面包含对（cos >= 0.55）
    bigram_idx: dict[str, list[int]] = defaultdict(list)
    lowers = [t.strip().lower() for t in pool_tags]
    for i, s in enumerate(lowers):
        if len(s) < 2:
            continue
        for k in range(len(s) - 1):
            bigram_idx[s[k : k + 2]].append(i)

    checked_pairs: set[tuple[int, int]] = set()
    for i, s in enumerate(lowers):
        if len(s) < 2:
            continue
        cands: set[int] = set()
        for k in range(len(s) - 1):
            cands.update(bigram_idx[s[k : k + 2]])
        for j in cands:
            if j <= i or j in adj[i]:
                continue
            key = (i, j)
            if key in checked_pairs:
                continue
            checked_pairs.add(key)
            sj = lowers[j]
            if len(sj) >= 2 and (s in sj or sj in s):
                sim = float(np.dot(mat[i], mat[j]))
                if sim >= 0.55:
                    adj[i][j] = sim
                    adj[j][i] = sim

    # 3. 连通分量拆组；分量过大时贪心切成 <= _PAIR_MAX_GROUP_SIZE 的高关联子组
    visited = [False] * n
    groups: list[list[str]] = []
    for start in range(n):
        if visited[start] or not adj[start]:
            continue
        comp: list[int] = []
        q: deque[int] = deque([start])
        visited[start] = True
        while q:
            u = q.popleft()
            comp.append(u)
            for v in adj[u]:
                if not visited[v]:
                    visited[v] = True
                    q.append(v)

        if len(comp) <= _PAIR_MAX_GROUP_SIZE:
            sub = [pool_tags[i] for i in comp]
            if any(t in brand_new_set for t in sub):
                groups.append(sub)
            continue

        remaining = set(comp)
        while remaining:
            seed = max(remaining, key=lambda u: (len([v for v in adj[u] if v in remaining]), -u))
            nbrs = sorted(
                (v for v in adj[seed] if v in remaining),
                key=lambda v: (-adj[seed][v], v),
            )[: _PAIR_MAX_GROUP_SIZE - 1]
            if not nbrs:
                remaining.remove(seed)
                continue
            block = [seed, *nbrs]
            remaining.difference_update(block)
            sub = [pool_tags[i] for i in block]
            if any(t in brand_new_set for t in sub):
                groups.append(sub)

    return groups


# ---- 主入口 ----

def resolve_new_tags(conn: sqlite3.Connection, *, max_workers: int = 1) -> dict:
    """增量/全量解析未映射 tag。稳态（无新增或无新命中）零 LLM 调用。"""
    settings = load_settings()
    er = settings.get("entity_resolve", {})
    cosine_min = float(er.get("cosine_min", 0.68))
    df1_cosine_min = float(er.get("df1_cosine_min", max(cosine_min, 0.72)))
    recall_k = int(er.get("recall_k", 20))
    top_k = int(er.get("top_k", 6))
    ctx_weight = float(er.get("ctx_weight", 0.25))
    pair_cos_min = float(er.get("df1_pair_cosine_min", 0.72))
    min_df = int(er.get("min_df", 2))
    batch_size = max(1, int(er.get("batch", 12)))
    headline_samples = int(er.get("headline_samples", 1))
    headline_max_chars = int(er.get("headline_max_chars", 32))

    populate_embeddings(conn)
    unresolved = _unresolved_tag_dfs(conn)
    if not unresolved:
        return {
            "new_tags": 0,
            "merged": 0,
            "created": 0,
            "df1_merged": 0,
            "df1_promoted_entities": 0,
            "df1_promoted_tags": 0,
            "df1_checked": 0,
            "llm_calls": 0,
        }

    backend, emb_model = _embed_settings()
    card_vecs = _load_card_context_vecs(backend, emb_model)
    ctx_store = _ContextStore(
        conn,
        card_vecs,
        headline_samples=headline_samples,
        headline_max_chars=headline_max_chars,
    )
    eidx = _EntityIndex(conn, ctx_store)

    judge_holder: list[Any] = []
    run_id_holder: list[str] = []

    def _ensure_judge() -> tuple[Any, str]:
        if not judge_holder:
            profile = resolve_model_profile(
                "entity_resolve", key="judge_profile", settings=settings
            )
            j = build_model_from_profile(profile)
            rid = create_pipeline_run(conn, j.name, None, [])
            judge_holder.append(j)
            run_id_holder.append(rid)
        return judge_holder[0], run_id_holder[0]

    def _count_run_calls() -> int:
        if not run_id_holder:
            return 0
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM model_calls WHERE run_id = ?",
                (run_id_holder[0],),
            ).fetchone()[0]
        )

    high_tags = [tag for tag, df in unresolved if df >= min_df]
    low_items = [(tag, df) for tag, df in unresolved if df < min_df]

    raw_vecs: dict[str, list[float]] = {}
    unit_vecs: dict[str, np.ndarray] = {}

    def _prefetch_tags(tags: list[str]) -> None:
        missing = [t for t in tags if t not in unit_vecs]
        if not missing:
            return
        fetched = get_embeddings_batch(missing, backend=backend, model=emb_model)
        for t, v in fetched.items():
            raw_vecs[t] = v
            unit_vecs[t] = _unit_vec(v)

    merged = created = 0
    if high_tags:
        _prefetch_tags(high_tags)
        queue = list(high_tags)
        wave_no = 0
        while queue:
            wave_no += 1
            wave = queue[:_WAVE_SIZE]
            rest = queue[_WAVE_SIZE:]
            e_mat = eidx.get_matrix()
            e_ctx_list = ctx_store.ent_ctx
            ent_ctxs = [e_ctx_list.get(eid) for eid in eidx.ids]

            pending_raw: list[tuple[str, list[str]]] = []
            no_cand_raw: list[str] = []
            for tag in wave:
                cands = _rank_candidates(
                    tag,
                    unit_vecs[tag],
                    ctx_store.tag_ctx.get(tag),
                    eidx.names,
                    e_mat,
                    ent_ctxs,
                    cosine_min=cosine_min,
                    recall_k=recall_k,
                    top_k=top_k,
                    ctx_weight=ctx_weight,
                )
                if cands:
                    pending_raw.append((tag, cands))
                else:
                    no_cand_raw.append(tag)

            no_cand_keep: list[str] = []
            deferred: list[str] = []
            for tag in no_cand_raw:
                tv = unit_vecs[tag]
                if any(
                    _shares_or_contains_pair(tag, kept, float(np.dot(tv, unit_vecs[kept])))
                    for kept in no_cand_keep
                ):
                    deferred.append(tag)
                else:
                    no_cand_keep.append(tag)

            pending_keep: list[tuple[str, list[str]]] = []
            pending_kept_tags: list[str] = []
            for tag, cands in pending_raw:
                tv = unit_vecs[tag]
                cand_set = set(cands)
                collide_new = any(
                    _shares_or_contains_pair(tag, kept, float(np.dot(tv, unit_vecs[kept])))
                    for kept in no_cand_keep
                )
                collide_pending = any(
                    kept not in cand_set and float(np.dot(tv, unit_vecs[kept])) >= 0.80
                    for kept in pending_kept_tags
                )
                if collide_new or collide_pending:
                    deferred.append(tag)
                else:
                    pending_keep.append((tag, cands))
                    pending_kept_tags.append(tag)

            for tag in no_cand_keep:
                eid = eidx.add_entity(tag, raw_vecs[tag], conn)
                conn.execute(
                    "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                    (tag, eid),
                )
                conn.execute("DELETE FROM tag_resolve_state WHERE tag = ?", (tag,))
                ctx_store.bind_tag_to_entity(tag, eid)
                created += 1

            if pending_keep:
                judge, run_id = _ensure_judge()
                t_ctx_hl = {t: ctx_store.tag_headlines.get(t, []) for t, _ in pending_keep}
                c_names = {c for _, cands in pending_keep for c in cands}
                c_ctx_hl = {
                    c: ctx_store.ent_headlines.get(eidx.name_to_id[c], [])
                    for c in c_names
                    if c in eidx.name_to_id
                }
                chunks = [
                    pending_keep[s : s + batch_size]
                    for s in range(0, len(pending_keep), batch_size)
                ]
                verdict, _ = _judge_batches(
                    judge,
                    chunks,
                    conn,
                    run_id,
                    max_workers=max_workers,
                    tag_ctx=t_ctx_hl,
                    cand_ctx=c_ctx_hl,
                )
                for tag, _cands in pending_keep:
                    into = verdict.get(tag)
                    if into and into in eidx.name_to_id:
                        eid = eidx.name_to_id[into]
                        conn.execute(
                            "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                            (tag, eid),
                        )
                        merged += 1
                    else:
                        eid = eidx.add_entity(tag, raw_vecs[tag], conn)
                        conn.execute(
                            "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                            (tag, eid),
                        )
                        created += 1
                    conn.execute("DELETE FROM tag_resolve_state WHERE tag = ?", (tag,))
                    ctx_store.bind_tag_to_entity(tag, eid)

            conn.commit()
            queue = deferred + rest
            print(
                f"[entity_resolve] df>={min_df} wave {wave_no}: "
                f"created={created} merged={merged} remaining={len(queue)}",
                file=sys.stderr,
                flush=True,
            )

    # ---- df < min_df（即 df=1）两阶段归并与互碰 ----
    df1_merged = df1_promoted_entities = df1_promoted_tags = df1_checked = 0
    if min_df >= 2 and low_items:
        state_rows = conn.execute(
            "SELECT tag, checked_df, checked_max_entity_id FROM tag_resolve_state"
        ).fetchall()
        state = {
            r["tag"]: (int(r["checked_df"]), int(r["checked_max_entity_id"]))
            for r in state_rows
        }
        current_max_eid = max(eidx.ids) if eidx.ids else 0

        brand_new_df1: list[tuple[str, int]] = []
        stage1_done_df1: list[tuple[str, int, int]] = []
        wake_checked_df1: list[tuple[str, int, int]] = []
        for tag, df in low_items:
            st = state.get(tag)
            if st is None or (st[0] > 0 and df > st[0]):
                brand_new_df1.append((tag, df))
            elif st[0] == 0:
                stage1_done_df1.append((tag, df, st[1]))
            elif current_max_eid > st[1]:
                wake_checked_df1.append((tag, df, st[1]))

        if brand_new_df1 or stage1_done_df1 or wake_checked_df1:
            low_df_map = dict(low_items)
            need_embed = (
                [t for t, _ in brand_new_df1]
                + [t for t, _, _ in stage1_done_df1]
                + [t for t, _, _ in wake_checked_df1]
            )
            _prefetch_tags(need_embed)

            e_mat = eidx.get_matrix()
            ent_ctxs = [ctx_store.ent_ctx.get(eid) for eid in eidx.ids]

            df1_pending: list[tuple[str, list[str], bool]] = []  # (tag, cands, is_stage2_eligible)
            df1_unmatched_new: list[str] = []
            checked_to_update: set[str] = set()

            for tag, _df in brand_new_df1:
                cands = _rank_candidates(
                    tag,
                    unit_vecs[tag],
                    ctx_store.tag_ctx.get(tag),
                    eidx.names,
                    e_mat,
                    ent_ctxs,
                    cosine_min=df1_cosine_min,
                    recall_k=recall_k,
                    top_k=top_k,
                    ctx_weight=ctx_weight,
                )
                if cands:
                    df1_pending.append((tag, cands, True))
                else:
                    df1_unmatched_new.append(tag)

            eid_to_pos = {eid: idx for idx, eid in enumerate(eidx.ids)}
            for tag, _df, last_eid in stage1_done_df1:
                if e_mat is None or current_max_eid <= last_eid:
                    df1_unmatched_new.append(tag)
                    continue
                new_positions = [pos for eid, pos in eid_to_pos.items() if eid > last_eid]
                if not new_positions:
                    df1_unmatched_new.append(tag)
                    continue
                cands = _rank_candidates(
                    tag,
                    unit_vecs[tag],
                    ctx_store.tag_ctx.get(tag),
                    [eidx.names[p] for p in new_positions],
                    e_mat[new_positions],
                    [ent_ctxs[p] for p in new_positions],
                    cosine_min=df1_cosine_min,
                    recall_k=recall_k,
                    top_k=top_k,
                    ctx_weight=ctx_weight,
                )
                if cands:
                    df1_pending.append((tag, cands, True))
                else:
                    df1_unmatched_new.append(tag)

            if wake_checked_df1 and e_mat is not None:
                for tag, _df, last_eid in wake_checked_df1:
                    new_positions = [
                        pos for eid, pos in eid_to_pos.items() if eid > last_eid
                    ]
                    if not new_positions:
                        checked_to_update.add(tag)
                        continue
                    cands = _rank_candidates(
                        tag,
                        unit_vecs[tag],
                        ctx_store.tag_ctx.get(tag),
                        [eidx.names[p] for p in new_positions],
                        e_mat[new_positions],
                        [ent_ctxs[p] for p in new_positions],
                        cosine_min=df1_cosine_min,
                        recall_k=recall_k,
                        top_k=top_k,
                        ctx_weight=ctx_weight,
                    )
                    if cands:
                        df1_pending.append((tag, cands, False))
                    else:
                        checked_to_update.add(tag)

            # 阶段 1 无候选的新 df=1 先记为 checked_df=0（Stage 1 已审，待 Stage 2）
            for tag in df1_unmatched_new:
                conn.execute(
                    """
                    INSERT INTO tag_resolve_state (tag, checked_df, checked_max_entity_id, checked_at)
                    VALUES (?, 0, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(tag) DO UPDATE SET
                      checked_df = CASE WHEN tag_resolve_state.checked_df > 0 THEN tag_resolve_state.checked_df ELSE 0 END,
                      checked_max_entity_id = excluded.checked_max_entity_id,
                      checked_at = CURRENT_TIMESTAMP
                    """,
                    (tag, current_max_eid),
                )
            conn.commit()

            # 阶段 1 分波执行并即时落库，断流可续跑；先确定性打散避免同前缀词扎堆
            if df1_pending:
                random.Random(0).shuffle(df1_pending)
                judge, run_id = _ensure_judge()
                df1_wave_size = max(batch_size, _WAVE_SIZE)
                total_df1_waves = (len(df1_pending) + df1_wave_size - 1) // df1_wave_size
                for w_idx, w_start in enumerate(range(0, len(df1_pending), df1_wave_size), 1):
                    w_items = df1_pending[w_start : w_start + df1_wave_size]
                    judge_items = [(t, cands) for t, cands, _ in w_items]
                    t_ctx_hl = {t: ctx_store.tag_headlines.get(t, []) for t, _ in judge_items}
                    c_names = {c for _, cands in judge_items for c in cands}
                    c_ctx_hl = {
                        c: ctx_store.ent_headlines.get(eidx.name_to_id[c], [])
                        for c in c_names
                        if c in eidx.name_to_id
                    }
                    chunks = [
                        judge_items[s : s + batch_size]
                        for s in range(0, len(judge_items), batch_size)
                    ]
                    verdict, _ = _judge_batches(
                        judge,
                        chunks,
                        conn,
                        run_id,
                        max_workers=max_workers,
                        tag_ctx=t_ctx_hl,
                        cand_ctx=c_ctx_hl,
                    )
                    for tag, _cands, s2_eligible in w_items:
                        into = verdict.get(tag)
                        if into and into in eidx.name_to_id:
                            eid = eidx.name_to_id[into]
                            conn.execute(
                                "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                                (tag, eid),
                            )
                            conn.execute("DELETE FROM tag_resolve_state WHERE tag = ?", (tag,))
                            ctx_store.bind_tag_to_entity(tag, eid)
                            df1_merged += 1
                        elif s2_eligible:
                            df1_unmatched_new.append(tag)
                            conn.execute(
                                """
                                INSERT INTO tag_resolve_state (tag, checked_df, checked_max_entity_id, checked_at)
                                VALUES (?, 0, ?, CURRENT_TIMESTAMP)
                                ON CONFLICT(tag) DO UPDATE SET
                                  checked_df = 0,
                                  checked_max_entity_id = excluded.checked_max_entity_id,
                                  checked_at = CURRENT_TIMESTAMP
                                """,
                                (tag, current_max_eid),
                            )
                        else:
                            checked_to_update.add(tag)
                            conn.execute(
                                """
                                INSERT INTO tag_resolve_state (tag, checked_df, checked_max_entity_id, checked_at)
                                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                                ON CONFLICT(tag) DO UPDATE SET
                                  checked_df = excluded.checked_df,
                                  checked_max_entity_id = excluded.checked_max_entity_id,
                                  checked_at = CURRENT_TIMESTAMP
                                """,
                                (tag, low_df_map.get(tag, 1), current_max_eid),
                            )
                    conn.commit()
                    print(
                        f"[entity_resolve] df=1 stage1 wave {w_idx}/{total_df1_waves}: "
                        f"df1_merged={df1_merged} unmatched={len(df1_unmatched_new)}",
                        file=sys.stderr,
                        flush=True,
                    )

            # 阶段 2：新 df=1 在整个未映射 df=1 池内做高阈值互碰（分波落库）
            stage2_new_eids: list[int] = []
            if df1_unmatched_new:
                mapped_now = {
                    r[0]
                    for r in conn.execute("SELECT tag FROM tag_entity_map").fetchall()
                }
                pool_tags = [t for t, _ in low_items if t not in mapped_now]
                if len(pool_tags) >= 2:
                    _prefetch_tags(pool_tags)
                    groups = _build_df1_pair_groups(
                        pool_tags,
                        set(df1_unmatched_new),
                        unit_vecs,
                        ctx_store.tag_ctx,
                        pair_cos_min=pair_cos_min,
                    )
                    if groups:
                        judge, run_id = _ensure_judge()
                        indexed = [(i + 1, g) for i, g in enumerate(groups)]
                        pair_chunks = [
                            indexed[s : s + _PAIR_BATCH_SIZE]
                            for s in range(0, len(indexed), _PAIR_BATCH_SIZE)
                        ]
                        promoted_tags: set[str] = set()
                        total_pair_waves = (len(pair_chunks) + _PAIR_WAVE_BATCHES - 1) // _PAIR_WAVE_BATCHES
                        for pw_idx, pw_start in enumerate(
                            range(0, len(pair_chunks), _PAIR_WAVE_BATCHES), 1
                        ):
                            w_pair_chunks = pair_chunks[pw_start : pw_start + _PAIR_WAVE_BATCHES]
                            t_ctx_hl = {
                                t: ctx_store.tag_headlines.get(t, [])
                                for ch in w_pair_chunks
                                for _, g in ch
                                for t in g
                            }
                            pair_verdict = _judge_pair_batches(
                                judge,
                                w_pair_chunks,
                                conn,
                                run_id,
                                max_workers=max_workers,
                                tag_ctx=t_ctx_hl,
                            )
                            for gid in sorted(pair_verdict):
                                for canonical, members in pair_verdict[gid]:
                                    if any(m in promoted_tags for m in members):
                                        continue
                                    existed = canonical in eidx.name_to_id
                                    eid = eidx.add_entity(canonical, raw_vecs[canonical], conn)
                                    if not existed:
                                        df1_promoted_entities += 1
                                        stage2_new_eids.append(eid)
                                    for member in members:
                                        conn.execute(
                                            "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                                            (member, eid),
                                        )
                                        conn.execute(
                                            "DELETE FROM tag_resolve_state WHERE tag = ?",
                                            (member,),
                                        )
                                        ctx_store.bind_tag_to_entity(member, eid)
                                        promoted_tags.add(member)
                                        df1_promoted_tags += 1
                            conn.commit()
                            print(
                                f"[entity_resolve] df=1 stage2 wave {pw_idx}/{total_pair_waves}: "
                                f"promoted_entities={df1_promoted_entities} promoted_tags={df1_promoted_tags}",
                                file=sys.stderr,
                                flush=True,
                            )

                        # 若互碰刚晋升了新实体，给其余未晋升的 df1_unmatched_new 一次挂靠机会
                        remaining_unmatched = [
                            t for t in df1_unmatched_new if t not in promoted_tags
                        ]
                        if stage2_new_eids and remaining_unmatched:
                            e_mat_now = eidx.get_matrix()
                            assert e_mat_now is not None
                            eid_to_pos = {eid: idx for idx, eid in enumerate(eidx.ids)}
                            s2_pos = [eid_to_pos[eid] for eid in stage2_new_eids if eid in eid_to_pos]
                            if s2_pos:
                                s2_names = [eidx.names[p] for p in s2_pos]
                                s2_mat = e_mat_now[s2_pos]
                                s2_ctxs = [ctx_store.ent_ctx.get(eidx.ids[p]) for p in s2_pos]
                                s2_pending: list[tuple[str, list[str]]] = []
                                for tag in remaining_unmatched:
                                    cands = _rank_candidates(
                                        tag,
                                        unit_vecs[tag],
                                        ctx_store.tag_ctx.get(tag),
                                        s2_names,
                                        s2_mat,
                                        s2_ctxs,
                                        cosine_min=df1_cosine_min,
                                        recall_k=recall_k,
                                        top_k=top_k,
                                        ctx_weight=ctx_weight,
                                    )
                                    if cands:
                                        s2_pending.append((tag, cands))
                                if s2_pending:
                                    t_ctx2 = {t: ctx_store.tag_headlines.get(t, []) for t, _ in s2_pending}
                                    c_names2 = {c for _, cands in s2_pending for c in cands}
                                    c_ctx2 = {
                                        c: ctx_store.ent_headlines.get(eidx.name_to_id[c], [])
                                        for c in c_names2
                                        if c in eidx.name_to_id
                                    }
                                    s2_chunks = [
                                        s2_pending[s : s + batch_size]
                                        for s in range(0, len(s2_pending), batch_size)
                                    ]
                                    s2_verdict, _ = _judge_batches(
                                        judge,
                                        s2_chunks,
                                        conn,
                                        run_id,
                                        max_workers=max_workers,
                                        tag_ctx=t_ctx2,
                                        cand_ctx=c_ctx2,
                                    )
                                    for tag, _ in s2_pending:
                                        into = s2_verdict.get(tag)
                                        if into and into in eidx.name_to_id:
                                            eid = eidx.name_to_id[into]
                                            conn.execute(
                                                "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                                                (tag, eid),
                                            )
                                            conn.execute(
                                                "DELETE FROM tag_resolve_state WHERE tag = ?",
                                                (tag,),
                                            )
                                            ctx_store.bind_tag_to_entity(tag, eid)
                                            df1_merged += 1

            # 写入/刷新本轮未进 map 的已审 df=1 水位，保证下次稳态零调用
            mapped_final = {
                r[0] for r in conn.execute("SELECT tag FROM tag_entity_map").fetchall()
            }
            final_max_eid = max(eidx.ids) if eidx.ids else 0
            to_mark = [
                t
                for t in (set(df1_unmatched_new) | checked_to_update)
                if t not in mapped_final
            ]
            for tag in to_mark:
                conn.execute(
                    """
                    INSERT INTO tag_resolve_state (tag, checked_df, checked_max_entity_id, checked_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(tag) DO UPDATE SET
                      checked_df = excluded.checked_df,
                      checked_max_entity_id = excluded.checked_max_entity_id,
                      checked_at = CURRENT_TIMESTAMP
                    """,
                    (tag, low_df_map.get(tag, 1), final_max_eid),
                )
            df1_checked = len(to_mark)
            conn.commit()

    return {
        "new_tags": len(high_tags),
        "merged": merged,
        "created": created,
        "df1_merged": df1_merged,
        "df1_promoted_entities": df1_promoted_entities,
        "df1_promoted_tags": df1_promoted_tags,
        "df1_checked": df1_checked,
        "llm_calls": _count_run_calls(),
    }


def rewash_entities(conn: sqlite3.Connection, *, max_workers: int = 1) -> dict:
    """清空实体映射派生表（不动 card_tags），按现行规则全量重洗。"""
    conn.execute("DELETE FROM tag_entity_map")
    conn.execute("DELETE FROM entities")
    conn.execute("DELETE FROM tag_resolve_state")
    has_seq = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
    ).fetchone()
    if has_seq:
        conn.execute("DELETE FROM sqlite_sequence WHERE name = 'entities'")
    conn.commit()
    return resolve_new_tags(conn, max_workers=max_workers)


def _main() -> None:
    _env_from_dotenv()
    ap = argparse.ArgumentParser(description="Neroli 实体去重与全量重洗")
    ap.add_argument("--db", type=Path, default=DB, help="SQLite 数据库路径")
    ap.add_argument("--rewash", action="store_true", help="清空派生映射表后全量重洗")
    ap.add_argument("--workers", type=int, default=1, help="APIChatModel 并发线程数")
    args = ap.parse_args()

    conn = connect(args.db)
    try:
        res = (
            rewash_entities(conn, max_workers=args.workers)
            if args.rewash
            else resolve_new_tags(conn, max_workers=args.workers)
        )
        print(json.dumps(res, ensure_ascii=False))
    finally:
        conn.close()


if __name__ == "__main__":
    _main()
