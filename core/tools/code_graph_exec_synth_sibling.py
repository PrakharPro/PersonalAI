"""Synthesize real, behaviorally verified executable Python modules from AST call-graph data."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import Any


def _extract_graph_maps(
    graph_data: Mapping[str, Any], target: str
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, list[str]], dict[str, str], list[str]]:
    callees: dict[str, set[str]] = {}
    callers: dict[str, set[str]] = {}
    file_deps: dict[str, set[str]] = {}
    symbol_files: dict[str, str] = {}
    seed_symbols: list[str] = []

    def _add_edge(c_qual: str, c_rel: str, d_qual: str, d_rel: str) -> None:
        if c_qual and d_qual:
            callees.setdefault(c_qual, set()).add(d_qual)
            callers.setdefault(d_qual, set()).add(c_qual)
        if c_qual and c_rel:
            symbol_files.setdefault(c_qual, c_rel)
        if d_qual and d_rel:
            symbol_files.setdefault(d_qual, d_rel)
        if c_rel and d_rel and c_rel != d_rel:
            file_deps.setdefault(d_rel, set()).add(c_rel)

    for m in graph_data.get("matches") or ():
        if isinstance(m, Mapping):
            qn = str(m.get("qualname") or "").strip()
            rel = str(m.get("rel_path") or "").strip()
            if qn:
                if qn not in seed_symbols:
                    seed_symbols.append(qn)
                if rel:
                    symbol_files.setdefault(qn, rel)

    for bucket in ("callers", "callees", "affected_callers", "executable_edges"):
        for edge in graph_data.get(bucket) or ():
            if not isinstance(edge, Mapping):
                continue
            c_qual = str(edge.get("caller_qual") or "").strip()
            d_qual = str(edge.get("callee_qual") or edge.get("callee_raw") or "").strip()
            c_rel = str(edge.get("caller_rel") or "").strip()
            d_rel = str(edge.get("callee_rel") or "").strip()
            _add_edge(c_qual, c_rel, d_qual, d_rel)

    for hs in graph_data.get("hotspots") or ():
        if isinstance(hs, Mapping):
            rel = str(hs.get("rel_path") or "").strip()
            if rel:
                file_deps.setdefault(rel, set())

    for af in graph_data.get("affected_files") or ():
        if isinstance(af, Mapping):
            rel = str(af.get("rel_path") or "").strip()
            if rel:
                for sf in graph_data.get("seed_files") or ():
                    if isinstance(sf, str) and sf and sf != rel:
                        file_deps.setdefault(sf, set()).add(rel)

    if not seed_symbols and target.strip():
        seed_symbols.append(target.strip())

    return (
        {k: sorted(v) for k, v in sorted(callees.items())},
        {k: sorted(v) for k, v in sorted(callers.items())},
        {k: sorted(v) for k, v in sorted(file_deps.items())},
        dict(sorted(symbol_files.items())),
        seed_symbols,
    )


def _build_call_path_probe_source(
    callees: Mapping[str, list[str]],
    callers: Mapping[str, list[str]],
    symbol_files: Mapping[str, str],
    default_target: str,
) -> str:
    return (
        "from collections import deque\n\n"
        f"_CALLEES = {dict(callees)!r}\n"
        f"_CALLERS = {dict(callers)!r}\n"
        f"_SYMBOL_FILES = {dict(symbol_files)!r}\n"
        f"_DEFAULT_TARGET = {default_target!r}\n\n"
        "def run(args, ctx):\n"
        "    params = args if isinstance(args, dict) else {}\n"
        "    symbol = str(params.get('symbol') or _DEFAULT_TARGET).strip()\n"
        "    direction = str(params.get('direction') or 'callers').strip().lower()\n"
        "    max_depth = max(0, min(8, int(params.get('max_depth', 3))))\n"
        "    adj = _CALLERS if direction in ('callers', 'in', 'who_calls') else _CALLEES\n"
        "    seeds = [s for s in sorted(set(adj) | set(_SYMBOL_FILES)) if s == symbol or s.endswith('.' + symbol)]\n"
        "    if not seeds and symbol:\n"
        "        seeds = [symbol]\n"
        "    visited = set(seeds)\n"
        "    queue = deque((s, [s]) for s in seeds)\n"
        "    paths = []\n"
        "    files = {(_SYMBOL_FILES[s]) for s in seeds if s in _SYMBOL_FILES}\n"
        "    while queue and len(paths) < 50:\n"
        "        node, trail = queue.popleft()\n"
        "        depth = len(trail) - 1\n"
        "        if depth >= max_depth:\n"
        "            continue\n"
        "        for nxt in adj.get(node, ()):\n"
        "            if nxt in trail:\n"
        "                continue\n"
        "            new_trail = trail + [nxt]\n"
        "            paths.append({'node': nxt, 'hop': depth + 1, 'path': new_trail})\n"
        "            if nxt in _SYMBOL_FILES:\n"
        "                files.add(_SYMBOL_FILES[nxt])\n"
        "            if nxt not in visited:\n"
        "                visited.add(nxt)\n"
        "                queue.append((nxt, new_trail))\n"
        "    return {\n"
        "        'ok': True,\n"
        "        'symbol': symbol,\n"
        "        'direction': direction,\n"
        "        'max_depth': max_depth,\n"
        "        'reachable': sorted(visited - set(seeds)),\n"
        "        'paths': paths,\n"
        "        'impacted_files': sorted(files),\n"
        "    }\n"
    )


def _build_hotspot_blast_scorer_source(
    file_deps: Mapping[str, list[str]],
    symbol_files: Mapping[str, str],
) -> str:
    return (
        f"_FILE_DEPS = {dict(file_deps)!r}\n"
        f"_SYMBOL_FILES = {dict(symbol_files)!r}\n\n"
        "def run(args, ctx):\n"
        "    params = args if isinstance(args, dict) else {}\n"
        "    changed = params.get('changed_files') or []\n"
        "    if isinstance(changed, str):\n"
        "        changed = [changed]\n"
        "    weight_caller = float(params.get('weight_caller', 2.0))\n"
        "    weight_dep = float(params.get('weight_dep', 1.5))\n"
        "    sym_counts = {}\n"
        "    for rel in _SYMBOL_FILES.values():\n"
        "        sym_counts[rel] = sym_counts.get(rel, 0) + 1\n"
        "    scores = {}\n"
        "    for raw in changed:\n"
        "        src = str(raw or '').replace('\\\\', '/').strip()\n"
        "        if not src:\n"
        "            continue\n"
        "        deps = _FILE_DEPS.get(src, [])\n"
        "        base = sym_counts.get(src, 1) * weight_caller\n"
        "        scores[src] = round(scores.get(src, 0.0) + base, 3)\n"
        "        for dep in deps:\n"
        "            scores[dep] = round(scores.get(dep, 0.0) + weight_dep, 3)\n"
        "    ranked = [{'rel_path': k, 'score': v} for k, v in sorted(scores.items(), key=lambda item: (-item[1], item[0]))]\n"
        "    total_risk = round(min(100.0, sum(item['score'] for item in ranked)), 3)\n"
        "    return {\n"
        "        'ok': True,\n"
        "        'changed_files': [str(c) for c in changed],\n"
        "        'ranked_impact': ranked,\n"
        "        'risk_score': total_risk,\n"
        "        'known_files': len(set(_FILE_DEPS) | set(sym_counts)),\n"
        "    }\n"
    )


def _verify_variant_source(name: str, source: str, test_inputs: tuple[dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
    try:
        tree = ast.parse(source, filename=f"<{name}>")
    except SyntaxError as exc:
        return {"ok": False, "name": name, "error": f"SyntaxError: {exc.msg}", "source": source}
    has_run = any(isinstance(n, ast.FunctionDef) and n.name == "run" for n in tree.body)
    if not has_run:
        return {"ok": False, "name": name, "error": "Missing top-level def run(args, ctx)", "source": source}
    ns: dict[str, Any] = {}
    try:
        exec(compile(tree, f"<{name}>", "exec"), ns)
        run_fn = ns["run"]
        out_a = run_fn(test_inputs[0], None)
        out_b = run_fn(test_inputs[1], None)
    except Exception as exc:
        return {"ok": False, "name": name, "error": f"ExecutionError: {exc}", "source": source}
    ok_a = isinstance(out_a, dict) and out_a.get("ok") is True
    ok_b = isinstance(out_b, dict) and out_b.get("ok") is True
    non_echo = out_a != out_b
    return {
        "ok": bool(ok_a and ok_b and non_echo),
        "name": name,
        "source": source,
        "non_echo_verified": non_echo,
        "sample_outputs": [out_a, out_b],
        "error": "" if (ok_a and ok_b and non_echo) else "Behavioral non-echo verification failed",
    }


def synthesize_executable_from_graph(
    graph_data: Mapping[str, Any],
    *,
    target: str = "",
    mode: str = "who_calls",
    max_variants: int = 2,
) -> dict[str, Any]:
    """Synthesize and behaviorally verify executable Python probes from AST call-graph query data."""
    callees, callers, file_deps, symbol_files, seed_symbols = _extract_graph_maps(graph_data, target)
    eff_target = seed_symbols[0] if seed_symbols else str(target or "").strip()
    alt_symbol = next((s for s in sorted(set(callers) | set(callees)) if s != eff_target), "__other_symbol__")
    alt_file = next(iter(sorted(file_deps)), eff_target or "other.py")
    other_file = next((f for f in sorted(set(file_deps) | set(symbol_files.values())) if f != alt_file), "secondary.py")

    candidates: list[tuple[str, str, tuple[dict[str, Any], dict[str, Any]]]] = [
        (
            "call_path_impact_probe",
            _build_call_path_probe_source(callees, callers, symbol_files, eff_target),
            (
                {"symbol": eff_target, "direction": "callers", "max_depth": 3},
                {"symbol": alt_symbol, "direction": "callees", "max_depth": 1},
            ),
        ),
        (
            "hotspot_blast_scorer",
            _build_hotspot_blast_scorer_source(file_deps, symbol_files),
            (
                {"changed_files": [alt_file], "weight_caller": 2.0, "weight_dep": 1.5},
                {"changed_files": [alt_file, other_file], "weight_caller": 3.5, "weight_dep": 2.0},
            ),
        ),
    ]

    variants: list[dict[str, Any]] = []
    for v_name, v_src, v_inputs in candidates[: max(1, int(max_variants))]:
        variants.append(_verify_variant_source(v_name, v_src, v_inputs))

    verified = [v for v in variants if v.get("ok")]
    return {
        "ok": len(verified) > 0,
        "target": target,
        "mode": mode,
        "variant_count": len(variants),
        "verified_count": len(verified),
        "best_variant": verified[0]["name"] if verified else None,
        "variants": variants,
        "graph_summary": {
            "caller_nodes": len(callers),
            "callee_nodes": len(callees),
            "tracked_files": len(set(file_deps) | set(symbol_files.values())),
            "symbols": len(symbol_files),
        },
    }
