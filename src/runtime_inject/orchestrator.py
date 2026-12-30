"""Runtime pointer-injection pipeline orchestrator for Neroli.

Wires read-only retrieval, in-memory leaf-cluster tree matching, dual-path RRF
fusion, mute filtering, debounce/cooldown state transitions, and zero-retry gate
API scoring (Jev Yes/No log-odds or JSON list) into ``run_runtime_inject``.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import time
from typing import Any

import config
from db import DB, _jieba_query_exprs
import policy

from .core import (
    ContextMessage,
    ConversationLedger,
    RuntimeCandidate,
    RuntimeConfig,
    active_momentum_seeds,
    build_gate_messages,
    compute_window_weights,
    evaluate_candidates,
    filter_muted_candidates,
    filter_recent_candidates,
    format_pointer_block,
    format_recent_context_block,
    format_room_context_block,
    fuse_rrf_candidates,
    merge_activated_candidates,
    merge_current_user_message,
    parse_gate_response,
    parse_runtime_config,
    prune_momentum_seeds,
    record_injected,
    record_rejected,
    select_by_log_odds,
    select_cache_window,
    should_skip_prompt,
    slice_recent_turns,
)
from .gate import call_gate_api, score_candidates_jev
from .mute import default_muted_cards_path, fetch_cluster_members, load_muted_card_ids
from .ocr import OcrCache, enrich_messages_with_ocr
from .retrieval_io import (
    _hydrate_bodies_and_tags,
    _hydrate_clusters,
    fetch_cluster_top_salience_cards,
    fetch_leaf_cluster_candidates,
    fetch_recent_context_cards,
    fetch_session_siblings,
    fetch_window_keyword_candidates,
    open_readonly_db,
)
from .state_io import (
    append_latency_log,
    load_ledger,
    load_structure_text,
    read_recent_transcript_messages,
    save_ledger,
)
from .tree_index import (
    LeafClusterCache,
    load_leaf_cluster_index,
    score_leaf_clusters,
)

__all__ = [
    "RuntimeInjectResult",
    "run_runtime_inject",
]


@dataclass(frozen=True)
class RuntimeInjectResult:
    pointer_block: str
    selected_ids: list[str]
    reason: str
    candidate_count: int
    elapsed_ms: float
    llm_called: bool


def _record_gate_outcome(
    ledger: ConversationLedger,
    selected: Sequence[RuntimeCandidate],
    evaluated_ids: Collection[str],
    momentum_neighbors_by_seed: Mapping[str, set[str]],
) -> tuple[ConversationLedger, str]:
    """Record rejected candidates and prune momentum seeds with all evaluated neighbors rejected."""
    reason = "injected" if selected else "llm_rejected"
    selected_id_set = {c.card_id for c in selected}
    eval_id_set = set(evaluated_ids)
    rejected_ids = [cid for cid in evaluated_ids if cid not in selected_id_set]
    updated = record_rejected(ledger, rejected_ids)
    eval_neighbors_by_seed = {
        sid: (nbrs & eval_id_set)
        for sid, nbrs in momentum_neighbors_by_seed.items()
        if (nbrs & eval_id_set)
    }
    if eval_neighbors_by_seed:
        updated = prune_momentum_seeds(updated, eval_neighbors_by_seed, selected_id_set)
    return updated, reason


def _resolve_model_profile(cfg: config.Config | None, name: str) -> config.ModelProfile | None:
    if cfg is None:
        return None
    try:
        return cfg.model_profile(name)
    except ValueError:
        return None


def run_runtime_inject(
    query: str,
    viewer: str,
    *,
    db_path: Path = DB,
    state_file: Path | None = None,
    conversation_id: str = "default",
    step_count: int | None = None,
    context_messages: Sequence[ContextMessage] | None = None,
    transcript_path: Path | None = None,
    muted_cards_file: Path | None = None,
    no_llm: bool = False,
    dry_run: bool = False,
    now_ts: datetime | None = None,
    settings_override: dict[str, Any] | None = None,
    cfg_override: config.Config | None = None,
    tree_cache: LeafClusterCache | None = None,
    ocr_cache: OcrCache | None = None,
    via: str = "direct",
    log_path: Path | None = None,
) -> RuntimeInjectResult:
    """Execute one runtime pointer-injection pass (strictly read-only DB)."""
    t0 = time.monotonic()
    should_log = (not dry_run) and (log_path is not None or db_path == DB)

    def _finish(
        selected: list[RuntimeCandidate],
        reason: str,
        cand_count: int,
        llm_called: bool,
        *,
        local_ms: float | None = None,
        llm_ms: float = 0.0,
        eval_n: int = 0,
        done_n: int = 0,
        scores: Sequence[tuple[str, float]] = (),
    ) -> RuntimeInjectResult:
        total_ms = round((time.monotonic() - t0) * 1000.0, 2)
        sel_ids = [c.card_id for c in selected]
        if should_log:
            append_latency_log(
                via=via,
                viewer=viewer,
                reason=reason,
                local_ms=total_ms if local_ms is None else local_ms,
                llm_ms=llm_ms,
                total_ms=total_ms,
                cands=cand_count,
                eval_n=eval_n,
                done_n=done_n,
                ids=sel_ids,
                scores=scores,
                log_path=log_path,
            )
        return RuntimeInjectResult(
            pointer_block=format_pointer_block(selected),
            selected_ids=sel_ids,
            reason=reason,
            candidate_count=cand_count,
            elapsed_ms=total_ms,
            llm_called=llm_called,
        )

    cfg_obj = cfg_override
    if cfg_obj is None:
        try:
            cfg_obj = config.load()
        except (FileNotFoundError, ValueError, OSError):
            cfg_obj = None

    if settings_override is not None:
        settings = settings_override
    elif cfg_obj is not None:
        settings = cfg_obj.settings
    else:
        try:
            settings = config.load_settings()
        except (FileNotFoundError, ValueError, OSError):
            settings = {}

    rt_cfg: RuntimeConfig = parse_runtime_config(settings)
    if not rt_cfg.enabled:
        return _finish([], "disabled", 0, False)

    view = policy.parse_view(viewer)
    if cfg_obj is not None and not view.all_rooms:
        enabled_any = any(
            (room_cfg := cfg_obj.room(rname)) is not None and room_cfg.has_output("runtime_inject")
            for rname in view.rooms
        )
        if not enabled_any:
            return _finish([], "room_disabled", 0, False)
    now = now_ts if now_ts is not None else datetime.now(timezone.utc)

    if context_messages is not None:
        raw_history = list(context_messages)
    elif transcript_path is not None:
        read_turns = max(rt_cfg.window_turns, rt_cfg.cache_max_turns) + 2
        raw_history = read_recent_transcript_messages(transcript_path, max_turns=read_turns)
    else:
        raw_history = []

    all_messages = merge_current_user_message(raw_history, query)
    has_current_media = bool(
        all_messages and all_messages[-1].role == "user" and all_messages[-1].media_paths
    )
    if not has_current_media and should_skip_prompt(query, min_chars=rt_cfg.min_query_chars):
        return _finish([], "skipped_noise", 0, False)

    if rt_cfg.ocr_enabled and rt_cfg.ocr_max_images > 0 and any(m.media_paths for m in all_messages):
        all_messages = enrich_messages_with_ocr(
            all_messages,
            binary_path=rt_cfg.ocr_binary,
            base_dir=cfg_obj.base_dir if cfg_obj is not None else config.MEMORY,
            timeout_seconds=rt_cfg.ocr_timeout_seconds,
            max_images_per_message=rt_cfg.ocr_max_images,
            max_chars_per_image=rt_cfg.ocr_max_chars_per_image,
            max_total_chars_per_message=rt_cfg.ocr_max_chars,
            cache=ocr_cache,
        )

    if has_current_media and should_skip_prompt(
        all_messages[-1].text, min_chars=rt_cfg.min_query_chars
    ):
        return _finish([], "skipped_noise", 0, False)

    search_window = slice_recent_turns(all_messages, rt_cfg.window_turns)
    weighted = compute_window_weights(
        search_window,
        turn_decay=rt_cfg.turn_decay,
        assistant_weight=rt_cfg.assistant_weight,
    )

    muted_path = muted_cards_file if muted_cards_file is not None else default_muted_cards_path(rt_cfg)
    muted_ids = load_muted_card_ids(muted_path)

    # Fetch slightly wider than candidate_limit so recency/mute filtering doesn't starve results.
    fetch_limit = max(rt_cfg.candidate_limit * 2, 24)
    all_muted = False
    to_eval: list[RuntimeCandidate] = []
    momentum_neighbors_by_seed: dict[str, set[str]] = {}
    ledger = load_ledger(state_file, conversation_id)
    updated_ledger = ledger
    gate_context: list[ContextMessage] = []
    reason = "no_candidates"
    candidates: list[RuntimeCandidate] = []
    conn = open_readonly_db(db_path)
    try:
        all_cluster_members: dict[str, list[str]] = {}
        muted_cluster_ids: set[str] = set()
        if muted_ids:
            all_cluster_members = fetch_cluster_members(conn, None)
            for cl_id, members in all_cluster_members.items():
                if not members:
                    continue
                muted_cnt = sum(1 for m in members if m in muted_ids)
                if muted_cnt / len(members) >= rt_cfg.cluster_mute_ratio:
                    muted_cluster_ids.add(cl_id)

        # Path 1: in-memory leaf-cluster inverted index + sibling expansion.
        tree_candidates: list[RuntimeCandidate] = []
        if rt_cfg.tree_enabled and rt_cfg.tree_top_clusters > 0:
            try:
                tree_index = (
                    tree_cache.get(
                        conn,
                        db_path,
                        view,
                        min_term_count=rt_cfg.tree_min_term_count,
                        min_term_ratio=rt_cfg.tree_min_term_ratio,
                        generic_frac=rt_cfg.tree_generic_frac,
                    )
                    if tree_cache is not None
                    else load_leaf_cluster_index(
                        conn,
                        view,
                        min_term_count=rt_cfg.tree_min_term_count,
                        min_term_ratio=rt_cfg.tree_min_term_ratio,
                        generic_frac=rt_cfg.tree_generic_frac,
                    )
                )
                weighted_tokens: list[tuple[list[str], float]] = []
                for msg, msg_weight in weighted:
                    if msg_weight <= 0:
                        continue
                    text = (msg.text or "").strip()[: rt_cfg.msg_max_chars]
                    if not text:
                        continue
                    _, toks = _jieba_query_exprs(text)
                    if toks:
                        weighted_tokens.append((toks, msg_weight))
                scored_clusters = score_leaf_clusters(
                    tree_index,
                    weighted_tokens,
                    muted_cluster_ids=muted_cluster_ids,
                    min_score=rt_cfg.tree_min_score,
                    top_clusters=rt_cfg.tree_top_clusters,
                    sibling_decay=rt_cfg.tree_sibling_decay,
                )
                if scored_clusters:
                    tree_candidates = fetch_leaf_cluster_candidates(
                        conn,
                        view,
                        scored_clusters,
                        per_cluster_limit=rt_cfg.tree_cards_per_cluster,
                        exclude_recent_hours=rt_cfg.exclude_recent_hours,
                        now_ts=now,
                        muted_ids=muted_ids,
                        limit=fetch_limit,
                    )
            except (sqlite3.Error, OSError):
                tree_candidates = []

        # Path 2: minimal literal FTS retrieval (no co-occurrence expansion).
        raw_fts_candidates = fetch_window_keyword_candidates(
            conn,
            view,
            weighted,
            per_msg_limit=fetch_limit,
            final_limit=fetch_limit,
            msg_max_chars=rt_cfg.msg_max_chars,
        )
        fts_candidates = filter_recent_candidates(
            raw_fts_candidates, now, exclude_recent_hours=rt_cfg.exclude_recent_hours
        )
        had_raw_hits = bool(tree_candidates or fts_candidates)
        if muted_ids and fts_candidates:
            fts_candidates = _hydrate_clusters(conn, fts_candidates)
            fts_members = {
                c.cluster_id: all_cluster_members.get(c.cluster_id, [])
                for c in fts_candidates
                if c.cluster_id
            }
            fts_candidates = filter_muted_candidates(
                fts_candidates,
                muted_ids,
                fts_members,
                cluster_mute_ratio=rt_cfg.cluster_mute_ratio,
            )

        candidates = fuse_rrf_candidates(
            [
                (rt_cfg.tree_rrf_weight, tree_candidates),
                (rt_cfg.fts_rrf_weight, fts_candidates),
            ],
            k=rt_cfg.rrf_k,
            limit=fetch_limit,
        )
        extra_candidates: list[RuntimeCandidate] = []
        # Layer 1: same-session sibling expansion for top primary seeds.
        if candidates and rt_cfg.sibling_expand_top_k > 0 and rt_cfg.sibling_weight_decay > 0:
            kw_seeds = candidates[: rt_cfg.sibling_expand_top_k]
            sib_map = fetch_session_siblings(
                conn,
                view,
                [c.card_id for c in kw_seeds],
                radius=1,
            )
            for seed in kw_seeds:
                sib_score = round(seed.score * rt_cfg.sibling_weight_decay, 6)
                for sib in sib_map.get(seed.card_id, ()):
                    extra_candidates.append(
                        RuntimeCandidate(
                            card_id=sib.card_id,
                            timestamp=sib.timestamp,
                            headline=sib.headline,
                            room=sib.room,
                            cluster_id=sib.cluster_id,
                            score=sib_score,
                        )
                    )
        # Layer 2: session momentum from recently injected cards.
        momentum_seeds = active_momentum_seeds(ledger, rt_cfg, step_count=step_count)
        if momentum_seeds:
            m_ids = [cid for cid, _ in momentum_seeds]
            m_sib_map = fetch_session_siblings(conn, view, m_ids, radius=1)
            m_cluster_map = (
                fetch_cluster_top_salience_cards(
                    conn,
                    view,
                    m_ids,
                    per_cluster_limit=rt_cfg.momentum_cluster_anchors,
                )
                if rt_cfg.momentum_cluster_anchors > 0
                else {}
            )
            for cid, weight in momentum_seeds:
                seed_nbrs = momentum_neighbors_by_seed.setdefault(cid, set())
                for sib in m_sib_map.get(cid, ()):
                    seed_nbrs.add(sib.card_id)
                    extra_candidates.append(
                        RuntimeCandidate(
                            card_id=sib.card_id,
                            timestamp=sib.timestamp,
                            headline=sib.headline,
                            room=sib.room,
                            cluster_id=sib.cluster_id,
                            score=round(weight, 6),
                        )
                    )
                anc_score = round(weight * 0.85, 6)
                for anc in m_cluster_map.get(cid, ()):
                    seed_nbrs.add(anc.card_id)
                    extra_candidates.append(
                        RuntimeCandidate(
                            card_id=anc.card_id,
                            timestamp=anc.timestamp,
                            headline=anc.headline,
                            room=anc.room,
                            cluster_id=anc.cluster_id,
                            score=anc_score,
                        )
                    )
        if extra_candidates:
            extra_candidates = filter_recent_candidates(
                extra_candidates, now, exclude_recent_hours=rt_cfg.exclude_recent_hours
            )
            had_raw_hits = had_raw_hits or bool(extra_candidates)
            candidates = merge_activated_candidates(
                candidates, extra_candidates, limit=fetch_limit
            )
        if candidates:
            candidates = _hydrate_clusters(conn, candidates)
        if muted_ids and candidates:
            cluster_members = {
                c.cluster_id: all_cluster_members.get(c.cluster_id, [])
                for c in candidates
                if c.cluster_id
            }
            candidates = filter_muted_candidates(
                candidates,
                muted_ids,
                cluster_members,
                cluster_mute_ratio=rt_cfg.cluster_mute_ratio,
            )
        all_muted = bool(muted_ids and had_raw_hits and not candidates)
        if candidates:
            to_eval, updated_ledger, reason = evaluate_candidates(
                candidates, ledger, rt_cfg, step_count=step_count
            )
            if reason == "trigger" and to_eval and not no_llm:
                to_eval = _hydrate_bodies_and_tags(conn, view, to_eval)
                prev_anchor = updated_ledger.context_anchor_step
                gate_context, new_anchor = select_cache_window(
                    all_messages,
                    prev_anchor,
                    rt_cfg.window_turns,
                    rt_cfg.cache_max_turns,
                )
                updated_ledger.context_anchor_step = new_anchor
                should_refresh_recent = (new_anchor != prev_anchor) or (prev_anchor == -1)
                if rt_cfg.recent_context_hours <= 0 or rt_cfg.recent_context_max_cards <= 0:
                    updated_ledger.recent_context_snapshot = ""
                elif should_refresh_recent:
                    recent_cards = fetch_recent_context_cards(
                        conn,
                        view,
                        now,
                        hours=rt_cfg.recent_context_hours,
                        max_cards=rt_cfg.recent_context_max_cards,
                        muted_ids=muted_ids,
                        cluster_mute_ratio=rt_cfg.cluster_mute_ratio,
                    )
                    updated_ledger.recent_context_snapshot = format_recent_context_block(
                        recent_cards,
                        hours=rt_cfg.recent_context_hours,
                    )
    finally:
        conn.close()

    if all_muted:
        return _finish([], "all_muted", 0, False)
    if not candidates:
        return _finish([], "no_candidates", 0, False)

    if reason != "trigger":
        if not dry_run:
            save_ledger(state_file, conversation_id, updated_ledger)
        return _finish([], reason, len(candidates), False)

    local_ms = round((time.monotonic() - t0) * 1000.0, 2)
    llm_ms = 0.0
    gate_stats: dict[str, Any] = {}
    scored_pairs: list[tuple[str, float]] = []
    llm_called = False
    if no_llm:
        selected = to_eval[: rt_cfg.max_inject]
    else:
        profile = _resolve_model_profile(cfg_obj, rt_cfg.model_profile)
        if profile is None or profile.provider != "api":
            if not dry_run:
                save_ledger(state_file, conversation_id, updated_ledger)
            return _finish([], "no_api_profile", len(to_eval), False, local_ms=local_ms, eval_n=len(to_eval))

        # Budget remaining time carefully so hook stays within its outer timeout.
        remaining = max(0.3, rt_cfg.timeout_seconds - (time.monotonic() - t0))
        structure_text = load_structure_text(
            rt_cfg.structure_file,
            base_dir=cfg_obj.base_dir if cfg_obj is not None else config.MEMORY,
        )
        room_context = format_room_context_block(
            viewer=viewer,
            structure_text=structure_text,
        )
        recent_context = updated_ledger.recent_context_snapshot
        llm_called = True
        t_llm = time.monotonic()
        if rt_cfg.gate_mode == "jev":
            scored = score_candidates_jev(
                gate_context,
                to_eval,
                profile,
                timeout_seconds=remaining,
                top_logprobs=rt_cfg.jev_top_logprobs,
                temperature=rt_cfg.jev_temperature,
                msg_max_chars=rt_cfg.msg_max_chars,
                room_context=room_context,
                recent_context=recent_context,
                tail_grace_seconds=rt_cfg.jev_tail_grace_seconds,
                min_done_for_grace=rt_cfg.jev_min_done_for_grace,
                stats=gate_stats,
            )
            llm_ms = round((time.monotonic() - t_llm) * 1000.0, 2)
            if not scored:
                if not dry_run:
                    save_ledger(state_file, conversation_id, updated_ledger)
                return _finish(
                    [],
                    "llm_empty_or_error",
                    len(to_eval),
                    True,
                    local_ms=local_ms,
                    llm_ms=llm_ms,
                    eval_n=len(to_eval),
                    done_n=int(gate_stats.get("done", 0)),
                )
            scored_pairs = sorted(
                ((c.card_id, float(s)) for c, s in scored),
                key=lambda item: (-item[1], item[0]),
            )
            selected = select_by_log_odds(
                scored,
                threshold=rt_cfg.jev_threshold,
                max_inject=rt_cfg.max_inject,
            )
            updated_ledger, reason = _record_gate_outcome(
                updated_ledger,
                selected,
                [c.card_id for c, _ in scored],
                momentum_neighbors_by_seed,
            )
        else:
            messages = build_gate_messages(
                gate_context,
                to_eval,
                rt_cfg.max_inject,
                msg_max_chars=rt_cfg.msg_max_chars,
                room_context=room_context,
                recent_context=recent_context,
            )
            raw_reply = call_gate_api(
                messages,
                profile,
                timeout_seconds=remaining,
                max_tokens=rt_cfg.max_tokens,
            )
            llm_ms = round((time.monotonic() - t_llm) * 1000.0, 2)
            gate_stats["done"] = 1 if raw_reply else 0
            if not raw_reply:
                if not dry_run:
                    save_ledger(state_file, conversation_id, updated_ledger)
                return _finish(
                    [],
                    "llm_empty_or_error",
                    len(to_eval),
                    True,
                    local_ms=local_ms,
                    llm_ms=llm_ms,
                    eval_n=len(to_eval),
                    done_n=0,
                )

            by_id = {c.card_id: c for c in to_eval}
            chosen_ids = parse_gate_response(raw_reply, set(by_id.keys()), rt_cfg.max_inject)
            selected = [by_id[cid] for cid in chosen_ids]
            updated_ledger, reason = _record_gate_outcome(
                updated_ledger,
                selected,
                [c.card_id for c in to_eval],
                momentum_neighbors_by_seed,
            )

    if selected:
        updated_ledger = record_injected(updated_ledger, [c.card_id for c in selected])
    if not dry_run:
        save_ledger(state_file, conversation_id, updated_ledger)
    return _finish(
        selected,
        reason,
        len(to_eval),
        llm_called,
        local_ms=local_ms,
        llm_ms=llm_ms,
        eval_n=len(to_eval),
        done_n=int(gate_stats.get("done", 0)),
        scores=scored_pairs,
    )


