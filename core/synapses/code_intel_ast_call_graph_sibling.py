from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any


def _dotted_name(expr: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        return ".".join(reversed([*parts, cur.id]))
    return ""


def _parse_input(ast_tree: ast.AST | str | Path) -> tuple[ast.AST | None, str]:
    if isinstance(ast_tree, ast.AST):
        return ast_tree, ""
    if isinstance(ast_tree, Path):
        if ast_tree.name == ".env" or ast_tree.name.startswith(".env."):
            raise PermissionError(f"Access to .env file is blocked: {ast_tree.name}")
        text = ast_tree.read_text(encoding="utf-8", errors="replace")
        return ast.parse(text, filename=str(ast_tree)), ast_tree.as_posix()
    if isinstance(ast_tree, str):
        return ast.parse(ast_tree, filename="<ast_source>"), ""
    return None, ""


def _collect_imports_and_defs(
    tree: ast.AST,
    module: str,
) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    imports: dict[str, tuple[str, str]] = {}
    local_defs: dict[str, str] = {}

    def _visit(stmts: Sequence[ast.stmt], cls_prefix: str = "", owner: str = "") -> None:
        eff_owner = owner or (f"{module}.{cls_prefix}" if (cls_prefix and module) else (cls_prefix or module))
        for node in stmts:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    key = alias.asname or alias.name.split(".", 1)[0]
                    target = alias.name if alias.asname else alias.name.split(".", 1)[0]
                    imports[key] = (target, "")
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level > 0:
                    pkg_parts = module.split(".")[:-1] if module else []
                    trim = max(0, node.level - 1)
                    if trim:
                        pkg_parts = pkg_parts[:-trim] if trim <= len(pkg_parts) else []
                    prefix = ".".join(p for p in pkg_parts if p)
                    base = f"{prefix}.{base}" if (prefix and base) else (base or prefix)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    key = alias.asname or alias.name
                    imports[key] = (base, alias.name)
            elif isinstance(node, ast.ClassDef):
                qname = f"{eff_owner}.{node.name}" if eff_owner else node.name
                next_cls = f"{cls_prefix}.{node.name}" if cls_prefix else node.name
                local_defs[node.name] = qname
                local_defs[next_cls] = qname
                _visit(node.body, cls_prefix=next_cls, owner=qname)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{eff_owner}.{node.name}" if eff_owner else node.name
                local_defs.setdefault(node.name, qname)
                if cls_prefix:
                    local_defs[f"{cls_prefix}.{node.name}"] = qname
                _visit(node.body, cls_prefix=cls_prefix, owner=qname)

    if isinstance(tree, ast.Module):
        _visit(tree.body)
    elif hasattr(tree, "body") and isinstance(getattr(tree, "body"), list):
        _visit(getattr(tree, "body"))
    return imports, local_defs


def _resolve_callee(
    raw_name: str,
    *,
    cls_name: str,
    imports: Mapping[str, tuple[str, str]],
    local_defs: Mapping[str, str],
    known_defs: Mapping[str, str],
) -> tuple[str, str, str]:
    effective_raw = raw_name
    if cls_name and raw_name.startswith(("self.", "cls.")):
        effective_raw = f"{cls_name}.{raw_name.split('.', 1)[1]}"
    if effective_raw in local_defs:
        q = local_defs[effective_raw]
        return effective_raw, q, q.rsplit(".", 1)[0] if "." in q else ""
    head, _, tail = effective_raw.partition(".")
    if head in imports:
        t_mod, t_name = imports[head]
        base = f"{t_mod}.{t_name}" if (t_mod and t_name) else (t_mod or t_name)
        cand = f"{base}.{tail}" if (tail and base) else (base or tail)
        return effective_raw, cand, t_mod or base
    if effective_raw in known_defs:
        q = known_defs[effective_raw]
        return effective_raw, q, q.rsplit(".", 1)[0] if "." in q else ""
    return effective_raw, "", ""


def extract_executable_edges(
    ast_tree: ast.AST | str | Path,
    *,
    module: str = "",
    rel_path: str = "",
    known_defs: Mapping[str, str] | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Extract scope-aware executable AST call edges from an AST, source string, or Python file."""
    tree, inferred_path = _parse_input(ast_tree)
    if tree is None:
        return []
    eff_rel = rel_path or inferred_path
    eff_known = dict(known_defs or {})
    imports, local_defs = _collect_imports_and_defs(tree, module)
    edges: list[dict[str, Any]] = []

    def _walk_expr_calls(node: ast.AST, caller_qual: str, caller_kind: str, cls_name: str, is_awaited: bool = False) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            return
        if isinstance(node, ast.Await):
            _walk_expr_calls(node.value, caller_qual, caller_kind, cls_name, is_awaited=True)
            return
        if isinstance(node, ast.Call):
            raw = _dotted_name(node.func)
            is_dynamic = not bool(raw)
            eff_raw, callee_qual, callee_mod = (
                _resolve_callee(raw, cls_name=cls_name, imports=imports, local_defs=local_defs, known_defs=eff_known)
                if raw
                else ("<dynamic>", "", "")
            )
            line_no = int(getattr(node, "lineno", 1) or 1)
            col_no = int(getattr(node, "col_offset", 0) or 0)
            kwarg_names = [kw.arg for kw in node.keywords if kw.arg]
            edges.append({
                "edge_id": f"{caller_qual}->{callee_qual or eff_raw}@{eff_rel}:{line_no}:{col_no}",
                "caller_qual": caller_qual,
                "caller_kind": caller_kind,
                "caller_rel": eff_rel,
                "callee_raw": eff_raw,
                "callee_qual": callee_qual,
                "callee_target_module": callee_mod,
                "line": line_no,
                "col_offset": col_no,
                "arg_count": len(node.args) + len(node.keywords),
                "kwarg_names": kwarg_names,
                "is_await": is_awaited,
                "is_dynamic": is_dynamic,
                "resolved": bool(callee_qual),
                "executable": (not is_dynamic) and bool(eff_raw) and line_no >= 1,
            })
            _walk_expr_calls(node.func, caller_qual, caller_kind, cls_name, is_awaited=False)
            for arg in node.args:
                _walk_expr_calls(arg, caller_qual, caller_kind, cls_name, is_awaited=False)
            for kw in node.keywords:
                _walk_expr_calls(kw.value, caller_qual, caller_kind, cls_name, is_awaited=False)
            return
        for child in ast.iter_child_nodes(node):
            _walk_expr_calls(child, caller_qual, caller_kind, cls_name, is_awaited=False)

    def _visit_fn(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str, kind: str, cls_name: str) -> None:
        qname = f"{owner}.{node.name}" if owner else node.name
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit_fn(stmt, qname, "nested", cls_name)
            elif isinstance(stmt, ast.ClassDef):
                _visit_body(stmt.body, f"{cls_name}.{stmt.name}" if cls_name else stmt.name, f"{qname}.{stmt.name}")
            else:
                _walk_expr_calls(stmt, qname, kind, cls_name)

    def _visit_body(stmts: Sequence[ast.stmt], cls_name: str = "", owner_override: str = "") -> None:
        owner = owner_override or (f"{module}.{cls_name}" if (cls_name and module) else (cls_name or module))
        mod_caller = f"{module}.<module>" if module else "<module>"
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                qname = f"{owner}.{stmt.name}" if owner else stmt.name
                next_cls = f"{cls_name}.{stmt.name}" if cls_name else stmt.name
                _visit_body(stmt.body, next_cls, qname)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if cls_name else "function"
                _visit_fn(stmt, owner, kind, cls_name)
            elif not cls_name:
                _walk_expr_calls(stmt, mod_caller, "module", "")

    if isinstance(tree, ast.Module):
        _visit_body(tree.body)
    elif isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)):
        _visit_fn(tree, module, "function", "")
    elif isinstance(tree, ast.ClassDef):
        _visit_body(tree.body, tree.name, f"{module}.{tree.name}" if module else tree.name)
    else:
        _walk_expr_calls(tree, f"{module}.<module>" if module else "<module>", "module", "")

    edges.sort(key=lambda e: (e["line"], e["col_offset"], e["caller_qual"], e["callee_raw"]))
    return edges[: max(1, min(500, int(limit or 200)))]


def summarize_ast_edges(edges: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize AST call-graph edges with deterministic counts."""
    callers = {str(e["caller_qual"]) for e in edges if e.get("caller_qual")}
    callees = {str(e.get("callee_qual") or e.get("callee_raw")) for e in edges if e.get("callee_qual") or e.get("callee_raw")}
    return {
        "total_edges": len(edges),
        "executable_edges": sum(1 for e in edges if e.get("executable")),
        "resolved_edges": sum(1 for e in edges if e.get("resolved")),
        "await_edges": sum(1 for e in edges if e.get("is_await")),
        "dynamic_edges": sum(1 for e in edges if e.get("is_dynamic")),
        "unique_callers": len(callers),
        "unique_callees": len(callees),
    }
