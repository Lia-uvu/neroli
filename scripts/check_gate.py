#!/usr/bin/env python3
"""Deterministic diff-risk, test-routing, and stamp gate for Neroli.

Pure standard library. Uses ``origin/main`` as the default base ref when it
exists (falling back to ``main``) so unpushed commits on ``main`` and feature
branches are both covered identically.

Stamps live inside ``.git/`` (never tracked in the repository):
- ``.git/neroli-gate-stamp.json``: records passing ``bin/gate.sh`` for ``tree_hash``.
- ``.git/neroli-verify-stamp.json``: records independent read-only Verify for ``red_hash``.

Both hashes are computed from file contents / binary diff (NOT ``HEAD`` SHA),
so running ``bin/gate.sh`` right before ``git commit`` remains valid after
committing the exact same contents.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
def _resolve_git_dir() -> Path:
    proc = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        raw = Path(proc.stdout.strip())
        return raw if raw.is_absolute() else (ROOT / raw)
    return ROOT / ".git"


GIT_DIR = _resolve_git_dir()
GATE_STAMP_FILE = GIT_DIR / "neroli-gate-stamp.json"
VERIFY_STAMP_FILE = GIT_DIR / "neroli-verify-stamp.json"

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

# Domain-to-test-directory mapping for targeted test routing.
MODULE_TO_TEST_DIR: dict[str, str] = {
    "agy_adapter.py": "ingest",
    "claude_ai_adapter.py": "ingest",
    "claude_code_adapter.py": "ingest",
    "kelivo_adapter.py": "ingest",
    "loaders.py": "ingest",
    "incremental.py": "ingest",
    "gen_cards.py": "card_gen",
    "tree_cards.py": "card_gen",
    "embedding.py": "index",
    "entity_resolve.py": "index",
    "graph.py": "index",
    "community.py": "index",
    "salience.py": "index",
    "context.py": "midlayer",
    "last24.py": "midlayer",
    "treesnap.py": "midlayer",
    "curator.py": "midlayer",
    "tempo.py": "midlayer",
    "pins.py": "midlayer",
    "history.py": "search",
    "mcp_server.py": "search",
}

TEST_DEF_RE = re.compile(r"^\s*def\s+test_[A-Za-z0-9_]*\s*\(")
ASSERT_RE = re.compile(r"^\s*(?:self\.assert[A-Za-z0-9_]*\s*\(|assert\s+)")


def _git(*args: str, check: bool = True, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True,
        text=text,
        check=check,
    )


def _ref_exists(ref: str) -> bool:
    return _git("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0


def _resolve_default_base(explicit_base: str | None) -> str:
    if explicit_base:
        return explicit_base
    if _ref_exists("origin/main"):
        return "origin/main"
    return "main"


def _merge_base_ref(base: str) -> str | None:
    if not _ref_exists(base):
        return None
    mb = _git("merge-base", base, "HEAD", check=False)
    if mb.returncode == 0 and mb.stdout.strip():
        return mb.stdout.strip()
    return base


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


def _compute_state_hashes(base: str) -> tuple[str, list[str], str]:
    """Return ``(tree_hash, red_files, red_hash)`` derived strictly from file contents.

    Hashes each changed file's current bytes (or ``<deleted>``) uniformly
    regardless of whether it is untracked, staged, or already committed, so
    committing right after ``bin/gate.sh`` never invalidates the stamp.
    """
    changed = _collect_changed_files(base)
    red_files = [p for p in changed if _is_red_zone(p)]
    base_ref = _merge_base_ref(base)

    h_tree = hashlib.sha256()
    h_tree.update(f"base:{base_ref or '<none>'}\n".encode("utf-8"))
    for rel in changed:
        full = ROOT / rel
        h_tree.update(f"FILE:{rel}\n".encode("utf-8"))
        if full.is_file():
            h_tree.update(hashlib.sha256(full.read_bytes()).digest())
        else:
            h_tree.update(b"<deleted>")
    tree_hash = h_tree.hexdigest()

    if not red_files:
        return tree_hash, [], ""

    h_red = hashlib.sha256()
    for rel in sorted(red_files):
        full = ROOT / rel
        h_red.update(f"RED:{rel}\n".encode("utf-8"))
        if full.is_file():
            h_red.update(hashlib.sha256(full.read_bytes()).digest())
        else:
            h_red.update(b"<deleted>")
    return tree_hash, red_files, h_red.hexdigest()


def _route_test_dirs(changed: list[str]) -> list[str]:
    """Return test suite dirs to run: ``['all']`` or subset under ``tests/``."""
    if not changed:
        return ["contracts"]

    dirs: set[str] = {"contracts"}
    for rel in changed:
        if _is_red_zone(rel):
            return ["all"]
        if rel.endswith(".md") or rel.startswith(("docs/", "prompts/")):
            continue
        if rel.startswith("tests/"):
            parts = rel.split("/")
            if len(parts) >= 2 and (ROOT / "tests" / parts[1]).is_dir():
                dirs.add(parts[1])
            else:
                return ["all"]
            continue
        if rel.startswith(("src/retrieval/", "src/runtime_inject/")):
            dirs.add("search")
            continue
        if rel.startswith("src/"):
            fname = rel.split("/", 1)[1]
            mapped = MODULE_TO_TEST_DIR.get(fname)
            if mapped:
                dirs.add(mapped)
            else:
                # Core, orchestrator, or unknown src/ module -> full suite
                return ["all"]
            continue
        return ["all"]

    return sorted(dirs)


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


def _load_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _check_weakened_contracts(base: str, changed: list[str]) -> list[tuple[str, int, int]]:
    contract_touched = [
        p for p in changed if p.startswith("tests/contracts/") and p.endswith(".py")
    ]
    if not contract_touched:
        return []

    weakened: list[tuple[str, int, int]] = []
    base_ref = _merge_base_ref(base)
    if base_ref is not None:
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
    return weakened


def main() -> int:
    parser = argparse.ArgumentParser(description="Neroli diff-risk, routing, and stamp gate")
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref for comparison (default: origin/main if present, else main)",
    )
    parser.add_argument(
        "--strict-contracts",
        action="store_true",
        help="Exit non-zero if locked tests under tests/contracts/ appear weakened",
    )
    parser.add_argument(
        "--route-tests",
        action="store_true",
        help="Print space-separated test dirs to run ('all' or subdirs under tests/)",
    )
    parser.add_argument(
        "--stamp-gate",
        action="store_true",
        help="Write .git/neroli-gate-stamp.json for the current content tree hash",
    )
    parser.add_argument(
        "--gate-mode",
        default="routed",
        help="Gate mode label stored by --stamp-gate (e.g. routed, full)",
    )
    parser.add_argument(
        "--stamp-verify",
        action="store_true",
        help="Write .git/neroli-verify-stamp.json for the current red-zone content hash",
    )
    parser.add_argument(
        "--note",
        default="",
        help="Short verification note stored by --stamp-verify",
    )
    parser.add_argument(
        "--check-ready",
        action="store_true",
        help="Exit non-zero unless gate stamp matches tree_hash and (if red) verify stamp matches red_hash",
    )
    args = parser.parse_args()

    base = _resolve_default_base(args.base)
    changed = _collect_changed_files(base)

    if args.route_tests:
        print(" ".join(_route_test_dirs(changed)))
        return 0

    tree_hash, red_files, red_hash = _compute_state_hashes(base)

    if args.stamp_gate:
        _write_json(
            GATE_STAMP_FILE,
            {
                "tree_hash": tree_hash,
                "red_hash": red_hash,
                "mode": args.gate_mode,
                "base": base,
                "timestamp": _now_iso(),
            },
        )
        print(f"[gate] stamped gate pass (mode={args.gate_mode}, tree={tree_hash[:12]})")
        return 0

    if args.stamp_verify:
        _write_json(
            VERIFY_STAMP_FILE,
            {
                "verified_red_hash": red_hash,
                "red_files": red_files,
                "note": args.note,
                "base": base,
                "timestamp": _now_iso(),
            },
        )
        print(f"[gate] stamped independent verify (red={red_hash[:12] or 'none'}, files={len(red_files)})")
        return 0

    if args.check_ready:
        if not changed:
            print("[gate] ready: no changes detected relative to", base)
            return 0
        problems: list[str] = []
        gate_stamp = _load_json(GATE_STAMP_FILE)
        if not gate_stamp or gate_stamp.get("tree_hash") != tree_hash:
            problems.append(
                "Missing or stale gate pass stamp for current changes. Run: ./bin/gate.sh"
            )
        if red_hash:
            verify_stamp = _load_json(VERIFY_STAMP_FILE)
            if not verify_stamp or verify_stamp.get("verified_red_hash") != red_hash:
                listed = ", ".join(red_files)
                problems.append(
                    f"Red-zone files changed without matching independent Verify stamp ({listed}). "
                    "Run independent read-only review using docs/verify-rubric.md on `git diff`, then: "
                    'python3 scripts/check_gate.py --stamp-verify --note "<summary>"'
                )
        if problems:
            print("[gate] BLOCKED:", file=sys.stderr)
            for msg in problems:
                print(f"  - {msg}", file=sys.stderr)
            return 1
        print(
            f"[gate] ready (tree={tree_hash[:12]}, red={red_hash[:12] or 'none'})"
        )
        return 0

    base_exists = _ref_exists(base)
    weakened = _check_weakened_contracts(base, changed)

    print("=== Neroli Gate Report ===")
    print(f"Base ref: {base} (exists={base_exists})")
    print(f"Changed files: {len(changed)}")
    print(f"Tree hash: {tree_hash[:12]}")
    if not base_exists:
        print(f"WARNING: base ref {base!r} not found; only uncommitted workspace changes were inspected.")

    if not changed:
        print("Status: GREEN (no changes detected)")
        return 0

    if red_files:
        verify_stamp = _load_json(VERIFY_STAMP_FILE)
        verified = bool(verify_stamp and verify_stamp.get("verified_red_hash") == red_hash)
        print("Status: RED_ZONE_TOUCHED")
        print(f"Red hash: {red_hash[:12]} (verified={'YES' if verified else 'NO'})")
        print(f"Needs Independent Verify: {'NO (stamp valid)' if verified else 'YES'}")
        print("Red-zone files touched:")
        for p in red_files:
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

    for rel in sorted(changed):
        if not (rel.startswith("src/") and rel.endswith(".py")):
            continue
        full = ROOT / rel
        if not full.is_file():
            continue
        line_count = len(full.read_text(encoding="utf-8", errors="replace").splitlines())
        if line_count > 700:
            print(f"[note] {rel} has {line_count} lines (>700); consider structure review")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
