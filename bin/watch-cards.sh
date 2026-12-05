#!/usr/bin/env bash
set -uo pipefail

# 白天 Card Gen watcher：轮询 SQLite nodes 变更水位，来源无关地唤醒 --auto-cards。
# ingest / adapter 只负责写 conversation_nodes；nightly 仍是独立的冷 session 补漏流程。
#
# 用法：
#   watch-cards.sh          # launchd KeepAlive 常驻
#   watch-cards.sh --once   # 只检查一次（运维/测试）

PIPELINE="$(cd "$(dirname "$0")/.." && pwd)"
CLI="$PIPELINE/bin/cli.py"
DB="${CARD_WATCH_DB:-$PIPELINE/data/fragments.db}"
SETTINGS="${CARD_WATCH_SETTINGS:-$PIPELINE/config/settings.json}"
STATE="${CARD_WATCH_STATE:-$PIPELINE/data/card-watch-watermark}"
LOCKDIR="$PIPELINE/data/ingest.lock.d"
LOCK_LABEL="card-watch"
source "$PIPELINE/bin/lock-lib.sh"
source "$PIPELINE/bin/alert-lib.sh"

ONCE=0
if [[ "${1:-}" == "--once" ]]; then
  ONCE=1
elif [[ $# -gt 0 ]]; then
  echo "usage: watch-cards.sh [--once]" >&2
  exit 2
fi

WATERMARK_NAME="${CARD_WATCH_WATERMARK:-nodes}"

read_revision() {
  [[ -f "$DB" ]] || return 1
  sqlite3 "$DB" "SELECT revision FROM change_watermarks WHERE name='$WATERMARK_NAME';" 2>/dev/null
}

read_setting() {
  python3 - "$SETTINGS" "$1" "$2" <<'PY'
import json
import sys

path, key, default = sys.argv[1:]
try:
    with open(path, encoding="utf-8") as f:
        watcher = json.load(f).get("watcher", {})
    value = watcher.get(key, default)
except (OSError, ValueError, TypeError):
    value = default
if isinstance(value, bool):
    print("1" if value else "0")
else:
    print(value)
PY
}

write_state() {
  mkdir -p "$(dirname "$STATE")"
  local tmp="${STATE}.tmp.$$"
  printf '%s\n' "$1" > "$tmp"
  mv "$tmp" "$STATE"
}

LAST_DEFERRED_SIG=""

_deferred_sig() {
  local rev="$1" rc="$2" text="$3" norm
  norm="$(printf '%s' "$text" | sed -E 's/too soon \([0-9]+min < [0-9]+min\)/too soon/g; s/held=[0-9]+s/held=*/g')"
  printf '%s|%s|%s' "$rev" "$rc" "$norm"
}

poll_once() {
  local revision previous enabled out rc sig held reason alert_sig
  revision="$(read_revision)" || {
    echo "[card-watch] $(date '+%F %T') DB/${WATERMARK_NAME} 水位不可读（是否尚未迁移 schema v18？）: $DB" >&2
    neroli_alert "card-watch 无法读取 ${WATERMARK_NAME} 水位，详见 logs/watch-cards.log" "watch-cards-db" "revision-unreadable"
    return 1
  }
  [[ "$revision" =~ ^[0-9]+$ ]] || {
    echo "[card-watch] 非法 ${WATERMARK_NAME} revision: ${revision:-<empty>}" >&2
    neroli_alert "card-watch 读到非法 ${WATERMARK_NAME} 水位（${revision:-empty}），详见 logs/watch-cards.log" "watch-cards-db" "revision-invalid"
    return 1
  }
  neroli_alert_clear "watch-cards-db"

  previous="$(cat "$STATE" 2>/dev/null || true)"
  if [[ ! "$previous" =~ ^[0-9]+$ ]] || (( previous > revision )); then
    write_state "$revision"
    LAST_DEFERRED_SIG=""
    echo "[card-watch] $(date '+%F %T') 建立 ${WATERMARK_NAME} 水位基线: $revision"
    return 0
  fi
  (( revision == previous )) && return 0

  enabled="$(read_setting auto_cards false)"
  if [[ "$enabled" != "1" ]]; then
    write_state "$revision"
    LAST_DEFERRED_SIG=""
    echo "[card-watch] $(date '+%F %T') ${WATERMARK_NAME} ${previous}->${revision}；auto_cards=false，跳过"
    return 0
  fi

  out="$(with_lock python3 "$CLI" --db "$DB" --auto-cards 2>&1)"
  rc=$?
  sig="$(_deferred_sig "$revision" "$rc" "$out")"
  if (( rc != 0 )); then
    if grep -q 'updated ' <<<"$out" || [[ "$sig" != "$LAST_DEFERRED_SIG" ]]; then
      echo "[card-watch] $(date '+%F %T') ${WATERMARK_NAME} ${previous}->${revision}；检查白天出卡阈值"
      printf '%s\n' "$out" | sed 's/^/  [auto] /'
      echo "[card-watch] 本次 auto-cards 失败；保持水位待冷却后重试" >&2
      LAST_DEFERRED_SIG="$sig"
    fi
    held="$(neroli_alert_lock_held_seconds "$out")"
    if [[ -n "$held" ]]; then
      if (( held >= 1800 )); then
        neroli_alert "白天出卡等锁超时（held=${held}s），详见 logs/watch-cards.log" "watch-cards-lock" "lock-timeout"
      fi
    else
      reason="$(printf '%s\n' "$out" | grep -E 'auto-cards error:|auto-cards failed|auto-cards last24 FAILED|last24 .*: FAILED|FAILED|Error:' | tail -n 1 || true)"
      if [[ -z "$reason" ]]; then
        reason="$(printf '%s\n' "$out" | awk 'NF{line=$0} END{print line}')"
      fi
      reason="$(printf '%s' "${reason:-exit $rc}" | tr '\r\n\t' '   ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c 1-140)"
      alert_sig="$(printf '%s' "$reason" | sed -E 's/[0-9]+/[N]/g')"
      neroli_alert "白天出卡/摘要失败：${reason}（详见 logs/watch-cards.log）" "watch-cards-auto" "$alert_sig"
    fi
    return 1
  fi

  neroli_alert_clear "watch-cards-lock"
  if grep -q 'updated ' <<<"$out" || ! grep -q 'pending)' <<<"$out"; then
    neroli_alert_clear "watch-cards-auto"
  fi
  neroli_check_index_degraded "$out" "watch-cards-index-degraded" "实体裁判/索引重建软降级" "logs/watch-cards.log" "updated "

  if grep -q 'pending)' <<<"$out"; then
    # 有待出卡会话在 1 小时窗口内攒批等待：不推进 watermark，等冷却到期自动批处理；
    # 同一等待状态只打一次日志避免刷屏，但实际有出卡更新时必须记日志。
    if grep -q 'updated ' <<<"$out" || [[ "$sig" != "$LAST_DEFERRED_SIG" ]]; then
      echo "[card-watch] $(date '+%F %T') ${WATERMARK_NAME} ${previous}->${revision}；检查白天出卡阈值"
      printf '%s\n' "$out" | sed 's/^/  [auto] /'
      LAST_DEFERRED_SIG="$sig"
    fi
    return 0
  fi

  echo "[card-watch] $(date '+%F %T') ${WATERMARK_NAME} ${previous}->${revision}；检查白天出卡阈值"
  printf '%s\n' "$out" | sed 's/^/  [auto] /'
  write_state "$revision"
  LAST_DEFERRED_SIG=""
  return 0
}

while :; do
  poll_once || true
  (( ONCE )) && exit 0
  interval="$(read_setting card_poll_seconds 5)"
  [[ "$interval" =~ ^[0-9]+$ ]] && (( interval > 0 )) || interval=5
  sleep "$interval"
done
