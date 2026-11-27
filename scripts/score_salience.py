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
    ap = argparse.ArgumentParser(description="Score leaf event clusters using local Jev sentinel peeling.")
    ap.add_argument("--db", type=Path, default=dbm.DB)
    ap.add_argument("--model", default=s.get("model", ""))
    ap.add_argument("--min-size", type=int, default=int(s.get("min_cluster_size", 4)))
    ap.add_argument("--max-rounds", type=int, default=int(s.get("max_rounds", 5)))
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    conn = dbm.connect(args.db)
    try:
        effective_limit = args.limit if (args.limit is not None and args.limit > 0) else None
        targets = salience.candidate_clusters(
            conn, min_size=args.min_size, force=args.force
        )
        if effective_limit is not None:
            targets = targets[:effective_limit]
        print(f"salience candidates: {len(targets)} leaf clusters (min_size={args.min_size}, force={args.force})")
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
        with salience.MlxSentinelScorer(args.model) as scorer:
            stats = salience.score_clusters(
                conn,
                scorer,
                min_size=args.min_size,
                max_rounds=args.max_rounds,
                limit=effective_limit,
                force=args.force,
                model_name=Path(args.model).name,
            )
        print(
            f"done in {time.time() - t0:.1f}s: "
            f"clusters={stats['clusters_scored']} cards={stats['cards_scored']} "
            f"keys={stats['key_cards']} pruned={stats['pruned_stale']}"
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
