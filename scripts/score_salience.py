#!/usr/bin/env python3
"""增量运行 Jev NONE-哨兵竞争剥离，写入 card_salience 表。"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import db as dbm  # noqa: E402
import salience  # noqa: E402
from config import load_settings  # noqa: E402

# db.py inserts vendor/ (built for system python 3.14) at sys.path[0]; move it to the
# tail so venv-installed binary extensions (e.g. numpy for python 3.13) take precedence.
_vendor = str(ROOT / "vendor")
if _vendor in sys.path:
    sys.path.remove(_vendor)
    sys.path.append(_vendor)


def main(argv: list[str] | None = None) -> int:
    s = load_settings().get("salience", {})
    default_backend = str(s.get("backend", "mlx"))
    default_model = (
        str(s.get("model", "deepseek-flash"))
        if default_backend == "api"
        else str(s.get("mlx_model") or s.get("model", ""))
    )
    ap = argparse.ArgumentParser(description="Score leaf event clusters using Jev salience scoring.")
    ap.add_argument("--db", type=Path, default=dbm.DB)
    ap.add_argument("--backend", choices=["api", "mlx"], default=default_backend)
    ap.add_argument("--model", default=default_model)
    ap.add_argument("--min-size", type=int, default=int(s.get("min_cluster_size", 4)))
    ap.add_argument("--max-rounds", type=int, default=int(s.get("max_rounds", 5)))
    ap.add_argument("--key-threshold", type=float, default=float(s.get("key_threshold", 1.0)))
    ap.add_argument("--cluster-workers", type=int, default=int(s.get("cluster_workers", 4)))
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--changed", action="store_true", help="Re-score only clusters whose fingerprint or model changed.")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    conn = dbm.connect(args.db)
    try:
        effective_limit = args.limit if (args.limit is not None and args.limit > 0) else None
        changed_only = bool(args.changed and not args.force)
        targets = salience.candidate_clusters(
            conn, min_size=args.min_size, force=(args.force or changed_only)
        )
        if effective_limit is not None:
            targets = targets[:effective_limit]
        print(
            f"salience candidates: {len(targets)} leaf clusters "
            f"(backend={args.backend}, min_size={args.min_size}, force={args.force}, changed={changed_only})"
        )
        if args.dry_run or not targets:
            for t in targets[:15]:
                print(
                    f"  {t['cluster_id']} n={t['size']} missing={t['missing_count']} "
                    f"last={t['last_ts'][:10]} | {t['summary']}"
                )
            return 0
        if not args.model:
            print("salience.model is not configured; pass --model or set settings.salience.model", file=sys.stderr)
            return 1

        t0 = time.time()
        fingerprint_path = args.db.parent / "salience-fingerprints.json"
        if args.backend == "api":
            model_name = f"api:{args.model}"
            scorer_ctx = salience.ApiNoulScorer(
                args.model,
                base_url=str(s.get("api_base_url", "https://api.deepseek.com/v1")),
                api_key_env=str(s.get("api_key_env", "DEEPSEEK_API_KEY")),
                temperature=float(s.get("temperature", 1.0)),
                top_logprobs=int(s.get("top_logprobs", 20)),
                thinking_disabled=bool(s.get("thinking_disabled", True)),
                timeout=float(s.get("timeout_seconds", 30.0)),
                max_workers=int(s.get("max_workers", 4)),
            )
        else:
            model_name = Path(args.model).name
            scorer_ctx = salience.MlxSentinelScorer(args.model)

        with scorer_ctx as scorer:
            stats = salience.score_clusters(
                conn,
                scorer,
                min_size=args.min_size,
                max_rounds=args.max_rounds,
                limit=effective_limit,
                force=args.force,
                model_name=model_name,
                key_threshold=args.key_threshold,
                changed_only=changed_only,
                fingerprint_path=fingerprint_path,
                cluster_workers=args.cluster_workers if args.backend == "api" else 1,
            )
            extra = ""
            if args.backend == "api" and getattr(scorer, "prompt_tokens", 0) > 0:
                hit_rate = scorer.cache_hit_tokens / scorer.prompt_tokens
                extra = f" calls={scorer.calls} cache_hit={hit_rate:.1%}"
        print(
            f"done in {time.time() - t0:.1f}s: "
            f"clusters={stats['clusters_scored']} skipped={stats.get('clusters_skipped', 0)} "
            f"cards={stats['cards_scored']} keys={stats['key_cards']} "
            f"pruned={stats['pruned_stale']}{extra}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
