# Neroli Independent Verify Rubric

Hard gates (`./bin/gate.sh`) already enforce module import boundaries, undefined-name checks, whole-repo leak scans, schema sync, and contract tests. Do **not** re-run or re-litigate what the machine checks already cover.

This read-only Verify pass exists solely to catch the **4 orthogonal blind spots** automated checks cannot see:

1. **Semantic drift & weakened assertions**
   - Tests stay green while behavior silently loosens (extra fallback returning default/empty values, relaxed filter condition, swallowed error).
   - Existing contract assertions weakened in place (e.g. `assertEqual(a, b)` swapped for `assertIsNotNone(a)`).
2. **Real entrypoint breakage & mock blind spots**
   - Changes break real callers (`bin/nightly.sh`, `bin/watch*.sh`, `src/cli.py`, `src/mcp_server.py`, or external re-exports).
   - Unit tests mock out the very path or boundary that actually changed.
3. **Architectural rot inside legal boundaries**
   - Special-case patches piled into a legal file, copy-pasted existing helpers, pure computation folded back into an I/O module, or core behavior changed while docs/comments now lie.
4. **Dirty real-world data & state-transition edges**
   - Clean `:memory:` tests miss `NULL` / legacy rows, concurrent lock contention, retry amplification, or state shifts across operations (e.g. untracked -> staged -> committed).

## Anti-Noise & Evidence Rules

- **No style/taste bikeshedding**: skip naming, formatting, docstring phrasing, and unrelated refactor suggestions.
- **Self-falsify first**: every `REAL ISSUE` must be verified against the real call chain or a read-only repro before reporting, and must include exact `file:line`.
- **Keep this rubric lean** (hard cap: 80 lines). Whenever Verify catches a class of bug that can be checked deterministically, promote it into `tests/contracts/test_architecture_invariants.py` instead of growing this file.

## Output Format

- **Verdict**: `PASS` or `ISSUES FOUND`
- **REAL ISSUES** *(blocks `--stamp-verify`)*: concise bullets with `file:line` and concrete evidence
- **MINOR NOTES** *(non-blocking)*: optional observations worth knowing
- **Blind-Spot Status**: one short line per item 1–4
