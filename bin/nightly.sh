#!/usr/bin/env bash
# 夜间维护：补漏/重聚类 → 刷 cards-last-24 → agent 写 summary-last-24 → curator。
# v4 Option A 保留旧卡层时，不自动补漏出卡，避免大额模型重跑。
set -euo pipefail

PIPELINE="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$PIPELINE/src"
DB="$PIPELINE/data/fragments.db"
LOGS="$PIPELINE/logs"
LOG="$LOGS/nightly.log"
SETTINGS="$PIPELINE/config/settings.json"
LOCKDIR="$PIPELINE/data/ingest.lock.d"
LOCK_LABEL="nightly"
# Nightly is the once-a-day maintenance waterline. A foreground card/curator run may
# legitimately hold the shared DB lock for longer than the default 60 seconds, so
# queue behind it instead of abandoning the entire nightly run. 0 means no deadline.
LOCK_WAIT_TRIES=0

mkdir -p "$LOGS"

# 单日志超过 LOG_MAX_BYTES（默认 2MB）保留 1 份 .1 历史；copytruncate 兼容常驻 launchd daemon 的已打开 fd。
LOG_MAX_BYTES="${NEROLI_LOG_MAX_BYTES:-2097152}"
rotate_log() {
  local f="$1" size
  [[ -f "$f" ]] || return 0
  size=$(stat -f%z "$f" 2>/dev/null || wc -c < "$f" | tr -d ' ')
  (( size > LOG_MAX_BYTES )) || return 0
  cp -f "$f" "${f}.1" && : > "$f"
}
for _lf in nightly.log backup.log watch-ingest.log watch-cards.log; do
  rotate_log "$LOGS/$_lf"
done

exec >> "$LOG" 2>&1
echo "==== $(date '+%Y-%m-%d %H:%M:%S %z') nightly start ===="

# 报警：写日志之外，存在 bin/alert-local.sh（gitignored，部署方自备）就调它。
# 各步失败静默吞掉的教训：2026-07-11 curate 连崩，digest/constants 冻了三天才被人发现。
alert() {
  echo "[alert] $1"
  if [[ -x "$PIPELINE/bin/alert-local.sh" ]]; then
    "$PIPELINE/bin/alert-local.sh" "$1" || true
  fi
}
trap 'alert "nightly 在第 ${LINENO} 行意外退出，详见 logs/nightly.log"' ERR

cd "$SRC"
source "$PIPELINE/bin/lock-lib.sh"

GENERATE_MISSING_CARDS=$(python3 -c "import json; print('1' if json.load(open('$SETTINGS')).get('nightly',{}).get('generate_missing_cards', False) else '')")

# 1. 补漏：给白天没触发阈值的冷 session 出卡。
#    调用方式按 settings.model_access（cli/api/ollama），模型/effort 按 settings.card_gen，
#    全部由 CLI 自建；房间按来源自动派生。
if [[ -n "$GENERATE_MISSING_CARDS" ]]; then
  echo "[1/6] sweep cold sessions"
  with_lock python3 cli.py --process-existing --skip-processed \
    || alert "补漏出卡失败（continuing）"
else
  echo "[1/6] sweep cold sessions skipped (settings.nightly.generate_missing_cards=false)"
fi

# 2. 重建 v2 索引（Leiden hierarchy；settings.index 可切换/暂停）
echo "[2/6] rebuild index"
with_lock python3 cli.py --rebuild-index

# 3. 预热 share 向量（--sem 跨房间匹配用；幂等，只补缺的，失败不挡后续）
echo "[3/6] backfill share vectors"
python3 "$PIPELINE/scripts/backfill_share_vecs.py" \
  || alert "share 向量预热失败，--sem 跨房间会漏新卡（continuing）"

# 4. 刷原料 cards-last-24
echo "[4/6] rebuild cards-last-24"
with_lock python3 cli.py --rebuild-cards

# 5. agent 读取 cards-last-24，并用只读 recall 核实后写 summary-last-24。
echo "[5/6] summarize last 24h"
with_lock python3 cli.py --summarize-last24 \
  || alert "last24 summary 失败，保留上一版 summary-last-24（continuing）"

# 6. 中期层（馆员）：快照 → 每房间工作台 + curator agent → 近况总结 digest + constants。
#    调用方式按 settings.model_access，模型按 settings.midlayer.model/reasoning_effort，CLI 自建。
#    midlayer.enabled=false 时整体跳过；只想攒快照不调模型，把这行换成 --curate-snapshot。
echo "[6/6] midlayer curate (snapshot + curator)"
with_lock python3 cli.py --curate \
  || alert "curate 失败，digest/constants 今晚没更新（continuing）"

echo "==== $(date '+%Y-%m-%d %H:%M:%S %z') nightly done ===="
