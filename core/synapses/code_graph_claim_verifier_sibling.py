from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.synapses import code_intel_ast_call_graph_sibling


@dataclass(frozen=True, slots=True)
class ASTCallEdge:
    """Verified Python AST call edge observed on disk."""

    caller_qual: str
    callee_raw: str
    callee_qual: str
    rel_path: str
    line: int
    resolved: bool
    verified_on_disk: bool


def _module_name(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if norm == "__init__.py":
        return ""
    if norm.endswith("/__init__.py"):
        return norm[:-12].replace("/", ".")
    return (norm[:-3] if norm.endswith(".py") else norm).replace("/", ".")


def _resolve_contained_py(root: Path, rel_path: str) -> tuple[Path | None, str]:
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw:
        return None, "invalid_path"
    resolved_root = root.resolve(strict=False)
    cand = (resolved_root / raw).resolve(strict=False)
    try:
        cand.relative_to(resolved_root)
    except ValueError:
        return None, "outside_root"
    if cand.name == ".env" or cand.name.startswith(".env."):
        return None, "blocked_env"
    if not cand.is_file():
        return None, "file_missing"
    return cand, ""


def _collect_ast_symbols(tree: ast.AST, module: str) -> set[str]:
    names: set[str] = set()

    def _visit(stmts: Sequence[ast.stmt], owner: str, cls_prefix: str = "") -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                qname = f"{owner}.{stmt.name}" if owner else stmt.name
                next_cls = f"{cls_prefix}.{stmt.name}" if cls_prefix else stmt.name
                names.update({stmt.name, qname, next_cls})
                _visit(stmt.body, qname, next_cls)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{owner}.{stmt.name}" if owner else stmt.name
                names.update({stmt.name, qname})
                if cls_prefix:
                    names.add(f"{cls_prefix}.{stmt.name}")
                _visit(stmt.body, qname, cls_prefix)

    if isinstance(tree, ast.Module):
        _visit(tree.body, module)
    return names


def extract_ast_call_edges(
    root: Path,
    rel_paths: Sequence[str],
    *,
    max_edges: int = 200,
) -> list[ASTCallEdge]:
    """Extract verified ASTCallEdge records from Python files strictly inside `root`."""
    cap = max(1, min(500, int(max_edges or 200)))
    edges: list[ASTCallEdge] = []
    seen_rels: set[str] = set()
    for rel in rel_paths:
        norm = str(rel or "").strip().replace("\\", "/")
        if not norm.endswith(".py") or norm in seen_rels:
            continue
        seen_rels.add(norm)
        fpath, err = _resolve_contained_py(root, norm)
        if fpath is None or err:
            continue
        try:
            source = fpath.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(fpath))
        except (OSError, SyntaxError):
            continue
        remaining = cap - len(edges)
        if remaining <= 0:
            break
        raw_edges = code_intel_ast_call_graph_sibling.extract_executable_edges(
            tree,
            module=_module_name(norm),
            rel_path=norm,
            limit=remaining,
        )
        for item in raw_edges:
            edges.append(
                ASTCallEdge(
                    caller_qual=str(item.get("caller_qual") or ""),
                    callee_raw=str(item.get("callee_raw") or ""),
                    callee_qual=str(item.get("callee_qual") or ""),
                    rel_path=norm,
                    line=int(item.get("line") or 1),
                    resolved=bool(item.get("resolved")),
                    verified_on_disk=True,
                )
            )
    return edges


def _collect_cited_claims(
    graph_data: Mapping[str, Any],
    target: str,
) -> tuple[list[str], list[tuple[str, str]], list[dict[str, Any]]]:
    paths: list[str] = []
    symbols: list[tuple[str, str]] = []
    cited_edges: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    seen_syms: set[tuple[str, str]] = set()

    def _add_path(raw: Any) -> str:
        norm = str(raw or "").strip().replace("\\", "/")
        if norm and norm.endswith(".py") and norm not in seen_paths:
            seen_paths.add(norm)
            paths.append(norm)
        return norm

    def _add_sym(sym: Any, rel: str = "") -> None:
        s = str(sym or "").strip()
        if not s or s.endswith(".py") or s.endswith(".<module>") or s == "<module>":
            return
        key = (s, rel)
        if key not in seen_syms:
            seen_syms.add(key)
            symbols.append(key)

    for key in ("seed_files", "caller_files", "callee_files"):
        for val in graph_data.get(key) or ():
            _add_path(val)
    for item in graph_data.get("affected_files") or ():
        if isinstance(item, Mapping):
            _add_path(item.get("rel_path"))
    for item in graph_data.get("hotspots") or ():
        if isinstance(item, Mapping):
            _add_path(item.get("rel_path"))
    for item in graph_data.get("matches") or ():
        if isinstance(item, Mapping):
            rel = _add_path(item.get("rel_path"))
            _add_sym(item.get("qualname") or item.get("name"), rel)
    for sym in graph_data.get("seed_symbols") or ():
        _add_sym(sym, "")
    for key in ("callers", "callees", "affected_callers", "executable_edges"):
        for item in graph_data.get(key) or ():
            if not isinstance(item, Mapping):
                continue
            c_rel = _add_path(item.get("caller_rel"))
            d_rel = _add_path(item.get("callee_rel"))
            if item.get("caller_qual"):
                _add_sym(item.get("caller_qual"), c_rel)
            if item.get("callee_qual"):
                _add_sym(item.get("callee_qual"), d_rel)
            if c_rel and item.get("caller_qual") and (item.get("callee_qual") or item.get("callee_raw")):
                cited_edges.append(dict(item))

    norm_target = str(target or "").strip().replace("\\", "/")
    if norm_target:
        if norm_target.endswith(".py"):
            _add_path(norm_target)
        else:
            _add_sym(norm_target, "")
    return paths, symbols, cited_edges


def _matches_symbol(sym: str, defined: set[str]) -> bool:
    if sym in defined:
        return True
    short = sym.rsplit(".", 1)[-1]
    return any(d == short or d.endswith(f".{sym}") for d in defined)


def falsify_cited_symbols(
    root: Path,
    graph_data: Mapping[str, Any],
    *,
    target: str = "",
    limit: int = 80,
) -> dict[str, Any]:
    """Verify cited paths, symbols, and call edges against on-disk Python AST."""
    eff_limit = max(1, min(300, int(limit or 80)))
    cited_paths, cited_symbols, cited_edges = _collect_cited_claims(graph_data, target)
    cited_paths = cited_paths[:eff_limit]
    cited_symbols = cited_symbols[:eff_limit]

    verified_paths: list[str] = []
    falsified_paths: list[dict[str, str]] = []
    file_defs: dict[str, set[str]] = {}
    file_errors: dict[str, str] = {}
    all_defs: set[str] = set()

    for rel in cited_paths:
        fpath, err = _resolve_contained_py(root, rel)
        if fpath is None:
            falsified_paths.append({"path": rel, "reason": err or "file_missing"})
            file_errors[rel] = err or "file_missing"
            continue
        verified_paths.append(rel)
        try:
            source = fpath.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(fpath))
        except (OSError, SyntaxError):
            file_errors[rel] = "syntax_error"
            continue
        defs = _collect_ast_symbols(tree, _module_name(rel))
        file_defs[rel] = defs
        all_defs.update(defs)

    verified_symbols: list[str] = []
    falsified_symbols: list[dict[str, str]] = []
    for sym, rel in cited_symbols:
        if rel:
            if rel in file_errors:
                falsified_symbols.append({"symbol": sym, "rel_path": rel, "reason": file_errors[rel]})
            elif rel in file_defs and _matches_symbol(sym, file_defs[rel]):
                verified_symbols.append(sym)
            else:
                falsified_symbols.append({"symbol": sym, "rel_path": rel, "reason": "symbol_not_in_ast"})
        elif _matches_symbol(sym, all_defs):
            verified_symbols.append(sym)
        else:
            falsified_symbols.append({"symbol": sym, "rel_path": "", "reason": "symbol_not_in_ast"})

    ast_edges = extract_ast_call_edges(root, verified_paths, max_edges=max(50, eff_limit * 3))
    edge_lookup: set[tuple[str, str, int]] = set()
    edge_pair_lookup: set[tuple[str, str]] = set()
    for e in ast_edges:
        callee_key = (e.callee_qual or e.callee_raw).rsplit(".", 1)[-1]
        caller_key = e.caller_qual.rsplit(".", 1)[-1]
        edge_lookup.add((e.rel_path, caller_key, e.line))
        edge_pair_lookup.add((e.rel_path, f"{caller_key}->{callee_key}"))

    falsified_edges: list[dict[str, Any]] = []
    for ce in cited_edges[:eff_limit]:
        rel = str(ce.get("caller_rel") or "").replace("\\", "/")
        caller = str(ce.get("caller_qual") or "")
        callee = str(ce.get("callee_qual") or ce.get("callee_raw") or "")
        line = int(ce.get("line") or 0)
        if rel in file_errors:
            falsified_edges.append({"caller_rel": rel, "caller_qual": caller, "callee_qual": callee, "line": line, "reason": file_errors[rel]})
            continue
        c_short = caller.rsplit(".", 1)[-1]
        d_short = callee.rsplit(".", 1)[-1]
        has_line = line > 0 and (rel, c_short, line) in edge_lookup
        has_pair = (rel, f"{c_short}->{d_short}") in edge_pair_lookup
        if not has_line and not has_pair:
            falsified_edges.append({"caller_rel": rel, "caller_qual": caller, "callee_qual": callee, "line": line, "reason": "edge_not_in_ast"})

    all_verified = not falsified_paths and not falsified_symbols and not falsified_edges
    return {
        "ok": True,
        "all_verified": all_verified,
        "checked_paths": len(cited_paths),
        "verified_paths": verified_paths,
        "falsified_paths": falsified_paths,
        "checked_symbols": len(cited_symbols),
        "verified_symbols": verified_symbols,
        "falsified_symbols": falsified_symbols,
        "ast_call_edges_checked": len(ast_edges),
        "falsified_edges": falsified_edges,
    }
