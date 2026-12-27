from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Final

from core.synapses import code_intel_synapse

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


def _summarize_verified_edges(edges: list[dict[str, Any]]) -> dict[str, Any]:
    callers = {e["caller_qual"] for e in edges if e.get("caller_qual")}
    callees = {e["callee_qual"] for e in edges if e.get("callee_qual")}
    files = {p for e in edges for p in (e.get("caller_rel"), e.get("callee_rel")) if p}
    resolved_count = sum(1 for e in edges if e.get("resolved"))
    caller_counts = Counter(str(e["caller_rel"]) for e in edges if e.get("caller_rel"))
    return {
        "unique_callers": len(callers),
        "unique_callees": len(callees),
        "files_touched": len(files),
        "max_hop_observed": max((int(e.get("hop") or 0) for e in edges), default=0),
        "resolved_edge_count": resolved_count,
        "unresolved_edge_count": len(edges) - resolved_count,
        "caller_file_counts": {k: caller_counts[k] for k in sorted(caller_counts)},
    }


def run_ast_experiment(
    workspace_root: Path,
    *,
    graph_mode: str = "who_calls",
    target: str = "",
    path: str | None = None,
    lab_mode: str = "profile",
    lab_params: dict[str, Any] | None = None,
    venv_package: str = "",
    venv_symbol: str = "",
    venv_path: str | Path | None = None,
    max_hops: int = 3,
    limit: int = 40,
    timeout_s: float = 3.0,
    deadline: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Run AST call-graph experiment via ast_call_graph_lab_bench with containment and edge verification."""
    from core.tools.ast_call_graph_lab_bench import (
        extract_executable_edges,
        run_code_graph_experiment,
    )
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
        resolved_path = code_intel_synapse._resolve_contained_entry(ws_root, str(path), label="path")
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
        eff_venv_path = code_intel_synapse._resolve_contained_entry(
            ws_root, str(venv_path), label="venv_path"
        )

    eff_hops = code_intel_synapse._clamp_int(max_hops, default=3, minimum=1, maximum=6)
    eff_limit = code_intel_synapse._clamp_int(limit, default=40, minimum=1, maximum=200)

    code_intel_synapse._check_deadline(deadline)
    exp = run_code_graph_experiment(
        scan_root,
        mode=eff_mode,
        target=eff_target,
        lab_mode=lab_mode,
        lab_params=lab_params,
        venv_package=str(venv_package or "").strip(),
        venv_symbol=str(venv_symbol or "").strip(),
        venv_path=eff_venv_path,
        max_hops=eff_hops,
        limit=eff_limit,
        timeout_s=timeout_s,
        db_path=db_path,
    )
    code_intel_synapse._check_deadline(deadline)

    graph_data = exp.get("graph") if isinstance(exp.get("graph"), dict) else {}
    edges = extract_executable_edges(graph_data, scan_root, limit=eff_limit)
    summary = _summarize_verified_edges(edges)

    lab_exp = dict(exp.get("lab_experiment") or {})
    lab_exp.pop("duration_ms", None)

    return redact_secrets(
        {
            "ok": bool(exp.get("ok")),
            "mode": "code_graph",
            "graph_mode": eff_mode,
            "target": eff_target,
            "scan_root": str(scan_root),
            "executable_edge_count": len(edges),
            "resolved_edge_count": summary["resolved_edge_count"],
            "executable_edges": edges,
            "summary": summary,
            "graph": graph_data,
            "lab_experiment": lab_exp,
            "venv_introspection": exp.get("venv_introspection")
            or {"ok": True, "skipped": True, "signatures": []},
        }
    )
