#!/usr/bin/env bash
set -uo pipefail

# Event-driven importer for data/card-queue, data/curate-queue, and data/last24-queue (triggered by launchd WatchPaths).
# Exits immediately when no completed *.json result exists, avoiding Python startup.

PIPELINE="$(cd "$(dirname "$0")/.." && pwd)"
CLI="$PIPELINE/bin/cli.py"
DB="${CARD_QUEUE_DB:-$PIPELINE/data/fragments.db}"
CARD_QUEUE_DIR="${CARD_QUEUE_DIR:-$PIPELINE/data/card-queue}"
CURATE_QUEUE_DIR="${CURATE_QUEUE_DIR:-$PIPELINE/data/curate-queue}"
LAST24_QUEUE_DIR="${LAST24_QUEUE_DIR:-$PIPELINE/data/last24-queue}"
LOCKDIR="$PIPELINE/data/ingest.lock.d"
LOCK_LABEL="card-queue"
source "$PIPELINE/bin/lock-lib.sh"
source "$PIPELINE/bin/alert-lib.sh"

has_completed_json() {
  local dir="$1"
  [[ -d "$dir" ]] || return 1
  local first
  first="$(find "$dir" -maxdepth 2 -type f -name '*.json' ! -name '*.meta.json' 2>/dev/null | head -n 1 || true)"
  [[ -n "$first" ]]
}

import_queue_kind() {
  local label="$1" subcmd="$2" qdir="$3" fail_prefix="$4"
  has_completed_json "$qdir" || return 0

  LOCK_LABEL="$label"
  local out rc held reason alert_sig
  out="$(with_lock python3 "$CLI" "$subcmd" --db "$DB" --import-jobs 2>&1)"
  rc=$?
  echo "[$label] $(date '+%F %T') import-jobs rc=$rc"
  [[ -z "$out" ]] || printf '%s\n' "$out" | sed 's/^/  /'
  if [[ "$subcmd" == "curate" ]]; then
    neroli_check_curator_feedback "$out"
  fi

  if (( rc != 0 )); then
    held="$(neroli_alert_lock_held_seconds "$out")"
    if [[ -n "$held" ]]; then
      if (( held >= 1800 )); then
        neroli_alert "${fail_prefix}等锁超时（held=${held}s），详见 logs/watch-queue.log" "${label}-lock" "lock-timeout"
      fi
    else
      reason="$(printf '%s\n' "$out" | grep -E 'FAILED|Error:|Traceback' | tail -n 1 || true)"
      if [[ -z "$reason" ]]; then
        reason="$(printf '%s\n' "$out" | awk 'NF{line=$0} END{print line}')"
      fi
      reason="$(printf '%s' "${reason:-exit $rc}" | tr '\r\n\t' '   ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c 1-140)"
      alert_sig="$(printf '%s' "$reason" | sed -E 's/[0-9]+/[N]/g')"
      neroli_alert "${fail_prefix}失败：${reason}（详见 logs/watch-queue.log）" "${label}-import" "$alert_sig"
    fi
    return "$rc"
  fi

  neroli_alert_clear "${label}-lock"
  neroli_alert_clear "${label}-import"
  neroli_check_index_degraded "$out" "${label}-index-degraded" "实体裁判/索引重建软降级" "logs/watch-queue.log" "^imported "
  return 0
}

has_completed_json "$CARD_QUEUE_DIR" || has_completed_json "$CURATE_QUEUE_DIR" || has_completed_json "$LAST24_QUEUE_DIR" || exit 0

overall_rc=0
import_queue_kind "card-queue" "cards" "$CARD_QUEUE_DIR" "队列收卡" || overall_rc=1
import_queue_kind "curate-queue" "curate" "$CURATE_QUEUE_DIR" "队列收摘要" || overall_rc=1
import_queue_kind "last24-queue" "last24" "$LAST24_QUEUE_DIR" "队列收24h摘要" || overall_rc=1
exit "$overall_rc"
