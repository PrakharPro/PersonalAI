from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Final

from core.tools.code_graph import query_code_graph
from core.tools.venv_introspector import introspect_venv
from core.tools.workspace import is_reparse_or_junction

_VALID_GRAPH_MODES: Final[tuple[str, ...]] = (
    "who_calls",
    "callees",
    "blast_radius",
    "cochange",
    "hotspots",
    "stats",
)
_TARGET_REQUIRED_MODES: Final[frozenset[str]] = frozenset(
    {"who_calls", "callees", "blast_radius", "cochange"}
)


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Code graph experiment exceeded timeout bound.")


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return max(minimum, min(maximum, int(val)))
    except (TypeError, ValueError):
        return default


def _resolve_contained_entry(workspace_root: Path, raw_path: str, *, label: str) -> Path:
    from core.tools.lab_bench import LabContainmentError

    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise LabContainmentError(f"{label} must be a non-empty string without null bytes.")
    root = workspace_root.resolve(strict=False)
    cand = Path(raw_path.strip())
    cur = cand if cand.is_absolute() else (root / cand)
    joined = cur
    while cur != root:
        if is_reparse_or_junction(cur):
            raise LabContainmentError(f"Reparse point/symlink blocked for {label}: {raw_path}")
        if cur == cur.parent:
            break
        cur = cur.parent
    resolved = joined.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise LabContainmentError(f"{label} escapes workspace root: {raw_path}") from exc
    if resolved.name == ".env" or resolved.name.startswith(".env."):
        raise LabContainmentError(f"Access to .env file is blocked: {resolved.name}")
    if not resolved.exists():
        raise FileNotFoundError(f"Path not found inside workspace: {raw_path}")
    return resolved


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
    lines = cache.get(py_file)
    if lines is None:
        try:
            lines = py_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        cache[py_file] = lines
    return lines[line_no - 1].strip()[:200] if line_no <= len(lines) else ""


def _extract_executable_edges(
    graph_data: dict[str, Any],
    root: Path,
    *,
    limit: int,
    deadline: float | None,
) -> list[dict[str, Any]]:
    raw_edges = (
        graph_data.get("callers")
        or graph_data.get("callees")
        or graph_data.get("affected_callers")
        or []
    )
    if not isinstance(raw_edges, list):
        return []
    line_cache: dict[Path, list[str]] = {}
    out: list[dict[str, Any]] = []
    for item in raw_edges[:limit]:
        _check_deadline(deadline)
        if not isinstance(item, dict):
            continue
        caller_qual = str(item.get("caller_qual") or "")
        caller_rel = str(item.get("caller_rel") or "")
        callee_qual = str(item.get("callee_qual") or "")
        callee_rel = str(item.get("callee_rel") or "")
        line_no = _clamp_int(item.get("line"), default=0, minimum=0, maximum=1_000_000)
        hop = _clamp_int(item.get("hop"), default=1, minimum=1, maximum=10)
        caller_file = _resolve_contained_py_file(root, caller_rel)
        callee_file = _resolve_contained_py_file(root, callee_rel) if callee_rel else None
        executable = caller_file is not None and (not callee_rel or callee_file is not None) and line_no >= 1
        out.append(
            {
                "edge_id": f"{caller_qual}->{callee_qual or '<unresolved>'}@{caller_rel}:{line_no}",
                "caller_qual": caller_qual,
                "caller_rel": caller_rel,
                "callee_qual": callee_qual,
                "callee_rel": callee_rel,
                "line": line_no,
                "hop": hop,
                "resolved": bool(callee_qual and callee_rel),
                "executable": executable,
                "call_site": _read_call_site(caller_file, line_no, line_cache) if executable else "",
            }
        )
    return out


def _summarize_edges(edges: list[dict[str, Any]]) -> dict[str, Any]:
    callers = {e["caller_qual"] for e in edges if e["caller_qual"]}
    callees = {e["callee_qual"] for e in edges if e["callee_qual"]}
    files = {p for e in edges for p in (e["caller_rel"], e["callee_rel"]) if p}
    resolved_count = sum(1 for e in edges if e["resolved"])
    return {
        "unique_callers": len(callers),
        "unique_callees": len(callees),
        "files_touched": len(files),
        "max_hop_observed": max((e["hop"] for e in edges), default=0),
        "resolved_edge_count": resolved_count,
        "unresolved_edge_count": len(edges) - resolved_count,
    }


def _collect_venv_signatures(
    *,
    package: str,
    symbol: str,
    venv_path: Path | None,
    limit: int,
) -> dict[str, Any]:
    raw = introspect_venv(
        package=package,
        symbol=symbol,
        mode="inspect" if package else "list",
        venv_path=venv_path,
        include_private=False,
        limit=limit,
        max_doc_chars=400,
    )
    signatures: list[dict[str, Any]] = []
    for sym in raw.get("symbols") or ():
        if not isinstance(sym, dict):
            continue
        if sym.get("kind") == "class":
            for meth in sym.get("methods") or ():
                if isinstance(meth, dict):
                    signatures.append(
                        {
                            "qualname": f"{sym.get('name', '')}.{meth.get('name', '')}",
                            "kind": meth.get("kind", "method"),
                            "signature": meth.get("signature", ""),
                            "doc": meth.get("doc", ""),
                            "lineno": meth.get("lineno", 0),
                        }
                    )
        else:
            signatures.append(
                {
                    "qualname": sym.get("name", ""),
                    "kind": sym.get("kind", "function"),
                    "signature": sym.get("signature", ""),
                    "doc": sym.get("doc", ""),
                    "lineno": sym.get("lineno", 0),
                }
            )
    return {**raw, "signatures": signatures}


def execute_code_graph(
    workspace_root: Path,
    *,
    graph_mode: str = "who_calls",
    target: str = "",
    path: str | None = None,
    venv_package: str = "",
    venv_symbol: str = "",
    venv_path: str | Path | None = None,
    max_hops: int = 3,
    limit: int = 40,
    max_commits: int = 200,
    deadline: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Run a contained, deadline-bounded AST call-graph query with optional .venv introspection."""
    from core.tools.lab_bench import redact_secrets

    ws_root = Path(workspace_root).resolve(strict=False)
    if not ws_root.exists() or not ws_root.is_dir():
        raise FileNotFoundError(f"Workspace root directory not found: {ws_root}")

    eff_mode = str(graph_mode or "who_calls").strip().lower()
    if eff_mode not in _VALID_GRAPH_MODES:
        raise ValueError(f"Invalid graph_mode: {eff_mode!r}. Use one of {_VALID_GRAPH_MODES}.")

    eff_target = str(target or "").strip()
    scan_root = ws_root
    if path is not None and str(path).strip():
        resolved_path = _resolve_contained_entry(ws_root, str(path), label="path")
        if resolved_path.is_dir():
            scan_root = resolved_path
        else:
            scan_root = ws_root
            if not eff_target:
                eff_target = resolved_path.relative_to(ws_root).as_posix()

    if eff_mode in _TARGET_REQUIRED_MODES and not eff_target:
        raise ValueError(f"target is required for graph_mode={eff_mode!r}.")

    eff_venv_path: Path | None = None
    if venv_path is not None and str(venv_path).strip():
        eff_venv_path = _resolve_contained_entry(ws_root, str(venv_path), label="venv_path")

    eff_hops = _clamp_int(max_hops, default=3, minimum=1, maximum=6)
    eff_limit = _clamp_int(limit, default=40, minimum=1, maximum=200)
    eff_commits = _clamp_int(max_commits, default=200, minimum=10, maximum=1000)

    _check_deadline(deadline)
    graph_data = query_code_graph(
        scan_root,
        mode=eff_mode,
        target=eff_target,
        max_hops=eff_hops,
        limit=eff_limit,
        max_commits=eff_commits,
        db_path=db_path,
    )

    _check_deadline(deadline)
    edges = _extract_executable_edges(graph_data, scan_root, limit=eff_limit, deadline=deadline)
    summary = _summarize_edges(edges)

    _check_deadline(deadline)
    should_introspect = bool(
        str(venv_package or "").strip()
        or eff_venv_path is not None
        or (scan_root / ".venv").is_dir()
        or (scan_root / "venv").is_dir()
    )
    venv_res = (
        _collect_venv_signatures(
            package=str(venv_package or "").strip(),
            symbol=str(venv_symbol or "").strip(),
            venv_path=eff_venv_path if eff_venv_path is not None else scan_root,
            limit=eff_limit,
        )
        if should_introspect
        else {"ok": True, "skipped": True, "signatures": []}
    )

    return redact_secrets(
        {
            "ok": bool(graph_data.get("ok")),
            "mode": "code_graph",
            "graph_mode": eff_mode,
            "target": eff_target,
            "scan_root": str(scan_root),
            "executable_edge_count": len(edges),
            "resolved_edge_count": summary["resolved_edge_count"],
            "executable_edges": edges,
            "summary": summary,
            "graph": graph_data,
            "venv_introspection": venv_res,
        }
    )
