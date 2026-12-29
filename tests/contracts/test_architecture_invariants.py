"""Executable architecture and repo-boundary invariants for Neroli.

Replaces prose checklists with static AST checks, import-purity probes,
schema-version sync checks, and public-repo boundary assertions.
"""
from __future__ import annotations

import ast
import builtins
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
    "runtime_inject/core.py",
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
    "runtime_inject": frozenset({"runtime_inject"}),
}

ALLOWED_CROSS_DOMAIN: frozenset[tuple[str, str]] = frozenset({
    ("search", "embedding"),
    ("runtime_inject", "retrieval"),
})

MODULE_TO_DOMAIN: dict[str, str] = {
    mod: domain for domain, mods in DOMAINS.items() for mod in mods
}

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins)) | frozenset({
    "__name__",
    "__file__",
    "__doc__",
    "__package__",
    "__spec__",
    "__all__",
    "__annotations__",
    "__cached__",
    "__loader__",
    "__path__",
    "__builtins__",
})


def _collect_pattern_names(pat: ast.AST, out: set[str]) -> None:
    if isinstance(pat, ast.MatchAs):
        if pat.name:
            out.add(pat.name)
        if pat.pattern is not None:
            _collect_pattern_names(pat.pattern, out)
    elif isinstance(pat, ast.MatchStar):
        if pat.name:
            out.add(pat.name)
    elif isinstance(pat, ast.MatchMapping):
        if pat.rest:
            out.add(pat.rest)
        for p in pat.patterns:
            _collect_pattern_names(p, out)
    elif isinstance(pat, (ast.MatchSequence, ast.MatchOr)):
        for p in pat.patterns:
            _collect_pattern_names(p, out)
    elif isinstance(pat, ast.MatchClass):
        for p in pat.patterns:
            _collect_pattern_names(p, out)
        for p in pat.kwd_patterns:
            _collect_pattern_names(p, out)


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
    ):
        return True
    return False


def _collect_target_names(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _collect_target_names(elt, out)
    elif isinstance(node, ast.Starred):
        _collect_target_names(node.value, out)


def _find_undefined_names(py_file: Path) -> list[tuple[int, str]]:
    """Return sorted ``(lineno, name)`` pairs for unresolved name loads in ``py_file``."""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    future_annotations = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(a.name == "annotations" for a in stmt.names)
        for stmt in tree.body
    )

    def _bound_in_body(stmts: list[ast.stmt]) -> tuple[set[str], set[str], bool]:
        bound: set[str] = set()
        globals_decl: set[str] = set()
        has_star = False

        def _walk_stmt(s: ast.AST) -> None:
            nonlocal has_star
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(s.name)
                return
            if isinstance(s, ast.Lambda):
                return
            if isinstance(s, (ast.Import, ast.ImportFrom)):
                for a in s.names:
                    if a.name == "*":
                        has_star = True
                    else:
                        bound.add((a.asname or a.name).split(".")[0])
                return
            if isinstance(s, ast.Global):
                globals_decl.update(s.names)
                return
            if isinstance(s, ast.Nonlocal):
                globals_decl.update(s.names)
                return
            if isinstance(s, ast.Assign):
                for t in s.targets:
                    _collect_target_names(t, bound)
            elif isinstance(s, ast.AnnAssign):
                if s.target and (s.value is not None or isinstance(s.target, ast.Name)):
                    _collect_target_names(s.target, bound)
            elif isinstance(s, ast.AugAssign):
                # AugAssign loads before storing; it does not introduce a new binding.
                pass
            elif isinstance(s, (ast.For, ast.AsyncFor)):
                _collect_target_names(s.target, bound)
            elif isinstance(s, (ast.With, ast.AsyncWith)):
                for item in s.items:
                    if item.optional_vars is not None:
                        _collect_target_names(item.optional_vars, bound)
            elif isinstance(s, ast.ExceptHandler):
                # Exception alias is scoped solely to handler.body and deleted on exit.
                pass
            elif isinstance(s, ast.Match):
                for case in s.cases:
                    _collect_pattern_names(case.pattern, bound)
            elif isinstance(s, ast.NamedExpr):
                _collect_target_names(s.target, bound)
            elif isinstance(s, ast.If) and _is_type_checking_guard(s.test):
                for child in s.orelse:
                    _walk_stmt(child)
                return
            for child in ast.iter_child_nodes(s):
                if isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    # Python 3.8+ leaks walrus targets inside comprehensions to enclosing scope.
                    for sub in ast.walk(child):
                        if isinstance(sub, ast.NamedExpr):
                            _collect_target_names(sub.target, bound)
                    continue
                _walk_stmt(child)

        for st in stmts:
            _walk_stmt(st)
        return bound - globals_decl, globals_decl, has_star

    undefined: list[tuple[int, str]] = []
    module_bound, _, module_has_star = _bound_in_body(tree.body)
    if module_has_star:
        return []

    def _visit_expr(node: ast.AST | None, scopes: list[set[str]]) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                if node.id not in _BUILTIN_NAMES and not any(node.id in sc for sc in scopes):
                    undefined.append((node.lineno, node.id))
            return
        if isinstance(node, ast.Lambda):
            arg_names: set[str] = set()
            for d in node.args.defaults:
                _visit_expr(d, scopes)
            for d in node.args.kw_defaults:
                _visit_expr(d, scopes)
            for a in (
                node.args.posonlyargs
                + node.args.args
                + node.args.kwonlyargs
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            ):
                arg_names.add(a.arg)
            _visit_expr(node.body, [*scopes, arg_names])
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            cur_scopes = list(scopes)
            for gen in node.generators:
                _visit_expr(gen.iter, cur_scopes)
                t_names: set[str] = set()
                _collect_target_names(gen.target, t_names)
                cur_scopes = [*cur_scopes, t_names]
                for cond in gen.ifs:
                    walrus: set[str] = set()
                    for sub in ast.walk(cond):
                        if isinstance(sub, ast.NamedExpr):
                            _collect_target_names(sub.target, walrus)
                    if walrus:
                        cur_scopes = [*cur_scopes, walrus]
                    _visit_expr(cond, cur_scopes)
            if isinstance(node, ast.DictComp):
                _visit_expr(node.key, cur_scopes)
                _visit_expr(node.value, cur_scopes)
            else:
                _visit_expr(node.elt, cur_scopes)
            return
        for child in ast.iter_child_nodes(node):
            _visit_expr(child, scopes)

    def _visit_stmts(
        stmts: list[ast.stmt],
        scopes: list[set[str]],
        *,
        in_class: bool = False,
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
                _visit_stmts(stmt.orelse, scopes, in_class=in_class)
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _visit_expr(dec, scopes)
                for d in stmt.args.defaults:
                    _visit_expr(d, scopes)
                for d in stmt.args.kw_defaults:
                    _visit_expr(d, scopes)
                if not future_annotations:
                    for a in (
                        stmt.args.posonlyargs
                        + stmt.args.args
                        + stmt.args.kwonlyargs
                        + ([stmt.args.vararg] if stmt.args.vararg else [])
                        + ([stmt.args.kwarg] if stmt.args.kwarg else [])
                    ):
                        _visit_expr(a.annotation, scopes)
                    _visit_expr(stmt.returns, scopes)
                arg_names: set[str] = set()
                for a in (
                    stmt.args.posonlyargs
                    + stmt.args.args
                    + stmt.args.kwonlyargs
                    + ([stmt.args.vararg] if stmt.args.vararg else [])
                    + ([stmt.args.kwarg] if stmt.args.kwarg else [])
                ):
                    arg_names.add(a.arg)
                fn_bound, _, _ = _bound_in_body(stmt.body)
                # Methods inside a class do not see class-body namespace directly.
                enclosing = scopes[:-1] if in_class else scopes
                _visit_stmts(stmt.body, [*enclosing, arg_names | fn_bound], in_class=False)
                continue
            if isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _visit_expr(dec, scopes)
                for b in stmt.bases:
                    _visit_expr(b, scopes)
                for kw in stmt.keywords:
                    _visit_expr(kw.value, scopes)
                cls_bound, _, _ = _bound_in_body(stmt.body)
                _visit_stmts(stmt.body, [*scopes, cls_bound], in_class=True)
                continue
            if isinstance(stmt, ast.AugAssign):
                if isinstance(stmt.target, ast.Name):
                    if stmt.target.id not in _BUILTIN_NAMES and not any(stmt.target.id in sc for sc in scopes):
                        undefined.append((stmt.target.lineno, stmt.target.id))
                else:
                    _visit_expr(stmt.target, scopes)
                _visit_expr(stmt.value, scopes)
                continue
            if isinstance(stmt, ast.AnnAssign):
                if not future_annotations:
                    _visit_expr(stmt.annotation, scopes)
                _visit_expr(stmt.value, scopes)
                if not isinstance(stmt.target, ast.Name):
                    _visit_expr(stmt.target, scopes)
                continue
            if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
                continue
            if isinstance(stmt, ast.Try):
                _visit_stmts(stmt.body, scopes, in_class=in_class)
                for handler in stmt.handlers:
                    _visit_expr(handler.type, scopes)
                    h_scope = {handler.name} if handler.name else set()
                    _visit_stmts(handler.body, [*scopes, h_scope], in_class=in_class)
                _visit_stmts(stmt.orelse, scopes, in_class=in_class)
                _visit_stmts(stmt.finalbody, scopes, in_class=in_class)
                continue
            if isinstance(stmt, ast.If):
                _visit_expr(stmt.test, scopes)
                _visit_stmts(stmt.body, scopes, in_class=in_class)
                _visit_stmts(stmt.orelse, scopes, in_class=in_class)
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                _visit_expr(stmt.iter, scopes)
                if not isinstance(stmt.target, ast.Name):
                    _visit_expr(stmt.target, scopes)
                _visit_stmts(stmt.body, scopes, in_class=in_class)
                _visit_stmts(stmt.orelse, scopes, in_class=in_class)
                continue
            if isinstance(stmt, ast.While):
                _visit_expr(stmt.test, scopes)
                _visit_stmts(stmt.body, scopes, in_class=in_class)
                _visit_stmts(stmt.orelse, scopes, in_class=in_class)
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _visit_expr(item.context_expr, scopes)
                    if item.optional_vars is not None and not isinstance(item.optional_vars, ast.Name):
                        _visit_expr(item.optional_vars, scopes)
                _visit_stmts(stmt.body, scopes, in_class=in_class)
                continue
            if isinstance(stmt, ast.Match):
                _visit_expr(stmt.subject, scopes)

                def _visit_pattern_exprs(pat: ast.AST) -> None:
                    if isinstance(pat, ast.MatchClass):
                        _visit_expr(pat.cls, scopes)
                        for p in pat.patterns:
                            _visit_pattern_exprs(p)
                        for p in pat.kwd_patterns:
                            _visit_pattern_exprs(p)
                    elif isinstance(pat, ast.MatchValue):
                        _visit_expr(pat.value, scopes)
                    elif isinstance(pat, ast.MatchAs) and pat.pattern is not None:
                        _visit_pattern_exprs(pat.pattern)
                    elif isinstance(pat, (ast.MatchSequence, ast.MatchOr)):
                        for p in pat.patterns:
                            _visit_pattern_exprs(p)
                    elif isinstance(pat, ast.MatchMapping):
                        for k in pat.keys:
                            _visit_expr(k, scopes)
                        for p in pat.patterns:
                            _visit_pattern_exprs(p)

                for case in stmt.cases:
                    _visit_pattern_exprs(case.pattern)
                    pat_names: set[str] = set()
                    _collect_pattern_names(case.pattern, pat_names)
                    _visit_expr(case.guard, [*scopes, pat_names])
                    _visit_stmts(case.body, [*scopes, pat_names], in_class=in_class)
                continue
            _visit_expr(stmt, scopes)

    _visit_stmts(tree.body, [module_bound], in_class=False)
    return sorted(set(undefined))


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
        allowed_pure_files = PURE_SUBMODULES | {f"{m}.py" for m in PURE_CORE} | {"config.py"}
        targets: list[Path] = []
        for mod in sorted(PURE_CORE):
            p = SRC_DIR / f"{mod}.py"
            if p.exists():
                targets.append(p)
        for rel_sub in sorted(PURE_SUBMODULES):
            p = SRC_DIR / rel_sub
            if p.exists():
                targets.append(p)

        def _is_allowed_rel_target(target_base: Path) -> bool:
            for candidate in (target_base.with_suffix(".py"), target_base / "__init__.py"):
                try:
                    rel_posix = candidate.resolve().relative_to(SRC_DIR.resolve()).as_posix()
                except ValueError:
                    continue
                if rel_posix in allowed_pure_files:
                    return True
            return False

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
                elif isinstance(node, ast.ImportFrom) and node.level > 0:
                    base_dir = py_file.parent
                    for _ in range(node.level - 1):
                        base_dir = base_dir.parent
                    dots = "." * node.level
                    if node.module:
                        target_base = base_dir.joinpath(*node.module.split("."))
                        if not _is_allowed_rel_target(target_base):
                            violations.append(
                                f"{rel} (PURE) relative-imports non-pure module {dots}{node.module}"
                            )
                    else:
                        for alias in node.names:
                            if not _is_allowed_rel_target(base_dir / alias.name):
                                violations.append(
                                    f"{rel} (PURE) relative-imports non-pure module {dots}{alias.name}"
                                )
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

    def test_runtime_inject_boundary_public_entrypoint_only(self) -> None:
        """Code outside src/runtime_inject/ must import runtime_inject only, never submodules."""
        ri_dir = (SRC_DIR / "runtime_inject").resolve()
        violations: list[str] = []
        scan_roots = [SRC_DIR, ROOT / "bin", ROOT / "scripts"]
        for root in scan_roots:
            for py_file in sorted(root.rglob("*.py")):
                if ri_dir in py_file.resolve().parents:
                    continue
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.level == 0:
                        mod = node.module or ""
                        if mod.startswith("runtime_inject."):
                            violations.append(
                                f"{py_file.relative_to(ROOT)}:{node.lineno} imports {mod}"
                            )
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name.startswith("runtime_inject."):
                                violations.append(
                                    f"{py_file.relative_to(ROOT)}:{node.lineno} imports {alias.name}"
                                )
        self.assertEqual(
            violations,
            [],
            "runtime_inject internal submodule imports from outside:\n" + "\n".join(violations),
        )

    def test_downstream_has_no_source_branches(self) -> None:
        downstream = ("card_gen", "index", "context", "midlayer", "search", "runtime_inject")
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

    def test_no_undefined_names_in_src(self) -> None:
        hits: list[str] = []
        for py_file in sorted(SRC_DIR.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            for lineno, name in _find_undefined_names(py_file):
                rel = py_file.relative_to(ROOT)
                hits.append(f"{rel}:{lineno}: undefined name {name!r}")
        self.assertEqual(
            hits,
            [],
            "Undefined names detected in src/:\n" + "\n".join(hits),
        )

    def test_public_repo_boundary(self) -> None:
        if not (ROOT / ".git").exists():
            self.skipTest("not a git checkout")

        proc = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = sorted({line for line in proc.stdout.splitlines() if line.strip()})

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

        # Whole-repo secret and machine-local absolute path scan.
        secret_pattern = re.compile(
            r"(\bsk-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{35}|AKIA[0-9A-Z]{16}"
            r"|gh[opusr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]+"
            r"|xox[baprs]-[A-Za-z0-9-]+"
            r"|BEGIN (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY)"
        )
        local_path_pattern = re.compile(r"(/Users/|/home/|/Volumes/)")
        secret_hits: list[str] = []
        path_hits: list[str] = []
        for rel_path in tracked:
            if rel_path.endswith(".DS_Store"):
                continue
            full_path = ROOT / rel_path
            if not full_path.is_file():
                continue
            try:
                raw = full_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="ignore")
            for m in secret_pattern.finditer(text):
                line_no = text[: m.start()].count("\n") + 1
                secret_hits.append(f"{rel_path}:{line_no}: secret-like token")
            if not rel_path.startswith("tests/"):
                for m in local_path_pattern.finditer(text):
                    line_no = text[: m.start()].count("\n") + 1
                    path_hits.append(f"{rel_path}:{line_no}: {m.group(0)}")

        self.assertEqual(
            secret_hits,
            [],
            "Secret-like strings detected in tracked public files:\n"
            + "\n".join(secret_hits),
        )
        self.assertEqual(
            path_hits,
            [],
            "Machine-local absolute paths leaked into tracked public files:\n"
            + "\n".join(path_hits),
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
        name_prefixes = (
            "src/",
            "docs/",
            "prompts/",
            "scripts/",
            "bin/",
            ".github/",
            "skills/",
            "DESIGN-HISTORY/",
            "migrations/",
        )
        name_exact = {
            "AGENTS.md",
            "README.md",
            "README.zh-CN.md",
            "ARCHITECTURE.md",
            "schema.md",
            "config/schema.sql",
            ".env.example",
            ".gitignore",
        }
        name_hits: list[str] = []
        for rel_path in tracked:
            is_checked = (
                rel_path in name_exact
                or rel_path.startswith(name_prefixes)
                or (rel_path.startswith("config/") and rel_path.endswith(".example.json"))
            )
            if not is_checked or rel_path.endswith(".DS_Store"):
                continue
            full_path = ROOT / rel_path
            if not full_path.is_file():
                continue
            try:
                raw = full_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="ignore")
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
