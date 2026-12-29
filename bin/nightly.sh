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

source "$PIPELINE/bin/alert-lib.sh"

# 报警：写日志之外，存在 bin/alert-local.sh（gitignored，部署方自备）就调它。
# 各步失败静默吞掉的教训：2026-07-11 curate 连崩，digest/constants 冻了三天才被人发现。
alert() {
  neroli_alert "$1"
}
trap 'alert "nightly 在第 ${LINENO} 行意外退出，详见 logs/nightly.log"' ERR

cd "$SRC"
source "$PIPELINE/bin/lock-lib.sh"

GENERATE_MISSING_CARDS=$(python3 -c "import json; print('1' if json.load(open('$SETTINGS')).get('nightly',{}).get('generate_missing_cards', False) else '')")

# 1. 补漏：给白天没触发阈值的冷 session 出卡。
#    调用方式与模型按 settings.model_profiles + settings.card_gen.model_profile / rooms.json sources[].card_model，
#    全部由 CLI 自建；房间按来源自动派生。
if [[ -n "$GENERATE_MISSING_CARDS" ]]; then
  echo "[1/7] sweep cold sessions"
  with_lock python3 cli.py --process-existing --skip-processed \
    || alert "补漏出卡失败（continuing）"
else
  echo "[1/7] sweep cold sessions skipped (settings.nightly.generate_missing_cards=false)"
fi

# 2. 重建 v2 索引（Leiden hierarchy + .npz vector cache；settings.index 可切换/暂停）
echo "[2/7] rebuild index"
INDEX_OUT="$(with_lock python3 cli.py --rebuild-index)"
printf '%s\n' "$INDEX_OUT"
neroli_check_index_degraded "$INDEX_OUT" "nightly-index-degraded" "nightly 实体裁判/索引重建软降级" "logs/nightly.log" "rebuilt index:"

# 2b. 同步 runtime_inject 滞回自动静音（独立于 index 域，失败不挡后续）
python3 "$PIPELINE/bin/runtime-inject.py" --sync-mutes \
  || alert "runtime_inject 滞回静音同步失败（continuing）"

# 3. 预热 share 向量（--sem 跨房间匹配用；幂等，只补缺的，失败不挡后续）
echo "[3/7] backfill share vectors"
python3 "$PIPELINE/scripts/backfill_share_vecs.py" \
  || alert "share 向量预热失败，--sem 跨房间会漏新卡（continuing）"

# 4. 离线 Jev 显著度打标（card_salience；默认走 API 增量指纹重算并清理陈旧卡；
#    score_salience.py 开场已快照候选簇且逐簇短事务提交，推理期间不持有 ingest.lock.d）
SALIENCE_ENABLED=$(python3 -c "import json; print('true' if json.load(open('$SETTINGS')).get('salience',{}).get('enabled') else 'false')")
SALIENCE_BACKEND=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('salience',{}).get('backend', 'mlx'))")
SALIENCE_PY=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('salience',{}).get('python',''))")
SALIENCE_MODE=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('salience',{}).get('nightly_mode', 'changed'))")
SALIENCE_LIMIT=$(python3 -c "import json; print(json.load(open('$SETTINGS')).get('salience',{}).get('nightly_limit', 0))")
SALIENCE_RUNNER=""
if [[ "$SALIENCE_ENABLED" == "true" ]]; then
  if [[ "$SALIENCE_BACKEND" == "api" ]]; then
    SALIENCE_RUNNER="python3"
  elif [[ -n "$SALIENCE_PY" && -x "$SALIENCE_PY" ]]; then
    SALIENCE_RUNNER="$SALIENCE_PY"
  fi
fi
if [[ -n "$SALIENCE_RUNNER" ]]; then
  SALIENCE_ARGS=(--backend "$SALIENCE_BACKEND")
  if [[ "$SALIENCE_MODE" == "full" ]]; then
    SALIENCE_ARGS+=(--force)
  elif [[ "$SALIENCE_MODE" == "changed" ]]; then
    SALIENCE_ARGS+=(--changed)
  fi
  if [[ "$SALIENCE_LIMIT" =~ ^[0-9]+$ ]] && (( SALIENCE_LIMIT > 0 )); then
    SALIENCE_ARGS+=(--limit "$SALIENCE_LIMIT")
  fi
  echo "[4/7] score card salience (backend=$SALIENCE_BACKEND, mode=$SALIENCE_MODE, limit=$SALIENCE_LIMIT)"
  "$SALIENCE_RUNNER" "$PIPELINE/scripts/score_salience.py" "${SALIENCE_ARGS[@]}" \
    || alert "card_salience 打标失败（continuing）"
else
  echo "[4/7] score card salience skipped (salience disabled or runner unavailable)"
fi

# 5. 刷原料 cards-last-24
echo "[5/7] rebuild cards-last-24"
with_lock python3 cli.py --rebuild-cards

# 6. agent 读取 cards-last-24，并用只读 recall 核实后写 summary-last-24。
echo "[6/7] summarize last 24h"
with_lock python3 cli.py --summarize-last24 \
  || alert "last24 summary 失败，保留上一版 summary-last-24（continuing）"

# 7. 中期层（馆员）：快照 → 每房间工作台 + curator agent → 背景摘要 digest。
#    调用方式与模型按 settings.model_profiles + settings.midlayer.model_profile，CLI 自建。
#    midlayer.enabled=false 时整体跳过；nightly_interval_days > 1 时每晚仍攒快照，仅到期房间跑 curate。
CURATE_INTERVAL=$(python3 -c "import json; print(int(json.load(open('$SETTINGS')).get('midlayer',{}).get('nightly_interval_days', 1) or 1))")
echo "[7/7] midlayer curate (snapshot + curator, interval=${CURATE_INTERVAL}d)"
CURATE_OUT=""
if (( CURATE_INTERVAL <= 1 )); then
  if CURATE_OUT="$(with_lock python3 cli.py --curate 2>&1)"; then
    [[ -z "$CURATE_OUT" ]] || printf '%s\n' "$CURATE_OUT"
  else
    [[ -z "$CURATE_OUT" ]] || printf '%s\n' "$CURATE_OUT"
    alert "curate 失败，digest 今晚没更新（continuing）"
  fi
else
  with_lock python3 cli.py --curate-snapshot \
    || alert "curate-snapshot 失败（continuing）"
  DUE_ROOMS=$(PYTHONPATH="$SRC" python3 - "$DB" "$CURATE_INTERVAL" <<'PY'
import datetime as dt, sys
from pathlib import Path
import config, curator, db, treesnap

db_path, interval = Path(sys.argv[1]), int(sys.argv[2])
cfg = config.load()
if not (cfg.settings.get("midlayer") or {}).get("enabled", True):
    sys.exit(0)
today_str = treesnap.tonight_night(cfg=cfg)
today = dt.date.fromisoformat(today_str)
conn = db.connect(db_path)
for room in curator.curate_rooms(cfg=cfg):
    row = conn.execute(
        "SELECT MAX(night) FROM digests WHERE room = ? AND night <= ?",
        (room, today_str),
    ).fetchone()
    last_str = row[0] if row and row[0] else None
    if last_str is None:
        print(room)
        continue
    if (today - dt.date.fromisoformat(last_str)).days >= interval:
        print(room)
PY
)
  if [[ -z "$DUE_ROOMS" ]]; then
    echo "curate skipped: all rooms within ${CURATE_INTERVAL}d interval"
  else
    while IFS= read -r room; do
      [[ -z "$room" ]] && continue
      if ROOM_OUT="$(with_lock python3 cli.py --curate --room "$room" 2>&1)"; then
        [[ -z "$ROOM_OUT" ]] || printf '%s\n' "$ROOM_OUT"
        CURATE_OUT+="${ROOM_OUT}"$'\n'
      else
        [[ -z "$ROOM_OUT" ]] || printf '%s\n' "$ROOM_OUT"
        CURATE_OUT+="${ROOM_OUT}"$'\n'
        alert "curate ${room} 失败，digest 今晚没更新（continuing）"
      fi
    done <<< "$DUE_ROOMS"
  fi
fi
neroli_check_curator_feedback "$CURATE_OUT"

echo "==== $(date '+%Y-%m-%d %H:%M:%S %z') nightly done ===="
