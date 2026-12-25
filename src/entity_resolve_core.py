"""Pure entity-resolution math, ranking, prompt formatting, and verdict parsing (PURE_CORE).

Zero database, embedding, LLM, config, network, or filesystem I/O. Safe to
rewrite and test as a pure input/output black box.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict, deque

import numpy as np

_PAIR_MAX_GROUP_SIZE = 8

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


def _blob(vec: list[float] | np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def _unblob(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)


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

    lines = []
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
    max_group_size: int = _PAIR_MAX_GROUP_SIZE,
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

    # 3. 连通分量拆组；分量过大时贪心切成 <= max_group_size 的高关联子组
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

        if len(comp) <= max_group_size:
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
            )[: max_group_size - 1]
            if not nbrs:
                remaining.remove(seed)
                continue
            block = [seed, *nbrs]
            remaining.difference_update(block)
            sub = [pool_tags[i] for i in block]
            if any(t in brand_new_set for t in sub):
                groups.append(sub)

    return groups
