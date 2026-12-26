from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

VALID_ENGINEERING_TRACKS: tuple[str, ...] = (
    "cognitive_intelligence",
    "new_instruments",
    "iq_gauntlet",
    "synaptogenesis",
    "feature",
    "wiring_polish",
    "monolith_split",
)

MONOLITH_WARN_LOC: int = 2000
MONOLITH_CRITICAL_LOC: int = 3500

_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".pytest_cache", ".rsi_worktrees", "data"}
)

_COGNITIVE_INTEL_RE = re.compile(
    r"\b(?:compute[\s-]?escalat|entropy[\s-]?gated|test[\s-]?time\s+compute|failure[\s-]?autopsy|"
    r"mdl[\s-]?prun|memory[\s-]?consolidat|stale[\s-]?fact|supersed|claim[\s-]?(?:verif|falsif)|"
    r"executable\s+synthesis|anti[\s-]?echo|belief\s+updat|value[\s-]?of[\s-]?information)\b",
    re.IGNORECASE,
)
_NEW_INSTRUMENTS_RE = re.compile(
    r"\b(?:code[\s-]?graph|call[\s-]?graph|blast[\s-]?radius|co[\s-]?change|belief[\s-]?graph|"
    r"hypothesis\s+ledger|lab[\s-]?bench|venv[\s-]?introspect|semantic[\s-]?clipboard|"
    r"git[\s-]?velocity|edit[\s-]?thrash|dev[\s-]?log[\s-]?tailer|traceback\s+tailer|"
    r"uia[\s-]?tree|uia\s+semantic)\b",
    re.IGNORECASE,
)
_SYNAPTOGENESIS_RE = re.compile(
    r"\b(?:synapse|synaptogenesis|organ[\s-]?fusion|cross[\s-]?organ|bridge\s+\w+\s+(?:and|with|to))\b",
    re.IGNORECASE,
)
_IQ_GAUNTLET_RE = re.compile(
    r"\b(?:gauntlet|red[\s-]?queen|iq\s+probe|capability\s+frontier)\b",
    re.IGNORECASE,
)
_MONOLITH_SPLIT_RE = re.compile(
    r"\b(?:split|extract|modulariz|decompose|refactor|de-?bloat|consolidat|deduplicat|sub-?module|sub-?component|cleanup)\b",
    re.IGNORECASE,
)
_WIRING_POLISH_RE = re.compile(
    r"\b(?:wire|hook\s*up|connect|integrat|orphan|island|collision|conflict|shortcut|fix|polish|harden|unify)\b",
    re.IGNORECASE,
)

# Match global keydown shortcut handlers like (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k"
_SHORTCUT_BLOCK_RE = re.compile(
    r"(?:ctrlKey|metaKey|altKey)[^\n;]{0,120}(?:key(?:\.toLowerCase\(\))?\s*===\s*['\"]([a-z0-9])['\"]|code\s*===\s*['\"]Key([A-Z])['\"])",
    re.IGNORECASE,
)
_ROUTE_DECL_RE = re.compile(
    r'Route\(\s*["\']([^"\']+)["\']\s*,[^)\n]{0,160}?(?:methods\s*=\s*\[([^\]]+)\])?',
    re.MULTILINE,
)
_TS_EXPORT_DECL_RE = re.compile(
    r"^\s*export\s+(?:async\s+)?(?:function|const|class)\s+([A-Z][A-Za-z0-9_]{2,}|[a-z][A-Za-z0-9_]{4,})\b",
    re.MULTILINE,
)

_IGNORED_PY_SYMBOLS: frozenset[str] = frozenset(
    {
        "main",
        "setup",
        "register",
        "teardown",
        "start",
        "stop",
        "run",
        "close",
        "to_dict",
        "from_dict",
        "from_mapping",
        "get_status",
        "initialize",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iter_prod_source_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Return `(rel_posix, abs_path)` for all production Python & TS/TSX source files."""
    out: list[tuple[str, Path]] = []
    root_specs: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("core", (".py",)),
        ("plugins", (".py",)),
        ("ui", (".py",)),
        ("web/src", (".ts", ".tsx")),
    )
    main_py = repo_root / "main.py"
    if main_py.is_file():
        out.append(("main.py", main_py))

    for rel_base, exts in root_specs:
        base = repo_root / rel_base
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel_path = p.relative_to(repo_root)
            if any(part in _SKIP_DIRS for part in rel_path.parts):
                continue
            if p.suffix.lower() not in exts:
                continue
            rel = rel_path.as_posix()
            if rel.endswith(".d.ts") or "/test" in rel.lower() or rel.lower().endswith(".test.ts") or rel.lower().endswith(".test.tsx"):
                continue
            out.append((rel, p))
    return out


def _is_const_false(expr: ast.expr) -> bool:
    return isinstance(expr, ast.Constant) and not bool(expr.value)


def _is_const_true(expr: ast.expr) -> bool:
    return isinstance(expr, ast.Constant) and bool(expr.value)


def _collect_live_python_refs(node: ast.AST, refs: Counter[str]) -> None:
    if isinstance(node, ast.If):
        _collect_live_python_refs(node.test, refs)
        if _is_const_false(node.test):
            for child in node.orelse:
                _collect_live_python_refs(child, refs)
        elif _is_const_true(node.test):
            for child in node.body:
                _collect_live_python_refs(child, refs)
        else:
            for child in node.body:
                _collect_live_python_refs(child, refs)
            for child in node.orelse:
                _collect_live_python_refs(child, refs)
        return
    if isinstance(node, ast.Name):
        refs[node.id] += 1
    elif isinstance(node, ast.Attribute):
        refs[node.attr] += 1
    for child in ast.iter_child_nodes(node):
        _collect_live_python_refs(child, refs)


def extract_python_public_definitions_and_refs(src: str) -> tuple[list[dict[str, Any]], Counter[str]]:
    """Parse `src` ONCE via AST and return `(public_defs, reference_counts)` (100x faster than re-parsing per symbol)."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return [], Counter()
    defs: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_") and node.name not in _IGNORED_PY_SYMBOLS:
                defs.append(
                    {
                        "name": node.name,
                        "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                        "line": int(getattr(node, "lineno", 1)),
                    }
                )
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not child.name.startswith("_") and child.name not in _IGNORED_PY_SYMBOLS:
                            defs.append(
                                {
                                    "name": child.name,
                                    "kind": "method",
                                    "owner": node.name,
                                    "line": int(getattr(child, "lineno", 1)),
                                }
                            )
    refs: Counter[str] = Counter()
    _collect_live_python_refs(tree, refs)
    return defs, refs


def extract_python_public_definitions(src: str) -> list[dict[str, Any]]:
    """Return top-level and class-method public definitions with line numbers via AST."""
    defs, _ = extract_python_public_definitions_and_refs(src)
    return defs


def count_python_ast_references(src: str, symbol_name: str) -> int:
    """Count AST references (`Name` or `Attribute`) to `symbol_name` in `src`."""
    _, refs = extract_python_public_definitions_and_refs(src)
    return int(refs.get(symbol_name, 0))


def extract_ts_exported_symbols(src: str) -> list[dict[str, Any]]:
    """Extract exported TS/TSX functions, classes, and React components."""
    out: list[dict[str, Any]] = []
    for m in _TS_EXPORT_DECL_RE.finditer(src):
        name = m.group(1)
        if not name or name.startswith("_"):
            continue
        line_no = src.count("\n", 0, m.start()) + 1
        out.append({"name": name, "kind": "ts_export", "line": line_no})
    return out


def extract_global_shortcuts(rel_path: str, src: str) -> list[dict[str, Any]]:
    """Detect global `window.addEventListener('keydown', ...)` Ctrl/Meta/Alt shortcuts in a TS/TSX file."""
    if "keydown" not in src or "addEventListener" not in src:
        return []
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in _SHORTCUT_BLOCK_RE.finditer(src):
        snippet = m.group(0)
        key = (m.group(1) or m.group(2) or "").lower()
        if not key:
            continue
        mod = "Alt" if ("altKey" in snippet and "ctrlKey" not in snippet and "metaKey" not in snippet) else "Ctrl"
        combo = f"{mod}+{key.upper()}"
        if combo in seen:
            continue
        seen.add(combo)
        line_no = src.count("\n", 0, m.start()) + 1
        found.append({"combo": combo, "file": rel_path, "line": line_no})
    return found


def extract_starlette_routes(rel_path: str, src: str) -> list[dict[str, Any]]:
    """Extract Starlette `Route(...)` path + HTTP method registrations from Python source."""
    if "Route(" not in src:
        return []
    out: list[dict[str, Any]] = []
    for m in _ROUTE_DECL_RE.finditer(src):
        path = m.group(1).strip()
        raw_methods = m.group(2) or '"GET"'
        methods = [x.strip().strip("'\"").upper() for x in raw_methods.split(",") if x.strip().strip("'\"")]
        if not methods:
            methods = ["GET"]
        line_no = src.count("\n", 0, m.start()) + 1
        for meth in methods:
            out.append({"method": meth, "path": path, "file": rel_path, "line": line_no})
    return out


def scan_codebase_health(
    repo_root: Path,
    *,
    max_monoliths: int = 18,
    max_islands: int = 20,
) -> dict[str, Any]:
    """Deterministically scan the repository for monolith bloat, zero-caller island symbols, and collisions."""
    root = Path(repo_root).resolve()
    files = _iter_prod_source_files(root)

    file_texts: dict[str, str] = {}
    file_locs: dict[str, int] = {}
    monoliths: list[dict[str, Any]] = []
    shortcuts_by_combo: dict[str, list[dict[str, Any]]] = {}
    routes_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for rel, path in files:
        try:
            txt = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        file_texts[rel] = txt
        loc = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
        file_locs[rel] = loc
        if loc >= MONOLITH_WARN_LOC:
            monoliths.append(
                {
                    "path": rel,
                    "loc": loc,
                    "severity": "critical" if loc >= MONOLITH_CRITICAL_LOC else "warn",
                    "domain": "frontend" if rel.startswith("web/src/") else "backend",
                }
            )
        if rel.startswith("web/src/"):
            for sc in extract_global_shortcuts(rel, txt):
                shortcuts_by_combo.setdefault(sc["combo"], []).append(sc)
        elif rel.endswith(".py"):
            for rt in extract_starlette_routes(rel, txt):
                routes_by_key.setdefault((rt["method"], rt["path"]), []).append(rt)

    monoliths.sort(key=lambda x: (-int(x["loc"]), str(x["path"])))

    # Shortcut collisions: same global combo registered in 2+ distinct files
    shortcut_collisions: list[dict[str, Any]] = []
    for combo, entries in sorted(shortcuts_by_combo.items()):
        distinct_files = sorted({e["file"] for e in entries})
        if len(distinct_files) >= 2:
            shortcut_collisions.append({"combo": combo, "files": distinct_files, "entries": entries})

    # Route collisions: same (method, path) registered more than once
    route_collisions: list[dict[str, Any]] = []
    for (meth, rpath), entries in sorted(routes_by_key.items()):
        if len(entries) >= 2:
            route_collisions.append(
                {
                    "method": meth,
                    "path": rpath,
                    "count": len(entries),
                    "files": sorted({e["file"] for e in entries}),
                }
            )

    # Island-code detector on top hotspot files (fast, high-signal, zero false alarms on private helpers)
    # Build combined corpus index by scanning word tokens once across all production files
    token_file_presence: dict[str, set[str]] = {}
    token_re = re.compile(r"\b[A-Za-z][A-Za-z0-9_]{3,}\b")
    for rel, txt in file_texts.items():
        for tok in set(token_re.findall(txt)):
            token_file_presence.setdefault(tok, set()).add(rel)

    island_candidates: list[dict[str, Any]] = []
    # Prioritize checking the largest files and recently active core/web owners first
    priority_scan_order = sorted(file_locs.keys(), key=lambda r: -file_locs[r])[:45]
    for rel in priority_scan_order:
        if len(island_candidates) >= max_islands:
            break
        txt = file_texts[rel]
        if rel.endswith(".py"):
            py_defs, py_refs = extract_python_public_definitions_and_refs(txt)
            for d in py_defs:
                name = d["name"]
                if len(name) < 6:
                    continue
                other_files = token_file_presence.get(name, set()) - {rel}
                if other_files:
                    continue
                if py_refs.get(name, 0) == 0:
                    island_candidates.append(
                        {
                            "symbol": name,
                            "kind": d["kind"],
                            "file": rel,
                            "line": d["line"],
                            "reason": "zero_production_callers",
                        }
                    )
                    if len(island_candidates) >= max_islands:
                        break
        elif rel.startswith("web/src/") and rel.endswith(".tsx"):
            for d in extract_ts_exported_symbols(txt):
                name = d["name"]
                if len(name) < 6:
                    continue
                other_files = token_file_presence.get(name, set()) - {rel}
                if other_files:
                    continue
                # Count non-declaration occurrences inside same file
                occ = len(re.findall(rf"\b{re.escape(name)}\b", txt))
                if occ <= 1:
                    island_candidates.append(
                        {
                            "symbol": name,
                            "kind": d["kind"],
                            "file": rel,
                            "line": d["line"],
                            "reason": "zero_production_imports",
                        }
                    )
                    if len(island_candidates) >= max_islands:
                        break

    total_files = len(file_locs)
    total_loc = sum(file_locs.values())
    critical_count = sum(1 for m in monoliths if m["severity"] == "critical")
    health_score = max(
        20,
        min(
            100,
            100
            - critical_count * 7
            - max(0, len(monoliths) - critical_count) * 3
            - len(shortcut_collisions) * 6
            - len(route_collisions) * 5
            - min(15, len(island_candidates)),
        ),
    )

    return {
        "scanned_at": _utc_now_iso(),
        "health_score": health_score,
        "total_prod_files": total_files,
        "total_prod_loc": total_loc,
        "monolith_threshold_loc": MONOLITH_WARN_LOC,
        "monoliths": monoliths[:max_monoliths],
        "monolith_count": len(monoliths),
        "critical_monolith_count": critical_count,
        "island_candidates": island_candidates[:max_islands],
        "island_count": len(island_candidates),
        "shortcut_collisions": shortcut_collisions,
        "route_collisions": route_collisions,
    }


def classify_engineering_track(
    *,
    title: str = "",
    problem_statement: str = "",
    proposed_architecture: str = "",
    files_in_scope: Sequence[str] = (),
    explicit_track: str = "",
) -> str:
    """Classify a blueprint or backlog item into one of Athena's engineering genome tracks."""
    clean = str(explicit_track or "").strip().lower().replace("-", "_")
    if clean in VALID_ENGINEERING_TRACKS:
        return clean
    if clean in ("cognition", "intelligence", "cognitive", "reasoning_loop"):
        return "cognitive_intelligence"
    if clean in ("instrument", "instruments", "sense", "senses", "substrate", "new_sense"):
        return "new_instruments"
    if clean in ("organ_fusion", "synapse", "cross_organ"):
        return "synaptogenesis"
    if clean in ("red_queen", "gauntlet", "iq_probe"):
        return "iq_gauntlet"
    if clean in ("refactor", "split", "modularize", "cleanup"):
        return "monolith_split"
    if clean in ("wiring", "polish", "integration", "bugfix", "fix"):
        return "wiring_polish"
    blob = f"{title} {problem_statement} {proposed_architecture}"
    norm_files = [str(f).replace("\\", "/").lower() for f in files_in_scope]
    if _COGNITIVE_INTEL_RE.search(title) or any("core/cognition/" in f for f in norm_files):
        return "cognitive_intelligence"
    if _NEW_INSTRUMENTS_RE.search(title) or any(
        any(tok in f for tok in ("core/tools/code_graph.py", "core/tools/lab_bench.py", "core/tools/venv_introspector.py", "core/belief_graph.py", "plugins/senses/semantic_clipboard.py", "plugins/senses/git_velocity_sense.py", "plugins/senses/dev_log_tailer.py", "plugins/senses/win32_uia_tree.py"))
        for f in norm_files
    ):
        return "new_instruments"
    if _SYNAPTOGENESIS_RE.search(title) or any("core/synapses/" in f for f in norm_files):
        return "synaptogenesis"
    if _IQ_GAUNTLET_RE.search(title):
        return "iq_gauntlet"
    if _MONOLITH_SPLIT_RE.search(title) or "monolith" in title.lower():
        return "monolith_split"
    if _WIRING_POLISH_RE.search(title) or ("wire" in blob.lower() and "orphan" in blob.lower()):
        return "wiring_polish"
    return "feature"


_TRIVIAL_ECHO_CALLS: frozenset[str] = frozenset(
    {
        "str",
        "int",
        "float",
        "bool",
        "dict",
        "list",
        "tuple",
        "set",
        "len",
        "get",
        "strip",
        "lstrip",
        "rstrip",
        "lower",
        "upper",
        "title",
        "replace",
        "copy",
    }
)
_SUBSTANTIVE_CONTROL_NODES: tuple[type[ast.AST], ...] = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.Match,
    ast.ListComp,
    ast.DictComp,
    ast.SetComp,
    ast.GeneratorExp,
)


def _call_target_name(call: ast.Call) -> str:
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return ""


def _reconstruct_template_expr(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.JoinedStr):
        parts: list[str] = []
        for val in expr.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue):
                parts.append("None")
        return "".join(parts)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        left = _reconstruct_template_expr(expr.left)
        right = _reconstruct_template_expr(expr.right)
        if left is not None and right is not None:
            return left + right
    return None


def _is_body_substantive(body: Sequence[ast.stmt]) -> tuple[bool, str]:
    stmts = [
        s for s in body
        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))
    ]
    if not stmts:
        return False, "empty_or_docstring_only"
    if all(isinstance(s, ast.Pass) for s in stmts):
        return False, "pass_only"
    if all(isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis for s in stmts):
        return False, "ellipsis_only"
    if len(stmts) == 1 and isinstance(stmts[0], ast.Raise):
        return False, "raise_only"

    has_control_or_comp = False
    non_trivial_calls = 0
    for stmt in stmts:
        for node in ast.walk(stmt):
            if isinstance(node, _SUBSTANTIVE_CONTROL_NODES):
                has_control_or_comp = True
            elif isinstance(node, ast.Call):
                cname = _call_target_name(node)
                if cname and cname not in _TRIVIAL_ECHO_CALLS:
                    non_trivial_calls += 1
    if has_control_or_comp or non_trivial_calls > 0:
        return True, "ok"
    return False, "static_echo_or_literal_return"


def analyze_run_function_substantiveness(code_src: str) -> tuple[bool, str]:
    """Return `(True, 'ok')` if `def run(...)` executes real logic, or `(False, reason)` if it is an echo stub."""
    try:
        tree = ast.parse(code_src)
    except SyntaxError:
        return True, "unparseable_template"
    run_fns = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "run"
    ]
    if not run_fns:
        return True, "no_run_fn"
    for fn in run_fns:
        ok, reason = _is_body_substantive(fn.body)
        if not ok:
            return False, reason
    return True, "ok"


def detect_echo_only_templates_in_source(src: str) -> list[str]:
    """Detect embedded Python codegen templates (including f-strings) whose `def run(...)` is a static echo stub."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    hits: list[str] = []

    def _visit(node: ast.AST, scope: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            cur_scope = node.name
        else:
            cur_scope = scope
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            txt = _reconstruct_template_expr(node)
            if txt and "def run(" in txt:
                ok, reason = analyze_run_function_substantiveness(txt)
                if not ok:
                    label = f"{cur_scope}:run({reason})"
                    if label not in hits:
                        hits.append(label)
                return
        for child in ast.iter_child_nodes(node):
            _visit(child, cur_scope)

    _visit(tree, "<module>")
    return hits


def _contains_substantive_codegen_template(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            txt = _reconstruct_template_expr(child)
            if txt and "def run(" in txt:
                ok, _reason = analyze_run_function_substantiveness(txt)
                if ok:
                    return True
    return False


def detect_hollow_stub_module(src: str) -> list[str]:
    """Return stub public function names when a new module has >=1 public function and zero substantive bodies."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    pub_fns: list[tuple[str, bool, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            ok, reason = _is_body_substantive(node.body)
            if not ok and _contains_substantive_codegen_template(node):
                ok, reason = True, "ok"
            pub_fns.append((node.name, ok, reason))
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            for child in node.body:
                if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if child.name.startswith("_"):
                    continue
                is_prop = any(isinstance(d, ast.Name) and d.id == "property" for d in child.decorator_list)
                if is_prop:
                    continue
                ok, reason = _is_body_substantive(child.body)
                if not ok and _contains_substantive_codegen_template(child):
                    ok, reason = True, "ok"
                pub_fns.append((f"{node.name}.{child.name}", ok, reason))
    if not pub_fns:
        return []
    if any(ok for _name, ok, _reason in pub_fns):
        return []
    return [f"{name}({reason})" for name, _ok, reason in pub_fns]


def compute_track_quotas(
    active_items: Sequence[Mapping[str, Any]],
    *,
    slots_to_fill: int,
    weights: Mapping[str, float] | None = None,
) -> dict[str, int]:
    """Compute desired counts per track (legacy 50/25/25 when `weights=None`, or custom genome keys when provided)."""
    if weights is None:
        keys: tuple[str, ...] = ("feature", "wiring_polish", "monolith_split")
        raw_w = {"feature": 0.50, "wiring_polish": 0.25, "monolith_split": 0.25}
    else:
        keys = tuple(k for k in VALID_ENGINEERING_TRACKS if float(weights.get(k, 0.0) or 0.0) > 0.0)
        if not keys:
            keys = ("feature", "wiring_polish", "monolith_split")
            raw_w = {"feature": 0.50, "wiring_polish": 0.25, "monolith_split": 0.25}
        else:
            raw_w = {k: float(weights.get(k, 0.0) or 0.0) for k in keys}

    if slots_to_fill <= 0:
        return {k: 0 for k in keys}
    w_sum = sum(max(0.0, v) for v in raw_w.values()) or 1.0
    w = {k: max(0.0, raw_w[k]) / w_sum for k in keys}

    counts: dict[str, int] = {k: 0 for k in keys}
    for it in active_items:
        ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
        bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
        tr = classify_engineering_track(
            title=str(it.get("title") or ""),
            problem_statement=str(it.get("problem_statement") or ""),
            proposed_architecture=str(bp.get("proposed_architecture") or ""),
            files_in_scope=it.get("suggested_files") or (),
            explicit_track=str(ev.get("track") or bp.get("track") or ""),
        )
        if tr in counts:
            counts[tr] += 1

    final_total = len(active_items) + slots_to_fill
    deficits: dict[str, float] = {k: (final_total * w[k]) - counts[k] for k in keys}
    alloc: dict[str, int] = {k: 0 for k in keys}
    for _ in range(slots_to_fill):
        best = max(keys, key=lambda k: (round(deficits[k], 6), 1 if k != "feature" else 0))
        alloc[best] += 1
        deficits[best] -= 1.0
    return alloc
