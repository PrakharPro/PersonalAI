from __future__ import annotations

import ast
from collections import OrderedDict, defaultdict
from pathlib import Path
import re
from typing import Any, Final

from core.tools.code_graph import _extract_file_ast, _module_name

_PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parent.parent.parent
_MAX_FILE_BYTES: Final[int] = 512 * 1024
_MAX_FILES: Final[int] = 6
_MAX_CACHE_ENTRIES: Final[int] = 64
_MAX_DEPTH_VISITS: Final[int] = 4096

_FENCED_BLOCK_RE = re.compile(r"```(?:python|py)?[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)
_PY_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])((?:\.{0,2}[/\\])?[A-Za-z0-9_./\\-]+\.py)(?![A-Za-z0-9_])")
_DOTTED_MOD_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)(?![A-Za-z0-9_])"
)
_PY_DEF_RE = re.compile(
    r"(?m)^\s*(?:(?:async\s+)?def\s+\w+\s*\(|class\s+\w+\s*[\(:]|"
    r"from\s+[A-Za-z_][\w.]*\s+import\s+|import\s+[A-Za-z_][\w.]*)"
)
_CONTROL_NODES = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try,
    ast.With, ast.AsyncWith, ast.ExceptHandler, ast.BoolOp, ast.IfExp, ast.comprehension,
)

_UNIT_CACHE: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()


def _empty_result() -> dict[str, Any]:
    return {
        "analyzed": False, "mode": "none", "file_count": 0, "function_count": 0,
        "class_count": 0, "call_edge_count": 0, "resolved_edge_count": 0,
        "max_call_depth": 0, "cycle_count": 0, "max_fan_out": 0, "max_fan_in": 0,
        "branch_count": 0, "complexity_score": 0.0, "should_escalate": False,
        "recommended_gear": "reflex",
    }


def _dotted_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return ".".join(parts)
    return ""


def _resolve_module_path(mod_name: str, root: Path) -> tuple[Path, str] | None:
    rel_base = mod_name.strip().replace(".", "/")
    if not rel_base:
        return None
    for suffix in (".py", "/__init__.py"):
        candidate = (root / f"{rel_base}{suffix}").resolve()
        try:
            rel_posix = candidate.relative_to(root).as_posix()
        except ValueError:
            continue
        if candidate.is_file():
            return candidate, rel_posix
    return None


def has_code_context(source: str, *, repo_root: Path | None = None) -> bool:
    """Return True only when `source` contains Python code, fenced blocks, or workspace module refs."""
    text = str(source or "").strip()
    if not text:
        return False
    if _FENCED_BLOCK_RE.search(text) or _PY_DEF_RE.search(text) or _PY_PATH_RE.search(text):
        return True
    root = (Path(repo_root) if repo_root is not None else _PROJECT_ROOT).resolve()
    for match in _DOTTED_MOD_RE.finditer(text):
        if _resolve_module_path(match.group(1), root) is not None:
            return True
    return False


def _extract_snippet_unit(tree: ast.AST, unit_name: str) -> dict[str, Any]:
    defs: list[tuple[str, str]] = []
    imports: dict[str, tuple[str, str]] = {}
    calls: list[tuple[str, str]] = []
    function_count = class_count = 0
    branch_count = sum(1 for node in ast.walk(tree) if isinstance(node, _CONTROL_NODES))

    def _collect_calls(stmts: list[ast.stmt], caller_qual: str, cls_name: str = "") -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)): continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call) and (raw := _dotted_name(node.func)):
                    if cls_name and raw.startswith(("self.", "cls.")): raw = f"{cls_name}.{raw.split('.', 1)[1]}"
                    calls.append((caller_qual, raw))

    def _visit_fn(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str, cls_name: str) -> None:
        nonlocal function_count
        function_count += 1
        qname = f"{owner}.{node.name}" if owner else node.name
        defs.append((qname, node.name))
        _collect_calls(node.body, qname, cls_name)
        for sub in node.body:
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)): _visit_fn(sub, qname, cls_name)

    def _visit_body(stmts: list[ast.stmt], cls_name: str = "") -> None:
        nonlocal class_count
        owner = f"{unit_name}.{cls_name}" if (cls_name and unit_name) else (cls_name or unit_name)
        for node in stmts:
            if isinstance(node, ast.Import):
                for a in node.names: imports[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], "")
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                for a in node.names:
                    if a.name != "*": imports[a.asname or a.name] = (base, a.name)
            elif isinstance(node, ast.ClassDef):
                class_count += 1
                defs.append((f"{owner}.{node.name}" if owner else node.name, node.name))
                _visit_body(node.body, f"{cls_name}.{node.name}" if cls_name else node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)): _visit_fn(node, owner, cls_name)
        if not cls_name: _collect_calls(stmts, f"{unit_name}.<module>" if unit_name else "<module>")

    _visit_body(getattr(tree, "body", []))
    return {"unit": unit_name, "defs": defs, "imports": imports, "calls": calls, "function_count": function_count, "class_count": class_count, "branch_count": branch_count, "imported_modules": set()}


def _parse_code_snippet(snippet: str, unit_name: str) -> dict[str, Any] | None:
    try:
        tree = ast.parse(snippet, filename=unit_name)
    except (SyntaxError, ValueError):
        return None
    unit = _extract_snippet_unit(tree, unit_name)
    return unit if (unit["defs"] or unit["calls"]) else None


def _parse_workspace_file(path: Path, rel_posix: str) -> dict[str, Any] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size > _MAX_FILE_BYTES:
        return None
    key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    if (cached := _UNIT_CACHE.get(key)) is not None:
        _UNIT_CACHE.move_to_end(key)
        return cached
    mod = _module_name(rel_posix)
    raw_defs, raw_imports, raw_calls = _extract_file_ast(path, rel_posix, mod)
    if not raw_defs and not raw_calls:
        return None
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel_posix)
        branch_count = sum(1 for node in ast.walk(tree) if isinstance(node, _CONTROL_NODES))
    except (OSError, SyntaxError, ValueError):
        branch_count = 0
    imports: dict[str, tuple[str, str]] = {}
    imported_modules: set[str] = set()
    for _, alias, t_mod, t_name in raw_imports:
        imports[alias] = (t_mod, t_name)
        if t_mod:
            imported_modules.add(t_mod)
            if t_name:
                imported_modules.add(f"{t_mod}.{t_name}")
    unit = {
        "unit": mod,
        "defs": [(d[3], d[2]) for d in raw_defs],
        "imports": imports,
        "calls": [(c[1], c[2]) for c in raw_calls],
        "function_count": sum(1 for d in raw_defs if d[4] in ("function", "method", "nested")),
        "class_count": sum(1 for d in raw_defs if d[4] == "class"),
        "branch_count": branch_count,
        "imported_modules": imported_modules,
    }
    _UNIT_CACHE[key] = unit
    _UNIT_CACHE.move_to_end(key)
    while len(_UNIT_CACHE) > _MAX_CACHE_ENTRIES:
        _UNIT_CACHE.popitem(last=False)
    return unit


def _collect_referenced_files(text: str, repo_root: Path) -> list[dict[str, Any]]:
    root = repo_root.resolve()
    units: list[dict[str, Any]] = []
    seen: set[Path] = set()

    def _add_file(candidate: Path, rel_posix: str) -> None:
        if len(units) >= _MAX_FILES or candidate in seen: return
        seen.add(candidate)
        if (unit := _parse_workspace_file(candidate, rel_posix)) is not None: units.append(unit)

    for match in _PY_PATH_RE.finditer(text):
        if len(units) >= _MAX_FILES: break
        candidate = (root / match.group(1).replace("\\", "/")).resolve()
        try:
            rel_posix = candidate.relative_to(root).as_posix()
        except ValueError:
            continue
        if candidate.is_file(): _add_file(candidate, rel_posix)

    for match in _DOTTED_MOD_RE.finditer(text):
        if len(units) >= _MAX_FILES: break
        if (resolved := _resolve_module_path(match.group(1), root)) is not None: _add_file(*resolved)

    for seed in list(units):
        if len(units) >= _MAX_FILES: break
        for imp_mod in sorted(seed.get("imported_modules") or ()):
            if len(units) >= _MAX_FILES: break
            if (resolved := _resolve_module_path(imp_mod, root)) is not None: _add_file(*resolved)
    return units


def _compute_call_depth_and_cycles(adj: dict[str, set[str]]) -> tuple[int, int]:
    nodes = sorted(adj.keys())
    if not nodes:
        return 0, 0
    max_depth = 0
    cycle_edges: set[tuple[str, str]] = set()
    memo: dict[str, int] = {}
    visits = 0

    def _dfs(node: str, path: set[str]) -> int:
        nonlocal visits
        if node in memo:
            return memo[node]
        best = 0
        for nxt in sorted(adj.get(node, ())):
            visits += 1
            if visits > _MAX_DEPTH_VISITS:
                break
            if nxt in path:
                cycle_edges.add((node, nxt))
                continue
            path.add(nxt)
            depth = 1 + _dfs(nxt, path)
            path.remove(nxt)
            if depth > best:
                best = depth
        if node not in path or not cycle_edges:
            memo[node] = best
        return best

    for start in nodes:
        if visits > _MAX_DEPTH_VISITS:
            break
        if (d := _dfs(start, {start})) > max_depth:
            max_depth = d
    return max_depth, len(cycle_edges)


def _score_units(units: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    by_qual: dict[str, str] = {}
    by_unit: dict[tuple[str, str], str] = {}
    by_name: dict[str, list[str]] = defaultdict(list)

    for u in units:
        uname = u["unit"]
        for qn, short in u["defs"]:
            by_qual[qn] = uname
            rel_q = qn[len(uname) + 1 :] if uname and qn.startswith(uname + ".") else qn
            by_unit[(uname, rel_q)] = qn
            by_unit.setdefault((uname, short), qn)
            by_name[short].append(qn)
    unique_name = {name: vals[0] for name, vals in by_name.items() if len(vals) == 1}

    adj: dict[str, set[str]] = defaultdict(set)
    in_deg: dict[str, int] = defaultdict(int)
    call_edge_count = 0
    resolved_edges: set[tuple[str, str]] = set()

    for u in units:
        uname, imps = u["unit"], u["imports"]
        for caller, raw in u["calls"]:
            call_edge_count += 1
            target: str | None = by_unit.get((uname, raw))
            if target is None:
                head, _, tail = raw.partition(".")
                if head in imps:
                    t_mod, t_name = imps[head]
                    base = f"{t_mod}.{t_name}" if (t_mod and t_name) else (t_mod or t_name)
                    cand = f"{base}.{tail}" if (tail and base) else (base or tail)
                    target = cand if cand in by_qual else None
                if target is None and raw in by_qual:
                    target = raw
                if target is None and not tail and raw in unique_name:
                    target = unique_name[raw]
            if target is not None:
                resolved_edges.add((caller, target))
                if target not in adj[caller]:
                    adj[caller].add(target)
                    in_deg[target] += 1

    max_call_depth, cycle_count = _compute_call_depth_and_cycles(adj)
    max_fan_out = max((len(v) for v in adj.values()), default=0)
    max_fan_in = max(in_deg.values(), default=0)
    file_count = len(units)
    function_count = sum(u["function_count"] for u in units)
    class_count = sum(u["class_count"] for u in units)
    branch_count = sum(u["branch_count"] for u in units)
    resolved_edge_count = len(resolved_edges)

    depth_score = min(0.45, max_call_depth * 0.11)
    structure_score = min(0.20, function_count * 0.025 + class_count * 0.04)
    coupling_score = min(0.20, resolved_edge_count * 0.025 + max(0, file_count - 1) * 0.08 + max_fan_out * 0.015)
    control_score = min(0.15, branch_count * 0.015 + cycle_count * 0.06)
    complexity_score = round(min(1.0, depth_score + structure_score + coupling_score + control_score), 4)

    if max_call_depth >= 4 or complexity_score >= 0.72 or (max_call_depth >= 3 and file_count >= 2):
        recommended_gear = "branch_and_critic"
    elif max_call_depth >= 2 or complexity_score >= 0.35:
        recommended_gear = "verify"
    else:
        recommended_gear = "reflex"

    return {
        "analyzed": True, "mode": mode, "file_count": file_count,
        "function_count": function_count, "class_count": class_count,
        "call_edge_count": call_edge_count, "resolved_edge_count": resolved_edge_count,
        "max_call_depth": max_call_depth, "cycle_count": cycle_count,
        "max_fan_out": max_fan_out, "max_fan_in": max_fan_in,
        "branch_count": branch_count, "complexity_score": complexity_score,
        "should_escalate": recommended_gear != "reflex", "recommended_gear": recommended_gear,
    }


def analyze_call_graph_complexity(source: str, *, repo_root: Path | None = None) -> dict[str, Any]:
    """Analyze Python AST call-graph depth and coupling for detected code contexts."""
    text = str(source or "").strip()
    root = Path(repo_root) if repo_root is not None else _PROJECT_ROOT
    if not has_code_context(text, repo_root=root):
        return _empty_result()
    fenced_units = [
        unit for idx, match in enumerate(_FENCED_BLOCK_RE.finditer(text), start=1)
        if (unit := _parse_code_snippet(match.group(1), f"<block_{idx}>")) is not None
    ]
    if fenced_units:
        return _score_units(fenced_units, "fenced")
    if _PY_DEF_RE.search(text) and (direct := _parse_code_snippet(text, "<source>")) is not None:
        return _score_units([direct], "source")
    file_units = _collect_referenced_files(text, root)
    return _score_units(file_units, "files") if file_units else _empty_result()
