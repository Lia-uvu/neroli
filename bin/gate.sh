#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "[gate] 1/3 Running locked contract tests (tests/contracts)..."
python3 -m unittest discover -s tests/contracts -v

echo "[gate] 2/3 Running full test suite (tests)..."
python3 -m unittest discover -s tests -q

echo "[gate] 3/3 Running diff-risk & locked-test gate..."
python3 scripts/check_gate.py "$@"
