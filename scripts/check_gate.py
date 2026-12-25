#!/usr/bin/env python3
"""Deterministic diff-risk gate for Neroli.

Checks git changes against a base ref (plus uncommitted workspace changes) to:
1. Classify touched files into Red-Zone vs Green/Gray.
2. Detect potential weakening of locked tests under tests/contracts/
   (net removal of `def test_` or `assert` / `self.assert*` lines).

Pure standard library; exits non-zero if --strict-contracts is passed and a
locked contract test appears weakened.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RED_ZONE_EXACT: frozenset[str] = frozenset({
    "src/db.py",
    "src/policy.py",
    "src/config.py",
    "src/model.py",
    "src/workbench.py",
    "src/tree_topology.py",
    ".gitignore",
    "bin/gate.sh",
    "scripts/check_gate.py",
})

RED_ZONE_PREFIXES: tuple[str, ...] = (
    "migrations/",
    "tests/contracts/",
    ".github/workflows/",
)

TEST_DEF_RE = re.compile(r"^\s*def\s+test_[A-Za-z0-9_]*\s*\(")
ASSERT_RE = re.compile(r"^\s*(?:self\.assert[A-Za-z0-9_]*\s*\(|assert\s+)")


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _ref_exists(ref: str) -> bool:
    return _git("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0


def _collect_changed_files(base: str) -> list[str]:
    files: set[str] = set()
    if _ref_exists(base):
        proc = _git("diff", "--name-only", f"{base}...HEAD", check=False)
        if proc.returncode == 0:
            files.update(line.strip() for line in proc.stdout.splitlines() if line.strip())
    for cmd in (
        ("diff", "--name-only"),
        ("diff", "--cached", "--name-only"),
        ("ls-files", "--others", "--exclude-standard"),
    ):
        proc = _git(*cmd, check=False)
        if proc.returncode == 0:
            files.update(line.strip() for line in proc.stdout.splitlines() if line.strip())
    return sorted(files)


def _is_red_zone(rel_path: str) -> bool:
    if rel_path in RED_ZONE_EXACT:
        return True
    return any(rel_path.startswith(prefix) for prefix in RED_ZONE_PREFIXES)


def _count_diff_deltas(diff_text: str) -> tuple[int, int]:
    """Return (net_test_defs_delta, net_asserts_delta) for unified diff text."""
    test_added = test_removed = 0
    assert_added = assert_removed = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if line.startswith("+"):
            body = line[1:]
            if TEST_DEF_RE.match(body):
                test_added += 1
            if ASSERT_RE.match(body):
                assert_added += 1
        elif line.startswith("-"):
            body = line[1:]
            if TEST_DEF_RE.match(body):
                test_removed += 1
            if ASSERT_RE.match(body):
                assert_removed += 1
    return (test_added - test_removed, assert_added - assert_removed)


def _split_diff_by_file(diff_text: str) -> dict[str, str]:
    """Split a full unified diff (preserving rename headers) into per-new-path chunks."""
    chunks: dict[str, list[str]] = {}
    current_path: str | None = None
    buf: list[str] = []

    def _flush() -> None:
        if current_path is not None and buf:
            chunks[current_path] = list(buf)

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush()
            buf = [line]
            parts = line.split()
            current_path = parts[3][2:] if len(parts) >= 4 and parts[3].startswith("b/") else None
            continue
        if current_path is not None:
            buf.append(line)
    _flush()
    return {k: "\n".join(v) for k, v in chunks.items()}


def _contract_diff_for_file(rel_path: str) -> str:
    parts: list[str] = []
    for cmd in (
        ("diff", "-U0", "--cached", "--", rel_path),
        ("diff", "-U0", "--", rel_path),
    ):
        d = _git(*cmd, check=False)
        if d.returncode == 0 and d.stdout:
            parts.append(d.stdout)
    return "\n".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Neroli diff-risk gate")
    parser.add_argument("--base", default="main", help="Git base ref for comparison (default: main)")
    parser.add_argument(
        "--strict-contracts",
        action="store_true",
        help="Exit non-zero if locked tests under tests/contracts/ appear weakened",
    )
    args = parser.parse_args()

    changed = _collect_changed_files(args.base)
    red_touched = [p for p in changed if _is_red_zone(p)]
    contract_touched = [
        p for p in changed if p.startswith("tests/contracts/") and p.endswith(".py")
    ]

    # Compare contract test files holistically across renames (e.g. git mv into tests/contracts/)
    # plus per-file deltas so pure additions/moves aren't misflagged.
    base_exists = _ref_exists(args.base)
    weakened: list[tuple[str, int, int]] = []
    if contract_touched:
        if base_exists:
            mb = _git("merge-base", args.base, "HEAD", check=False)
            base_ref = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else args.base
            # Run full diff with -M so rename detection works across moved files.
            full_diff = _git("diff", "-M", "-U0", base_ref, check=False)
            by_file = _split_diff_by_file(full_diff.stdout)
            for rel in contract_touched:
                d_text = by_file.get(rel, "")
                td, ad = _count_diff_deltas(d_text)
                if td < 0 or ad < 0:
                    weakened.append((rel, td, ad))
        else:
            for rel in contract_touched:
                d_text = _contract_diff_for_file(rel)
                td, ad = _count_diff_deltas(d_text)
                if td < 0 or ad < 0:
                    weakened.append((rel, td, ad))

    print("=== Neroli Gate Report ===")
    print(f"Base ref: {args.base} (exists={base_exists})")
    print(f"Changed files: {len(changed)}")
    if not base_exists:
        print(f"WARNING: base ref {args.base!r} not found; only uncommitted workspace changes were inspected.")

    if not changed:
        print("Status: GREEN (no changes detected)")
        return 0

    if red_touched:
        print("Status: RED_ZONE_TOUCHED")
        print("Needs Independent Verify: YES")
        print("Red-zone files touched:")
        for p in red_touched:
            print(f"  - {p}")
    else:
        print("Status: GREEN")
        print("Needs Independent Verify: NO")

    if weakened:
        print("LOCKED_TEST_WEAKENED detected in tests/contracts/:")
        for rel, td, ad in weakened:
            print(f"  - {rel} (test_defs delta={td:+d}, asserts delta={ad:+d})")
        if args.strict_contracts:
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
