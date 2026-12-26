from __future__ import annotations

from pathlib import Path
from typing import Any, Final

from core.tools.code_graph import query_code_graph
from core.tools.lab_bench import LabContainmentError, redact_secrets, run_lab_experiment
from core.tools.venv_introspector import introspect_venv

_VALID_GRAPH_MODES: Final[tuple[str, ...]] = ("who_calls", "callees", "blast_radius", "cochange", "hotspots", "stats")
_TARGET_REQUIRED_MODES: Final[frozenset[str]] = frozenset({"who_calls", "callees", "blast_radius", "cochange"})
_VALID_LAB_MODES: Final[tuple[str, ...]] = ("profile", "property", "stats", "regex")

CODE_GRAPH_LAB_TOOL_PARAMETERS: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": list(_VALID_GRAPH_MODES), "description": "AST call-graph query mode."},
        "target": {"type": ["string", "null"], "description": "Symbol, qualname, or relative file path."},
        "path": {"type": ["string", "null"], "description": "Optional repository root directory."},
        "workspace": {"type": ["string", "null"], "description": "Optional workspace alias."},
        "lab_mode": {"type": ["string", "null"], "enum": [*_VALID_LAB_MODES, None], "description": "Sandboxed lab_bench mode (default 'profile')."},
        "lab_params": {"type": ["object", "null"], "description": "Parameters forwarded to lab_bench (path, pattern, checks, bins, seed, fuzz_count, values, samples, column, fmt, flags)."},
        "venv_package": {"type": ["string", "null"], "description": "Optional .venv package/module name for AST introspection."},
        "venv_symbol": {"type": ["string", "null"], "description": "Optional symbol or 'Class.method' filter."},
        "venv_path": {"type": ["string", "null"], "description": "Optional .venv, project root, or site-packages path."},
        "max_hops": {"type": ["integer", "null"], "description": "Max traversal hops (1..6, default 3)."},
        "limit": {"type": ["integer", "null"], "description": "Max edges/results (1..200, default 40)."},
        "max_commits": {"type": ["integer", "null"], "description": "Recent git commits to index (10..1000, default 200)."},
        "timeout_s": {"type": ["number", "null"], "description": "Lab bench timeout in seconds (0.05..4.9, default 3.0)."},
    },
    "required": ["mode"],
}


def run_code_graph_experiment(
    root: Path,
    *,
    mode: str = "who_calls",
    target: str = "",
    lab_mode: str = "profile",
    lab_params: dict[str, Any] | None = None,
    venv_package: str = "",
    venv_symbol: str = "",
    venv_path: str | Path | None = None,
    max_hops: int = 3,
    limit: int = 40,
    max_commits: int = 200,
    timeout_s: float = 3.0,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """(1) Query AST call graph, (2) extract executable edges, (3) run lab_bench on edges, (4) conditionally introspect .venv."""
    eff_mode = str(mode or "").strip().lower()
    if eff_mode not in _VALID_GRAPH_MODES:
        return {"ok": False, "error": f"Invalid mode: {eff_mode!r}. Use one of {_VALID_GRAPH_MODES}."}
    eff_target = str(target or "").strip()
    if eff_mode in _TARGET_REQUIRED_MODES and not eff_target:
        return {"ok": False, "error": f"target is required for mode={eff_mode!r}."}
    eff_lab_mode = str(lab_mode or "profile").strip().lower()
    if eff_lab_mode not in _VALID_LAB_MODES:
        return {"ok": False, "error": f"Invalid lab_mode: {eff_lab_mode!r}. Use one of {_VALID_LAB_MODES}."}

    root_path = Path(root).resolve(strict=False)
    root_path = root_path.parent if root_path.is_file() else root_path
    if not root_path.exists():
        return {"ok": False, "error": f"Root directory not found: {root_path}"}

    eff_hops = _clamp_int(max_hops, default=3, minimum=1, maximum=6)
    eff_limit = _clamp_int(limit, default=40, minimum=1, maximum=200)
    # 1. Query AST call graph
    graph_data = query_code_graph(
        root_path, mode=eff_mode, target=eff_target, max_hops=eff_hops,
        limit=eff_limit, max_commits=_clamp_int(max_commits, default=200, minimum=10, maximum=1000), db_path=db_path,
    )
    # 2. Extract verified executable edges
    executable_edges = extract_executable_edges(graph_data, root_path, limit=eff_limit)
    # 3. Forward extracted edges (or fallback graph rows) into sandboxed lab_bench
    lab_res = _run_edge_lab_experiment(
        root_path, executable_edges, _fallback_rows_from_graph(graph_data) if not executable_edges else [],
        lab_mode=eff_lab_mode, lab_params=lab_params, max_hops=eff_hops, timeout_s=_clamp_timeout(timeout_s),
    )
    # 4. Conditionally introspect .venv AST signatures with secret redaction
    should_introspect = bool(
        str(venv_package or "").strip() or venv_path is not None
        or (root_path / ".venv").is_dir() or (root_path / "venv").is_dir()
    )
    venv_res = (
        introspect_venv_signatures(
            package=venv_package, symbol=venv_symbol,
            mode="inspect" if venv_package else "list",
            venv_path=venv_path if venv_path is not None else root_path,
            limit=eff_limit,
        )
        if should_introspect
        else {"ok": True, "skipped": True, "signatures": []}
    )
    return redact_secrets({
        "ok": bool(graph_data.get("ok")) and bool(lab_res.get("ok")),
        "graph_mode": eff_mode,
        "target": eff_target,
        "executable_edge_count": len(executable_edges),
        "executable_edges": executable_edges,
        "graph": graph_data,
        "lab_experiment": lab_res,
        "venv_introspection": venv_res,
    })


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(minimum, min(maximum, int(val)))
    except (TypeError, ValueError):
        return default


def _clamp_timeout(val: Any, *, default: float = 3.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(0.05, min(4.9, float(val)))
    except (TypeError, ValueError):
        return default


def _resolve_contained_py_file(root: Path, rel_path: str) -> Path | None:
    if not rel_path or "\x00" in rel_path:
        return None
    base = root.resolve(strict=False)
    cand = (base / rel_path).resolve(strict=False)
    try:
        cand.relative_to(base)
    except ValueError:
        return None
    if cand.name == ".env" or cand.name.startswith(".env.") or cand.suffix.lower() != ".py":
        return None
    return cand if cand.is_file() else None


def _read_call_site(py_file: Path | None, line_no: int, cache: dict[Path, list[str]]) -> str:
    if py_file is None or line_no < 1:
        return ""
    if (lines := cache.get(py_file)) is None:
        try:
            lines = py_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        cache[py_file] = lines
    return lines[line_no - 1].strip()[:200] if line_no <= len(lines) else ""


def extract_executable_edges(graph_data: dict[str, Any], root: Path, *, limit: int = 40) -> list[dict[str, Any]]:
    """Extract verified executable AST call edges with contained file checks and call-site snippets."""
    raw_edges = graph_data.get("callers") or graph_data.get("callees") or graph_data.get("affected_callers") or []
    if not isinstance(raw_edges, list):
        return []
    line_cache: dict[Path, list[str]] = {}
    out: list[dict[str, Any]] = []
    for item in raw_edges[: max(1, min(200, int(limit)))]:
        if not isinstance(item, dict):
            continue
        caller_qual, caller_rel = str(item.get("caller_qual") or ""), str(item.get("caller_rel") or "")
        callee_qual, callee_rel = str(item.get("callee_qual") or ""), str(item.get("callee_rel") or "")
        line_no = _clamp_int(item.get("line"), default=0, minimum=0, maximum=1_000_000)
        hop = _clamp_int(item.get("hop"), default=1, minimum=1, maximum=10)
        caller_file = _resolve_contained_py_file(root, caller_rel)
        callee_file = _resolve_contained_py_file(root, callee_rel) if callee_rel else None
        executable = caller_file is not None and (not callee_rel or callee_file is not None) and line_no >= 1
        out.append({
            "edge_id": f"{caller_qual}->{callee_qual or '<unresolved>'}@{caller_rel}:{line_no}",
            "caller_qual": caller_qual, "caller_rel": caller_rel,
            "callee_qual": callee_qual, "callee_rel": callee_rel,
            "line": line_no, "hop": hop, "resolved": bool(callee_qual and callee_rel),
            "executable": executable,
            "call_site": _read_call_site(caller_file, line_no, line_cache) if executable else "",
        })
    return out


def _fallback_rows_from_graph(graph_data: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("hotspots", "partners", "affected_files"):
        items = graph_data.get(key)
        if isinstance(items, list) and items:
            return [dict(it) for it in items if isinstance(it, dict)]
    summary = {k: v for k, v in graph_data.items() if isinstance(v, (int, float, str, bool)) and k not in ("mode", "refresh")}
    return [summary] if summary else [{"ok": bool(graph_data.get("ok"))}]


def _validate_venv_path(venv_path: str | Path | None) -> str | Path | None:
    if venv_path is None or not (raw := str(venv_path).strip()):
        return None
    if "\x00" in raw:
        raise LabContainmentError("venv_path must not contain null bytes.")
    if (name := Path(raw).name) == ".env" or name.startswith(".env."):
        raise LabContainmentError(f"Access to .env file is blocked: {name}")
    return raw


def introspect_venv_signatures(
    *, package: str = "", symbol: str = "", mode: str = "auto",
    venv_path: str | Path | None = None, include_private: bool = False,
    limit: int = 40, max_doc_chars: int = 400,
) -> dict[str, Any]:
    """Read-only AST signature & docstring introspection for .venv packages with secret redaction."""
    raw = introspect_venv(
        package=package, symbol=symbol, mode=mode, venv_path=_validate_venv_path(venv_path),
        include_private=include_private,
        limit=_clamp_int(limit, default=40, minimum=1, maximum=300),
        max_doc_chars=_clamp_int(max_doc_chars, default=400, minimum=80, maximum=2000),
    )
    signatures: list[dict[str, Any]] = []
    for sym in raw.get("symbols") or ():
        if not isinstance(sym, dict):
            continue
        if sym.get("kind") == "class":
            signatures.extend(
                {"qualname": f"{sym.get('name', '')}.{m.get('name', '')}", "kind": m.get("kind", "method"),
                 "signature": m.get("signature", ""), "doc": m.get("doc", ""), "lineno": m.get("lineno", 0)}
                for m in (sym.get("methods") or ()) if isinstance(m, dict)
            )
        else:
            signatures.append({
                "qualname": sym.get("name", ""), "kind": sym.get("kind", "function"),
                "signature": sym.get("signature", ""), "doc": sym.get("doc", ""), "lineno": sym.get("lineno", 0),
            })
    return redact_secrets({**raw, "signatures": signatures})


def _run_edge_lab_experiment(
    root: Path, edges: list[dict[str, Any]], fallback_rows: list[dict[str, Any]], *,
    lab_mode: str, lab_params: dict[str, Any] | None, max_hops: int, timeout_s: float,
) -> dict[str, Any]:
    params = dict(lab_params) if isinstance(lab_params, dict) else {}
    rows = edges or fallback_rows
    path, fmt = params.get("path"), params.get("fmt")
    if lab_mode == "profile":
        return run_lab_experiment("profile", workspace_root=root, path=path, data=None if path else rows, fmt=fmt, timeout_s=timeout_s)
    if lab_mode == "property":
        checks = params.get("checks")
        if not isinstance(checks, list) or not checks:
            first_key = "caller_qual" if (rows and "caller_qual" in rows[0]) else (next(iter(rows[0]), "ok") if rows else "ok")
            checks = [{"name": f"{first_key}_non_null", "op": "non_null", "field": first_key}]
            if rows and "line" in rows[0]:
                checks.append({"name": "line_positive", "op": "range", "field": "line", "min": 1})
            if rows and "hop" in rows[0]:
                checks.append({"name": "hop_bounded", "op": "range", "field": "hop", "min": 1, "max": max_hops})
        return run_lab_experiment("property", workspace_root=root, path=path, data=None if path else rows, fmt=fmt, checks=checks, timeout_s=timeout_s)
    if lab_mode == "stats":
        values = params.get("values")
        if values is None and not path:
            values = [e["hop"] for e in edges] if edges else [v for r in fallback_rows for v in r.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return run_lab_experiment("stats", workspace_root=root, path=path, values=None if path else values, column=params.get("column"), bins=_clamp_int(params.get("bins"), default=8, minimum=2, maximum=20), fmt=fmt, timeout_s=timeout_s)
    samples = params.get("samples")
    if samples is None and not path:
        samples = [e["edge_id"] for e in edges] or [str(next(iter(r.values()), "")) for r in fallback_rows]
    return run_lab_experiment(
        "regex", workspace_root=root, path=path,
        pattern=str(params.get("pattern") or r"->"), flags=str(params.get("flags") or ""),
        samples=None if path else samples,
        fuzz_count=_clamp_int(params.get("fuzz_count"), default=0, minimum=0, maximum=200),
        seed=_clamp_int(params.get("seed"), default=42, minimum=-1_000_000_000, maximum=1_000_000_000),
        timeout_s=timeout_s,
    )
