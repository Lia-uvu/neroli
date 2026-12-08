#!/usr/bin/env bash
# Shared local alerting helper for Neroli runtime scripts (compatible with bash and zsh).
# Callers must set PIPELINE before sourcing this file.

: "${PIPELINE:?PIPELINE must be set before sourcing alert-lib.sh}"

NEROLI_ALERT_LOCAL="${NEROLI_ALERT_LOCAL:-$PIPELINE/bin/alert-local.sh}"
NEROLI_ALERT_STATE_DIR="${NEROLI_ALERT_STATE_DIR:-$PIPELINE/data/alert-state}"
NEROLI_ALERT_COOLDOWN_SECONDS="${NEROLI_ALERT_COOLDOWN_SECONDS:-21600}"

_neroli_sanitize_sig() {
  printf '%s' "${1:-}" | tr '\r\n\t' '   ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c 1-240
}

neroli_alert_lock_held_seconds() {
  local text="${1:-}" held=""
  if printf '%s\n' "$text" | grep -q 'lock 等待超时'; then
    held="$(printf '%s\n' "$text" | sed -nE 's/.*held=([0-9]+)s.*/\1/p' | head -n 1)"
    [[ -n "$held" ]] || held="0"
    printf '%s' "$held"
  fi
}

neroli_alert() {
  local msg="${1:-}"
  local key="${2:-}"
  local sig="${3:-}"
  local cooldown="${4:-$NEROLI_ALERT_COOLDOWN_SECONDS}"
  local now state_file prev_line prev_epoch prev_sig tmp

  [[ -n "$msg" ]] || return 0
  echo "[alert] $msg"

  if [[ -n "$key" ]]; then
    [[ "$cooldown" =~ ^[0-9]+$ ]] || cooldown=21600
    if (( cooldown > 0 )); then
      sig="$(_neroli_sanitize_sig "$sig")"
      now="$(date +%s)"
      state_file="$NEROLI_ALERT_STATE_DIR/$key"
      if [[ -f "$state_file" ]]; then
        prev_line="$(cat "$state_file" 2>/dev/null || true)"
        prev_epoch="${prev_line%%$'\t'*}"
        prev_sig="${prev_line#*$'\t'}"
        if [[ "$prev_line" != *$'\t'* ]]; then
          prev_sig=""
        fi
        if [[ "$prev_epoch" =~ ^[0-9]+$ ]] && [[ "$prev_sig" == "$sig" ]] && (( now - prev_epoch < cooldown )); then
          echo "[alert] suppressed duplicate ($key)"
          return 0
        fi
      fi
      mkdir -p "$NEROLI_ALERT_STATE_DIR"
      tmp="${state_file}.tmp.$$"
      printf '%s\t%s\n' "$now" "$sig" > "$tmp"
      mv "$tmp" "$state_file"
    fi
  fi

  if [[ -x "$NEROLI_ALERT_LOCAL" ]]; then
    "$NEROLI_ALERT_LOCAL" "$msg" || true
  fi
}

neroli_alert_clear() {
  local key="${1:-}"
  [[ -n "$key" ]] || return 0
  rm -f "$NEROLI_ALERT_STATE_DIR/$key" 2>/dev/null || true
}

neroli_check_index_degraded() {
  local out="${1:-}" key="${2:-}" prefix="${3:-实体裁判/索引重建软降级}" log_hint="${4:-}" clear_pattern="${5:-}"
  local detail alert_sig suffix=""
  [[ -z "$log_hint" ]] || suffix="（详见 ${log_hint}）"
  if printf '%s\n' "$out" | grep -qE 'resolve_failed|pack_failed'; then
    detail="$(printf '%s\n' "$out" | grep -E 'resolve_failed|pack_failed' | tail -n 1 | sed -E 's/.*(resolve_failed|pack_failed)/\1/' | tr '\r\n\t' '   ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c 1-140)"
    alert_sig="$(printf '%s' "$detail" | sed -E 's/[0-9]+/[N]/g')"
    neroli_alert "${prefix}：${detail}${suffix}" "$key" "$alert_sig"
    return 0
  fi
  if [[ -n "$clear_pattern" ]] && printf '%s\n' "$out" | grep -qE "$clear_pattern"; then
    neroli_alert_clear "$key"
  fi
  return 0
}

neroli_check_curator_feedback() {
  local out="${1:-}"
  local rooms
  [[ -n "$out" ]] || return 0
  rooms="$(printf '%s\n' "$out" | awk '
    /\[\+feedback / {
      matched = 1
      r = ""
      line = $0
      sub(/^[[:space:]]+/, "", line)
      if (line ~ /^curate [^:]+:/) {
        r = line
        sub(/^curate /, "", r)
        sub(/:.*/, "", r)
      } else if (line ~ /^imported [^ ]+ \[[^]]+\]/) {
        r = line
        sub(/^imported [^ ]+ \[/, "", r)
        sub(/\].*/, "", r)
      }
      if (r != "" && !seen[r]++) {
        out = (out == "" ? r : out ", " r)
      }
    }
    END {
      if (matched) {
        print (out != "" ? out : "curator")
      }
    }
  ')"
  if [[ -n "$rooms" ]]; then
    neroli_alert "收到新的 curator 反馈（${rooms}），详见 reports/curator-feedback.md"
  fi
  return 0
}
