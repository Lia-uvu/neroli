#!/usr/bin/env bash
set -uo pipefail

# Periodic bidirectional sync between Neroli local queues and Google Drive via rclone.

PIPELINE="$(cd "$(dirname "$0")/.." && pwd)"
LOCKDIR="$PIPELINE/data/drive-sync.lock.d"
LOCK_LABEL="drive-sync"
LOCK_WAIT_TRIES=30

source "$PIPELINE/bin/lock-lib.sh"
source "$PIPELINE/bin/alert-lib.sh"

FAIL_THRESHOLD="${NEROLI_DRIVE_ALERT_FAIL_THRESHOLD:-2}"
if ! [[ "$FAIL_THRESHOLD" =~ ^[1-9][0-9]*$ ]]; then
  FAIL_THRESHOLD=2
fi
FAILCOUNT_FILE="$NEROLI_ALERT_STATE_DIR/drive-sync.failcount"

out="$(with_lock python3 "$PIPELINE/bin/sync-queue-drive.py" "$@" 2>&1)"
rc=$?

if [[ -n "$out" ]]; then
  printf '%s\n' "$out"
fi

if (( rc == 0 )); then
  rm -f "$FAILCOUNT_FILE" 2>/dev/null || true
  neroli_alert_clear "drive-sync"
  exit 0
fi

held="$(neroli_alert_lock_held_seconds "$out")"
if [[ -n "$held" ]]; then
  if (( held >= 1800 )); then
    neroli_alert "Drive 同步等锁超时（held=${held}s），详见 logs/drive-sync.log" "drive-sync" "lock-timeout"
  fi
  exit "$rc"
fi

reason="$(printf '%s\n' "$out" | grep -E 'ERROR:|FAILED|Traceback' | tail -n 1 || true)"
if [[ -z "$reason" ]]; then
  reason="$(printf '%s\n' "$out" | awk 'NF{line=$0} END{print line}')"
fi
reason="$(printf '%s' "${reason:-exit $rc}" | tr '\r\n\t' '   ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c 1-140)"
alert_sig="$(printf '%s' "$reason" | sed -E 's/[0-9]+/[N]/g')"

if (( rc == 2 )); then
  neroli_alert "Drive 队列同步失败：${reason}（详见 logs/drive-sync.log）" "drive-sync" "$alert_sig"
  exit "$rc"
fi

prev_fails=0
if [[ -f "$FAILCOUNT_FILE" ]]; then
  raw_fails="$(cat "$FAILCOUNT_FILE" 2>/dev/null || true)"
  if [[ "$raw_fails" =~ ^[0-9]+$ ]]; then
    prev_fails="$raw_fails"
  fi
fi
fails=$(( prev_fails + 1 ))
mkdir -p "$NEROLI_ALERT_STATE_DIR"
tmp="${FAILCOUNT_FILE}.tmp.$$"
printf '%s\n' "$fails" > "$tmp"
mv "$tmp" "$FAILCOUNT_FILE"

if (( fails < FAIL_THRESHOLD )); then
  echo "[drive-sync] 瞬态失败 (${fails}/${FAIL_THRESHOLD})，暂不报警：${reason}"
  exit "$rc"
fi

neroli_alert "Drive 队列同步连续失败 ${fails} 次：${reason}（详见 logs/drive-sync.log）" "drive-sync" "$alert_sig"
exit "$rc"
