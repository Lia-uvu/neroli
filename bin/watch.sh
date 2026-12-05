#!/usr/bin/env zsh
set -euo pipefail

# 监听所有房间的 Claude Code session JSONL 变化（房间清单：config/rooms.json）。
#
# 用法：
#   watch.sh --mode ingest    # 只洗数据入 turns 表，零模型调用（launchd KeepAlive 常驻）
#                             # 出卡不在此触发：独立 watch-cards.sh 轮询 DB turns 水位；
#                             # 冷 session 仍靠 nightly 补漏
#
# 依赖：fswatch (brew install fswatch)

PIPELINE="$(cd "$(dirname "$0")/.." && pwd)"
CLI="$PIPELINE/bin/cli.py"
source "$PIPELINE/bin/alert-lib.sh"
trap 'exit 0' INT TERM
trap 'rc=$?; (( rc != 0 )) && neroli_alert "watch-ingest 异常退出（rc=$rc），详见 logs/watch-ingest.log" "watch-ingest-fatal" "exit-$rc"' EXIT
MODE=""
[[ "${1:-}" == "--mode" ]] && MODE="$2"
if [[ "$MODE" != "ingest" ]]; then
  echo "usage: watch.sh --mode ingest" >&2
  exit 2
fi

# 监听所有启用 watch=true 的文件来源目录（来源配置：config/rooms.json -> sources）。
DIRS=()
while IFS= read -r dir; do
  [[ -z "$dir" ]] && continue
  mkdir -p "$dir"
  DIRS+=("$dir")
done < <(python3 "$CLI" config sources --watch)

if (( ${#DIRS[@]} == 0 )); then
  echo "[watch:$MODE] 没有启用 watch=true 的文件源；退出待命"
  exit 0
fi

if ! command -v fswatch &>/dev/null; then
  echo "需要 fswatch: brew install fswatch" >&2
  exit 1
fi

DEBOUNCE=$(python3 "$CLI" config setting watcher.ingest_debounce_seconds --default 5)
LOCKDIR="$PIPELINE/data/ingest.lock.d"
LOCK_LABEL="watch"
source "$PIPELINE/bin/lock-lib.sh"

echo "[watch:$MODE] 监听 ${DIRS[@]}"

last_ingest=0

fswatch -0 --include='\.jsonl$' --exclude='.*' "${DIRS[@]}" | while IFS= read -r -d $'\0' file; do
  now=$(date +%s)
  session_id="$(basename "$file" .jsonl)"

  # v4 聚合模型：任一文件变化都全量重读所有房间 JSONL（不再 per-file），跨文件去重 +
  # (session_id, source_uuid) DO UPDATE 重编号让整库一遍既廉价又幂等（零模型调用）。
  # debounce 用全局时钟（针对任意文件，不再 per-file），避免 fswatch 突发时反复全量。
  (( now - last_ingest < DEBOUNCE )) && continue
  last_ingest=$now
  echo "[watch:ingest] $(date '+%H:%M:%S') 检测到变化: $session_id（全量重读房间）"
  # 串行化：重叠的 fswatch 事件不会对同一 DB 并发跑两个 ingest。
  ingest_rc=0
  ingest_out="$(with_lock python3 "$CLI" --ingest-only --ingest-claude-tree --max-messages 0 2>&1)" || ingest_rc=$?
  [[ -z "$ingest_out" ]] || printf '%s\n' "$ingest_out" | sed 's/^/  /'

  cards_rc=0
  cards_out=""
  if (( ingest_rc == 0 )); then
    cards_out="$(with_lock python3 "$CLI" --rebuild-cards 2>&1)" || cards_rc=$?
    [[ -z "$cards_out" ]] || printf '%s\n' "$cards_out" | sed 's/^/  /'
  fi

  if (( ingest_rc != 0 || cards_rc != 0 )); then
    fail_out="${cards_out:-$ingest_out}"
    (( ingest_rc != 0 )) && fail_out="$ingest_out"
    held="$(neroli_alert_lock_held_seconds "$fail_out")"
    if [[ -n "$held" ]]; then
      if (( held >= 1800 )); then
        neroli_alert "实时入库等锁超时（held=${held}s），详见 logs/watch-ingest.log" "watch-ingest-lock" "lock-timeout"
      fi
    else
      reason="$(printf '%s\n' "$fail_out" | awk 'NF{line=$0} END{print line}')"
      reason="$(printf '%s' "${reason:-error}" | tr '\r\n\t' '   ' | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c 1-140)"
      alert_sig="$(printf '%s' "$reason" | sed -E 's/[0-9]+/[N]/g')"
      neroli_alert "实时入库/刷卡失败：${reason}（详见 logs/watch-ingest.log）" "watch-ingest" "$alert_sig"
    fi
  else
    neroli_alert_clear "watch-ingest"
    neroli_alert_clear "watch-ingest-lock"
  fi
done
