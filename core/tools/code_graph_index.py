"""Lightweight AST caller/callee call-graph index for reasoning-layer queries."""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Mapping
import os
from pathlib import Path
from typing import Any, Final

_IGNORED_DIRS: Final[frozenset[str]] = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".rsi_worktrees",
    ".subagent_worktrees",
})


def _module_name(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if norm == "__init__.py":
        return ""
    if norm.endswith("/__init__.py"):
        return norm[:-12].replace("/", ".")
    return (norm[:-3] if norm.endswith(".py") else norm).replace("/", ".")


def _is_blocked_env(name: str) -> bool:
    return name == ".env" or name.startswith(".env.")


def _dotted_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        return ".".join(reversed([*parts, cur.id]))
    return ""


def _resolve_import_base(rel_path: str, module: str, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    pkg = module.split(".") if rel_path.endswith("__init__.py") and module else module.split(".")[:-1]
    trim = max(0, node.level - 1)
    pkg = (pkg[:-trim] if trim <= len(pkg) else []) if trim else pkg
    prefix = ".".join(p for p in pkg if p)
    return f"{prefix}.{node.module}" if (prefix and node.module) else (node.module or prefix)


def _extract_file_facts(
    path: Path, rel_path: str, module: str
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[str, str]], list[dict[str, Any]]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return {}, {}, []

    defs: dict[str, dict[str, Any]] = {}
    imports: dict[str, tuple[str, str]] = {}
    raw_calls: list[dict[str, Any]] = []

    def _collect_calls(stmts: list[ast.stmt], caller_qual: str, cls_name: str = "") -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call):
                    raw = _dotted_name(node.func)
                    if not raw:
                        continue
                    if cls_name and raw.startswith(("self.", "cls.")):
                        raw = f"{cls_name}.{raw.split('.', 1)[1]}"
                    raw_calls.append({
                        "caller_qual": caller_qual,
                        "caller_rel": rel_path,
                        "callee_raw": raw,
                        "line": int(getattr(node, "lineno", 1) or 1),
                    })

    def _visit_fn(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str, kind: str, cls_name: str) -> None:
        qname = f"{owner}.{node.name}" if owner else node.name
        defs[qname] = {
            "rel_path": rel_path,
            "module": module,
            "name": node.name,
            "qualname": qname,
            "kind": kind,
            "line": int(node.lineno),
            "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
        }
        _collect_calls(node.body, qname, cls_name)
        for sub in node.body:
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit_fn(sub, qname, "nested", cls_name)

    def _visit_body(stmts: list[ast.stmt], cls_name: str = "") -> None:
        owner = f"{module}.{cls_name}" if (cls_name and module) else (cls_name or module)
        for node in stmts:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    key = alias.asname or alias.name.split(".", 1)[0]
                    target = alias.name if alias.asname else alias.name.split(".", 1)[0]
                    imports[key] = (target, "")
            elif isinstance(node, ast.ImportFrom):
                base = _resolve_import_base(rel_path, module, node)
                for alias in node.names:
                    if alias.name != "*":
                        imports[alias.asname or alias.name] = (base, alias.name)
            elif isinstance(node, ast.ClassDef):
                qname = f"{owner}.{node.name}" if owner else node.name
                defs[qname] = {
                    "rel_path": rel_path,
                    "module": module,
                    "name": node.name,
                    "qualname": qname,
                    "kind": "class",
                    "line": int(node.lineno),
                    "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                }
                _visit_body(node.body, f"{cls_name}.{node.name}" if cls_name else node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit_fn(node, owner, "method" if cls_name else "function", cls_name)
        if not cls_name:
            _collect_calls(stmts, f"{module}.<module>" if module else "<module>")

    _visit_body(tree.body)
    return defs, imports, raw_calls


def build_call_graph(root: Path | str, *, max_files: int = 400) -> dict[str, Any]:
    """Walk Python files under `root` and build an in-memory AST caller/callee index."""
    base = Path(root).resolve()
    symbols: dict[str, dict[str, Any]] = {}
    imports_by_file: dict[str, dict[str, tuple[str, str]]] = {}
    raw_calls: list[dict[str, Any]] = []
    files_indexed = 0

    if base.is_dir():
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIRS]
            for fname in sorted(filenames):
                if files_indexed >= max(1, int(max_files)):
                    break
                if not fname.endswith(".py") or _is_blocked_env(fname):
                    continue
                fpath = Path(dirpath) / fname
                rel = fpath.relative_to(base).as_posix()
                mod = _module_name(rel)
                f_defs, f_imports, f_calls = _extract_file_facts(fpath, rel, mod)
                symbols.update(f_defs)
                imports_by_file[rel] = f_imports
                raw_calls.extend(f_calls)
                files_indexed += 1
            if files_indexed >= max(1, int(max_files)):
                break

    by_rel: dict[tuple[str, str], str] = {}
    by_name: dict[str, list[str]] = {}
    for qname, meta in symbols.items():
        mod = str(meta["module"])
        short = qname[len(mod) + 1 :] if mod and qname.startswith(mod + ".") else qname
        by_rel[(meta["rel_path"], short)] = qname
        by_rel.setdefault((meta["rel_path"], meta["name"]), qname)
        by_name.setdefault(meta["name"], []).append(qname)
    unique_name = {name: vals[0] for name, vals in by_name.items() if len(vals) == 1}

    callers_map: dict[str, set[str]] = {}
    callees_map: dict[str, set[str]] = {}
    edges: list[dict[str, Any]] = []

    for call in raw_calls:
        c_rel = call["caller_rel"]
        c_qual = call["caller_qual"]
        raw = call["callee_raw"]
        resolved: str | None = None
        if (c_rel, raw) in by_rel:
            resolved = by_rel[(c_rel, raw)]
        else:
            head, _, tail = raw.partition(".")
            f_imps = imports_by_file.get(c_rel, {})
            if head in f_imps:
                t_mod, t_name = f_imps[head]
                base_mod = f"{t_mod}.{t_name}" if (t_mod and t_name) else (t_mod or t_name)
                cand = f"{base_mod}.{tail}" if (tail and base_mod) else (base_mod or tail)
                if cand in symbols:
                    resolved = cand
            if resolved is None and raw in symbols:
                resolved = raw
            if resolved is None and not tail and raw in unique_name:
                resolved = unique_name[raw]
        if resolved is None:
            continue
        callers_map.setdefault(resolved, set()).add(c_qual)
        callees_map.setdefault(c_qual, set()).add(resolved)
        edges.append({
            "caller": c_qual,
            "callee": resolved,
            "caller_rel": c_rel,
            "callee_rel": symbols[resolved]["rel_path"],
            "line": call["line"],
        })

    return {
        "root": str(base),
        "files_indexed": files_indexed,
        "symbols": symbols,
        "callers": {k: sorted(v) for k, v in sorted(callers_map.items())},
        "callees": {k: sorted(v) for k, v in sorted(callees_map.items())},
        "edges": edges,
    }


def _match_targets(symbols: Mapping[str, Mapping[str, Any]], target: str) -> list[str]:
    norm = str(target or "").strip().replace("\\", "/")
    if not norm:
        return []
    matched: list[str] = []
    for qname, meta in symbols.items():
        if (
            qname == norm
            or meta.get("name") == norm
            or meta.get("rel_path") == norm
            or qname.endswith(f".{norm}")
        ):
            matched.append(qname)
    return sorted(matched)


def _bfs_paths(
    adj: Mapping[str, list[str]], seeds: list[str], *, max_hops: int, limit: int
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_paths: set[tuple[str, ...]] = set()
    queue: deque[tuple[str, list[str]]] = deque((s, [s]) for s in seeds)
    while queue and len(results) < limit:
        node, path = queue.popleft()
        hop = len(path) - 1
        if hop >= max_hops:
            continue
        for nxt in adj.get(node, ()):
            if nxt in path:
                continue
            nxt_path = [*path, nxt]
            key = tuple(nxt_path)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            results.append({"node": nxt, "hop": hop + 1, "path": nxt_path})
            queue.append((nxt, nxt_path))
            if len(results) >= limit:
                break
    return results


def query_call_paths(
    graph: Mapping[str, Any],
    target: str,
    *,
    direction: str = "both",
    max_hops: int = 3,
    limit: int = 40,
) -> dict[str, Any]:
    """Query multi-hop caller and callee paths for `target` from a built call graph."""
    symbols = graph.get("symbols") or {}
    callers_map = graph.get("callers") or {}
    callees_map = graph.get("callees") or {}
    eff_hops = max(1, min(8, int(max_hops)))
    eff_limit = max(1, min(200, int(limit)))
    dir_mode = str(direction or "both").strip().lower()
    seeds = _match_targets(symbols, target)
    if not seeds and target.strip():
        clean = target.strip()
        if clean in callers_map or clean in callees_map:
            seeds = [clean]

    direct_callers = sorted({c for s in seeds for c in callers_map.get(s, ())})
    direct_callees = sorted({c for s in seeds for c in callees_map.get(s, ())})
    caller_paths = (
        _bfs_paths(callers_map, seeds, max_hops=eff_hops, limit=eff_limit)
        if dir_mode in ("both", "callers", "in", "who_calls")
        else []
    )
    callee_paths = (
        _bfs_paths(callees_map, seeds, max_hops=eff_hops, limit=eff_limit)
        if dir_mode in ("both", "callees", "out")
        else []
    )
    return {
        "target": target,
        "direction": dir_mode,
        "matched_symbols": seeds,
        "direct_callers": direct_callers,
        "direct_callees": direct_callees,
        "caller_paths": caller_paths,
        "callee_paths": callee_paths,
        "edge_count": len(graph.get("edges") or ()),
    }
