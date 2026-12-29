#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

FULL=0
PASS_ARGS=()
for arg in "$@"; do
  if [ "$arg" = "--full" ]; then
    FULL=1
  else
    PASS_ARGS+=("$arg")
  fi
done

if [ "$FULL" -eq 1 ]; then
  MODE="full"
  ROUTE="all"
else
  MODE="routed"
  ROUTE="$(python3 scripts/check_gate.py --route-tests "${PASS_ARGS[@]+"${PASS_ARGS[@]}"}")"
fi

if [ "$ROUTE" = "all" ]; then
  echo "[gate] 1/3 Running locked contract tests (tests/contracts)..."
  python3 -m unittest discover -s tests/contracts -v

  echo "[gate] 2/3 Running full test suite (tests)..."
  python3 -m unittest discover -s tests -q
else
  echo "[gate] 1/3 Running locked contract tests (tests/contracts)..."
  python3 -m unittest discover -s tests/contracts -v

  EXTRA_DIRS=""
  for d in $ROUTE; do
    if [ "$d" != "contracts" ]; then
      EXTRA_DIRS="$EXTRA_DIRS $d"
    fi
  done
  if [ -n "$EXTRA_DIRS" ]; then
    echo "[gate] 2/3 Running routed domain tests:$EXTRA_DIRS..."
    for d in $EXTRA_DIRS; do
      python3 -m unittest discover -s "tests/$d" -q
    done
  else
    echo "[gate] 2/3 No domain test dirs impacted (docs/prompts-only change)."
  fi
fi

echo "[gate] 3/3 Running diff-risk & locked-test gate..."
python3 scripts/check_gate.py --strict-contracts "${PASS_ARGS[@]+"${PASS_ARGS[@]}"}"
python3 scripts/check_gate.py --stamp-gate --gate-mode "$MODE" "${PASS_ARGS[@]+"${PASS_ARGS[@]}"}"
