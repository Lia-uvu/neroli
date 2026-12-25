"""Executable architecture and repo-boundary invariants for Neroli.

Replaces prose checklists with static AST checks, import-purity probes,
schema-version sync checks, and public-repo boundary assertions.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

import db  # noqa: E402

PURE_CORE = frozenset({
    "entity_resolve_core",
    "memory_types",
    "salience_core",
    "submitcheck",
    "summarycheck",
    "timefmt",
    "treesnap_core",
})

INFRA_CORE = frozenset({
    "config",
    "db",
    "model",
    "policy",
    "tree_topology",
    "workbench",
})

PURE_SUBMODULES: frozenset[str] = frozenset({
    "retrieval/render.py",
    "retrieval/types.py",
})

FORBIDDEN_PURE_LOCAL_IMPORTS = INFRA_CORE - frozenset({"config"})

FORBIDDEN_PURE_IO_IMPORTS = frozenset({
    "sqlite3",
    "urllib",
    "http",
    "requests",
    "httpx",
    "socket",
    "subprocess",
})

SHARED_CORE = PURE_CORE | INFRA_CORE

ORCHESTRATORS = frozenset({
    "cli",
    "pipeline",
    "card_queue",
    "outputs",
})

DOMAINS: dict[str, frozenset[str]] = {
    "ingest": frozenset({
        "agy_adapter",
        "claude_ai_adapter",
        "claude_code_adapter",
        "kelivo_adapter",
        "loaders",
        "incremental",
    }),
    "card_gen": frozenset({"gen_cards", "tree_cards"}),
    "index": frozenset({
        "embedding",
        "entity_resolve",
        "graph",
        "community",
        "salience",
    }),
    "context": frozenset({"context", "last24", "summarycheck"}),
    "midlayer": frozenset({"treesnap", "curator", "submitcheck", "tempo", "pins"}),
    "search": frozenset({"retrieval", "history", "mcp_server"}),
}

ALLOWED_CROSS_DOMAIN: frozenset[tuple[str, str]] = frozenset({
    ("search", "embedding"),
})

MODULE_TO_DOMAIN: dict[str, str] = {
    mod: domain for domain, mods in DOMAINS.items() for mod in mods
}


def _top_level_src_modules() -> set[str]:
    mods: set[str] = set()
    for entry in SRC_DIR.iterdir():
        if entry.name == "__pycache__" or entry.name.startswith("."):
            continue
        if entry.is_dir() and (entry / "__init__.py").exists():
            mods.add(entry.name)
        elif entry.is_file() and entry.suffix == ".py":
            mods.add(entry.stem)
    return mods


def _local_imports(py_file: Path, local_mods: set[str]) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in local_mods:
                    found.add(top)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            top = node.module.split(".")[0]
            if top in local_mods:
                found.add(top)
    return found


class ArchitectureInvariantsContractTest(unittest.TestCase):
    def test_infra_core_never_imports_domains_or_orchestrators(self) -> None:
        local_mods = _top_level_src_modules()
        forbidden = ORCHESTRATORS | set(MODULE_TO_DOMAIN)
        violations: list[str] = []
        for mod in sorted(INFRA_CORE):
            py_file = SRC_DIR / f"{mod}.py"
            if not py_file.exists():
                continue
            for imp in sorted(_local_imports(py_file, local_mods)):
                if imp in forbidden:
                    rel = py_file.relative_to(ROOT)
                    violations.append(f"{rel} (INFRA_CORE) imports {imp}")
        self.assertEqual(
            violations,
            [],
            "INFRA_CORE must never import domain or orchestrator modules:\n"
            + "\n".join(violations),
        )

    def test_pure_core_has_no_io_or_infra_imports(self) -> None:
        local_mods = _top_level_src_modules()
        forbidden_local = FORBIDDEN_PURE_LOCAL_IMPORTS | ORCHESTRATORS | set(MODULE_TO_DOMAIN)
        targets: list[Path] = []
        for mod in sorted(PURE_CORE):
            p = SRC_DIR / f"{mod}.py"
            if p.exists():
                targets.append(p)
        for rel_sub in sorted(PURE_SUBMODULES):
            p = SRC_DIR / rel_sub
            if p.exists():
                targets.append(p)

        violations: list[str] = []
        for py_file in targets:
            rel = py_file.relative_to(ROOT)
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                tops: list[str] = []
                if isinstance(node, ast.Import):
                    tops = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    tops = [node.module.split(".")[0]]
                for top in tops:
                    if top in FORBIDDEN_PURE_IO_IMPORTS:
                        violations.append(f"{rel} (PURE) imports forbidden I/O module {top}")
                    elif top in local_mods and top in forbidden_local:
                        violations.append(f"{rel} (PURE) imports forbidden local module {top}")

        self.assertEqual(
            violations,
            [],
            "PURE_CORE / PURE_SUBMODULES must stay side-effect free:\n"
            + "\n".join(violations),
        )

    def test_domain_module_import_isolation(self) -> None:
        local_mods = _top_level_src_modules()
        known = SHARED_CORE | ORCHESTRATORS | set(MODULE_TO_DOMAIN)
        self.assertEqual(
            local_mods - known,
            set(),
            f"Unclassified top-level src modules: {sorted(local_mods - known)}",
        )

        violations: list[str] = []
        for domain, mods in DOMAINS.items():
            for mod in sorted(mods):
                target = SRC_DIR / mod
                py_files = (
                    sorted(target.rglob("*.py"))
                    if target.is_dir()
                    else [SRC_DIR / f"{mod}.py"]
                )
                for py_file in py_files:
                    for imp in sorted(_local_imports(py_file, local_mods)):
                        if imp in SHARED_CORE or imp in mods:
                            continue
                        if (domain, imp) in ALLOWED_CROSS_DOMAIN:
                            continue
                        rel = py_file.relative_to(ROOT)
                        violations.append(
                            f"{rel} (domain={domain}) imports {imp}"
                        )

        self.assertEqual(
            violations,
            [],
            "Cross-domain import violations:\n" + "\n".join(violations),
        )

    def test_downstream_has_no_source_branches(self) -> None:
        downstream = ("card_gen", "index", "context", "midlayer", "search")
        sources = r"(claude_code|claude_ai|porch|agy|codex)"
        eq_pattern = re.compile(rf"\bsource\s*[!=]=\s*['\"]{sources}['\"]")
        in_pattern = re.compile(
            rf"\bsource\s+(?:not\s+)?in\s*[\(\[\{{][^)\}}\]]*{sources}"
        )

        hits: list[str] = []
        for domain in downstream:
            for mod in sorted(DOMAINS[domain]):
                target = SRC_DIR / mod
                py_files = (
                    sorted(target.rglob("*.py"))
                    if target.is_dir()
                    else [SRC_DIR / f"{mod}.py"]
                )
                for py_file in py_files:
                    text = py_file.read_text(encoding="utf-8")
                    for pat in (eq_pattern, in_pattern):
                        for m in pat.finditer(text):
                            line_no = text[: m.start()].count("\n") + 1
                            rel = py_file.relative_to(ROOT)
                            hits.append(f"{rel}:{line_no}: {m.group(0)}")

        self.assertEqual(
            hits,
            [],
            "Downstream modules must not branch on source names:\n"
            + "\n".join(hits),
        )

    def test_config_import_is_pure(self) -> None:
        probe = (
            "import builtins, pathlib, sys\n"
            f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
            "_orig_open = builtins.open\n"
            "_orig_read_text = pathlib.Path.read_text\n"
            "def _guard_path(p):\n"
            "    s = str(p)\n"
            "    if s.endswith('rooms.json') or s.endswith('settings.json'):\n"
            "        raise AssertionError(f'config read on import: {s}')\n"
            "def _guarded_open(file, *args, **kwargs):\n"
            "    _guard_path(file)\n"
            "    return _orig_open(file, *args, **kwargs)\n"
            "def _guarded_read_text(self, *args, **kwargs):\n"
            "    _guard_path(self)\n"
            "    return _orig_read_text(self, *args, **kwargs)\n"
            "builtins.open = _guarded_open\n"
            "pathlib.Path.read_text = _guarded_read_text\n"
            "import config\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"importing config failed or read config files:\n{proc.stderr}",
        )

    def test_schema_version_and_migrations_in_sync(self) -> None:
        expected = db.SCHEMA_VERSION

        schema_sql = (ROOT / "config" / "schema.sql").read_text(encoding="utf-8")
        m_sql = re.search(r"PRAGMA\s+user_version\s*=\s*(\d+)\s*;", schema_sql)
        self.assertIsNotNone(m_sql, "config/schema.sql missing PRAGMA user_version")
        self.assertEqual(int(m_sql.group(1)), expected)

        migration_nums: list[int] = []
        for p in (ROOT / "migrations").glob("*.sql"):
            m_mig = re.match(r"^(\d+)-", p.name)
            if m_mig:
                migration_nums.append(int(m_mig.group(1)))
        self.assertTrue(migration_nums, "No NNN-*.sql files found in migrations/")
        self.assertEqual(max(migration_nums), expected)

        first_line = (ROOT / "schema.md").read_text(encoding="utf-8").splitlines()[0]
        m_doc = re.search(r"[（(]v(\d+)[）)]", first_line)
        self.assertIsNotNone(m_doc, f"schema.md line 1 missing (vN): {first_line!r}")
        self.assertEqual(int(m_doc.group(1)), expected)

    def test_public_repo_boundary(self) -> None:
        if not (ROOT / ".git").exists():
            self.skipTest("not a git checkout")

        proc = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files"],
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = [line for line in proc.stdout.splitlines() if line.strip()]

        forbidden_exact = {
            ".env",
            "config/rooms.json",
            "config/settings.json",
            "bin/alert-local.sh",
            "prompts/gen-cards-prompt.md",
            "prompts/structure.md",
        }
        leaked: list[str] = []
        for path in tracked:
            if path in forbidden_exact:
                leaked.append(path)
            elif path.endswith(".local.md"):
                leaked.append(path)
            elif path.startswith("skills/design/"):
                leaked.append(path)
            elif (
                path.startswith("prompts/personas/")
                and path.endswith(".md")
                and not path.endswith(".example.md")
            ):
                leaked.append(path)

        self.assertEqual(
            leaked,
            [],
            f"Private/local files tracked in public repo: {leaked}",
        )

        rooms_path = ROOT / "config" / "rooms.json"
        if not rooms_path.exists():
            return

        rooms_data = json.loads(rooms_path.read_text(encoding="utf-8"))
        generic_names = {"main", "default", "example", "test", "room"}
        if isinstance(rooms_data, dict):
            raw_rooms = rooms_data.get("rooms", {})
            if isinstance(raw_rooms, dict):
                names = list(raw_rooms.keys())
            elif isinstance(raw_rooms, list):
                names = [
                    r["name"]
                    for r in raw_rooms
                    if isinstance(r, dict) and isinstance(r.get("name"), str)
                ]
            else:
                names = []
        else:
            names = []

        private_names = [
            n for n in names if n and n not in generic_names
        ]
        if not private_names:
            return

        pattern = re.compile(
            r"\b(" + "|".join(re.escape(n) for n in private_names) + r")\b"
        )
        name_hits: list[str] = []
        for rel_path in tracked:
            is_src = rel_path.startswith("src/") and rel_path.endswith(".py")
            is_example_cfg = (
                rel_path.startswith("config/")
                and rel_path.endswith(".example.json")
            )
            if not (is_src or is_example_cfg):
                continue
            text = (ROOT / rel_path).read_text(encoding="utf-8")
            for m in pattern.finditer(text):
                line_no = text[: m.start()].count("\n") + 1
                name_hits.append(f"{rel_path}:{line_no}: {m.group(0)}")

        self.assertEqual(
            name_hits,
            [],
            "Private room names leaked into tracked public files:\n"
            + "\n".join(name_hits),
        )


if __name__ == "__main__":
    unittest.main()
