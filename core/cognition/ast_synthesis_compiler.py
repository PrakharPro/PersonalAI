from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import copy
from pathlib import Path
import re
from typing import Any, Final

from core.cognition import synthesis_executor
from core.tools import forge_bench, lab_bench
from core.tools.code_graph import CodeGraphIndex
from core.tools.evolution import executable_compiler

_VALID_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{1,}")
_STOP_WORDS: Final[frozenset[str]] = frozenset({"the", "and", "for", "with", "that", "this", "from", "into", "tool", "forged", "return", "returns", "make", "build", "create"})
_DOMAIN_KEYWORDS: Final[tuple[tuple[str, frozenset[str]], ...]] = (
    ("code_graph_ast", frozenset({"ast", "graph", "call", "symbol", "callee", "caller", "code", "module", "import", "inspect", "python", "function", "complexity", "hotspot", "blast", "fanout", "syntax"})),
    ("numeric", frozenset({"num", "number", "numeric", "math", "stat", "stats", "mean", "sum", "scale", "score", "metric", "vector", "calc", "median", "zscore", "stdev", "average", "delta", "series"})),
    ("record", frozenset({"record", "records", "row", "rows", "json", "table", "filter", "group", "aggregate", "dict", "schema", "dedup", "column", "dataset", "entries", "items"})),
)


def _normalize_slug(raw_name: str) -> str:
    clean = str(raw_name or "").strip().lower()
    return clean[len("forged_"):] if clean.startswith("forged_") else clean


def _extract_keywords(name: str, description: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tok in _WORD_RE.findall(f"{name} {description}"):
        low = tok.lower()
        if low not in _STOP_WORDS and low not in seen:
            seen.add(low)
            out.append(low)
            if len(out) >= 12:
                break
    return out


def _extract_call_graph_context(workspace_root: Path | None, keywords: Sequence[str]) -> dict[str, Any]:
    empty: dict[str, Any] = {"indexed": False, "matched_symbols": [], "hotspots": [], "modules": []}
    if workspace_root is None or not (ws := Path(workspace_root).resolve(strict=False)).is_dir():
        return empty
    try:
        idx = CodeGraphIndex(ws)
        idx.refresh(include_git=False)
        matched = idx.find_callable_symbols(keywords, limit=12) or (idx.find_callable_symbols((), limit=8) if keywords else [])
        return {"indexed": True, "matched_symbols": matched, "hotspots": list(idx.hotspots(limit=6).get("hotspots") or ()), "modules": sorted({str(s.get("module") or "") for s in matched if s.get("module")})}
    except Exception:
        return empty


def _dotted_name(expr: ast.AST) -> str:
    parts, cur = [], expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return ".".join(reversed([*parts, cur.id])) if isinstance(cur, ast.Name) else ""


def _extract_source_call_graph(source: str) -> dict[str, Any]:
    try: tree = ast.parse(str(source or ""))
    except SyntaxError: return {"ast_nodes": 0, "functions": [], "call_edges": [], "imports": [], "branches": 0}
    functions, imports, call_edges, branches, ast_nodes = [], [], [], 0, 0
    for node in ast.walk(tree):
        ast_nodes += 1
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.ListComp, ast.DictComp)): branches += 1
        elif isinstance(node, ast.Import): imports.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module: imports.append(node.module)
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(stmt.name)
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Call) and (callee := _dotted_name(sub.func)):
                    if (edge := f"{stmt.name}->{callee}") not in call_edges: call_edges.append(edge)
    return {"ast_nodes": ast_nodes, "functions": functions, "call_edges": call_edges[:24], "imports": sorted(set(imports)), "branches": branches}


def _optimize_ast_variant(source: str) -> str:
    try:
        orig_tree = ast.parse(source)
        opt_tree = copy.deepcopy(orig_tree)
        synthesis_executor._strip_docstrings(opt_tree)
        opt_tree.body = synthesis_executor._fold_stmts(opt_tree.body)
        ast.fix_missing_locations(opt_tree)
        candidate = ast.unparse(opt_tree)
        if candidate and candidate != ast.unparse(orig_tree):
            ast.parse(candidate)
            return candidate
    except Exception:
        return ""
    return ""


def _infer_domain(name: str, description: str, parameters: Mapping[str, Any] | None) -> str:
    tokens = set(_extract_keywords(name, description))
    for domain, kws in _DOMAIN_KEYWORDS:
        if tokens & kws:
            return domain
    props = parameters.get("properties") if isinstance(parameters, Mapping) else None
    if isinstance(props, Mapping):
        for raw_prop in props.values():
            if not isinstance(raw_prop, Mapping):
                continue
            ptype = str(raw_prop.get("type") or "").lower()
            items = raw_prop.get("items")
            itype = str(items.get("type") or "").lower() if isinstance(items, Mapping) else ""
            if ptype in ("number", "integer") or (ptype == "array" and itype in ("number", "integer")):
                return "numeric"
            if ptype == "object" or (ptype == "array" and itype == "object"):
                return "record"
    return "text"


def _synthesize_domain_variants(domain: str, ctx_info: Mapping[str, Any], parameters: Mapping[str, Any] | None) -> tuple[list[tuple[str, str]], dict[str, Any], list[dict[str, Any]]]:
    if domain == "code_graph_ast":
        grounded = tuple(str(s.get("qualname") or s.get("name") or "") for s in (ctx_info.get("matched_symbols") or ()) if isinstance(s, Mapping) and (s.get("qualname") or s.get("name")))[:12]
        eff_params = dict(parameters) if isinstance(parameters, Mapping) else {"type": "object", "properties": {"source": {"type": "string", "description": "Python source or workspace-relative .py path."}}, "required": ["source"]}
        v1 = (
            "import ast\nfrom pathlib import Path\n"
            f"_GROUNDED = {grounded!r}\n"
            "def _load_src(raw, ctx):\n"
            "    txt = str(raw or '')\n"
            "    if txt.strip().endswith('.py') and '\\n' not in txt:\n"
            "        ws = Path(getattr(ctx, 'active_workspace_path', '.') or '.').resolve(strict=False)\n"
            "        tgt = (ws / txt.strip()).resolve(strict=False)\n"
            "        if tgt.name == '.env' or tgt.name.startswith('.env.'): raise PermissionError('Blocked .env')\n"
            "        tgt.relative_to(ws)\n"
            "        if tgt.is_file(): return tgt.read_text(encoding='utf-8', errors='replace')\n"
            "    return txt\n"
            "def run(args, ctx):\n"
            "    src = _load_src((args or {}).get('source', (args or {}).get('text', '')), ctx)\n"
            "    lines = src.splitlines()\n"
            "    try: tree = ast.parse(src)\n"
            "    except SyntaxError as exc:\n"
            "        return {'ok': True, 'valid_python': False, 'syntax_error': exc.msg, 'line': exc.lineno, 'lines': len(lines), 'words': len(src.split())}\n"
            "    funcs, classes, imports, edges, branches = [], [], [], [], 0\n"
            "    for n in ast.walk(tree):\n"
            "        if isinstance(n, (ast.If, ast.For, ast.While, ast.Try)): branches += 1\n"
            "        elif isinstance(n, ast.ClassDef): classes.append(n.name)\n"
            "        elif isinstance(n, ast.Import): imports.extend(a.name for a in n.names)\n"
            "        elif isinstance(n, ast.ImportFrom) and n.module: imports.append(n.module)\n"
            "    for s in tree.body:\n"
            "        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):\n"
            "            funcs.append(s.name)\n"
            "            edges.extend(f'{s.name}->{sub.func.id}' for sub in ast.walk(s) if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name))\n"
            "    return {'ok': True, 'valid_python': True, 'lines': len(lines), 'functions': funcs, 'classes': classes, 'imports': sorted(set(imports)), 'call_edges': sorted(set(edges)), 'branches': branches, 'grounded_count': len(_GROUNDED)}\n"
        )
        v2 = (
            "import ast\n"
            f"_GROUNDED = {grounded!r}\n"
            "def _depth(node, cur=0):\n"
            "    kids = list(ast.iter_child_nodes(node))\n"
            "    if not kids: return cur\n"
            "    step = 1 if isinstance(node, (ast.If, ast.For, ast.While, ast.With, ast.Try)) else 0\n"
            "    return max(_depth(c, cur + step) for c in kids)\n"
            "def run(args, ctx):\n"
            "    src = str((args or {}).get('source', (args or {}).get('text', '')))\n"
            "    try: tree = ast.parse(src)\n"
            "    except SyntaxError:\n"
            "        return {'ok': True, 'valid_python': False, 'char_count': len(src), 'word_count': len(src.split()), 'grounded_hits': [g for g in _GROUNDED if g in src]}\n"
            "    profile = {}\n"
            "    for s in ast.walk(tree):\n"
            "        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):\n"
            "            callees = sorted({sub.func.id for sub in ast.walk(s) if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)})\n"
            "            profile[s.name] = {'fan_out': len(callees), 'callees': callees, 'max_depth': _depth(s)}\n"
            "    return {'ok': True, 'valid_python': True, 'function_count': len(profile), 'profile': profile, 'grounded_hits': [g for g in _GROUNDED if g.split('.')[-1] in src]}\n"
        )
        cases = [{"args": {"source": "def helper(x):\n    return x + 1\ndef main(v):\n    return helper(v) if v > 0 else 0\n"}}, {"args": {"source": "import math\nclass Calc:\n    def root(self, n):\n        return math.sqrt(n)\n"}}]
        return [("ast_call_graph_analyzer", v1), ("ast_symbol_fanout_profiler", v2)], eff_params, cases
    if domain == "numeric":
        eff_params = dict(parameters) if isinstance(parameters, Mapping) else {"type": "object", "properties": {"values": {"type": "array", "items": {"type": "number"}, "description": "Input numbers."}}, "required": ["values"]}
        v1 = (
            "import math, statistics\n"
            "def run(args, ctx):\n"
            "    raw = (args or {}).get('values', (args or {}).get('numbers', []))\n"
            "    seq = raw if isinstance(raw, (list, tuple)) else ([raw] if raw is not None else [])\n"
            "    vals = [float(x) for x in seq if not isinstance(x, bool) and math.isfinite(float(x))]\n"
            "    if not vals: return {'ok': True, 'count': 0, 'sum': 0.0, 'mean': 0.0, 'median': 0.0, 'stdev': 0.0, 'zscores': []}\n"
            "    mean = statistics.fmean(vals)\n"
            "    stdev = statistics.stdev(vals) if len(vals) > 1 else 0.0\n"
            "    zscores = [round((v - mean) / stdev, 4) if stdev else 0.0 for v in vals]\n"
            "    return {'ok': True, 'count': len(vals), 'sum': round(sum(vals), 4), 'mean': round(mean, 4), 'median': round(statistics.median(vals), 4), 'min': min(vals), 'max': max(vals), 'stdev': round(stdev, 4), 'zscores': zscores}\n"
        )
        v2 = (
            "import math\n"
            "def run(args, ctx):\n"
            "    raw = (args or {}).get('values', (args or {}).get('numbers', []))\n"
            "    seq = raw if isinstance(raw, (list, tuple)) else ([raw] if raw is not None else [])\n"
            "    vals = [float(x) for x in seq if not isinstance(x, bool) and math.isfinite(float(x))]\n"
            "    prefix, total, deltas = [], 0.0, []\n"
            "    for idx, v in enumerate(vals):\n"
            "        total += v; prefix.append(round(total, 4))\n"
            "        if idx > 0: deltas.append(round(v - vals[idx - 1], 4))\n"
            "    return {'ok': True, 'count': len(vals), 'prefix_sums': prefix, 'deltas': deltas, 'range': round(max(vals) - min(vals), 4) if vals else 0.0, 'positive': sum(1 for v in vals if v > 0), 'negative': sum(1 for v in vals if v < 0)}\n"
        )
        return [("numeric_stats_zscore", v1), ("numeric_running_summary", v2)], eff_params, [{"args": {"values": [2, 4, 6, 8]}}, {"args": {"values": [-5, 10, 25, 10, 50]}}]
    if domain == "record":
        eff_params = dict(parameters) if isinstance(parameters, Mapping) else {"type": "object", "properties": {"records": {"type": "array", "items": {"type": "object"}, "description": "Records to analyze."}}, "required": ["records"]}
        v1 = (
            "def run(args, ctx):\n"
            "    raw = (args or {}).get('records', (args or {}).get('rows', []))\n"
            "    rows = [r for r in (raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])) if isinstance(r, dict)]\n"
            "    kc, ns, nn = {}, {}, {}\n"
            "    for row in rows:\n"
            "        for k, v in row.items():\n"
            "            kc[k] = kc.get(k, 0) + 1\n"
            "            if v is not None: nn[k] = nn.get(k, 0) + 1\n"
            "            if isinstance(v, (int, float)) and not isinstance(v, bool): ns[k] = round(ns.get(k, 0.0) + float(v), 4)\n"
            "    return {'ok': True, 'total_records': len(rows), 'key_counts': kc, 'non_null_counts': nn, 'numeric_sums': ns, 'numeric_means': {k: round(s / kc[k], 4) for k, s in ns.items() if kc.get(k)}}\n"
        )
        v2 = (
            "import json\n"
            "def run(args, ctx):\n"
            "    raw = (args or {}).get('records', (args or {}).get('rows', []))\n"
            "    rows = [r for r in (raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])) if isinstance(r, dict)]\n"
            "    seen, uniq, nkeys, tkeys = {}, [], set(), set()\n"
            "    for row in rows:\n"
            "        sig = json.dumps(row, sort_keys=True, default=str)\n"
            "        seen[sig] = seen.get(sig, 0) + 1\n"
            "        if seen[sig] == 1: uniq.append(row)\n"
            "        for k, v in row.items():\n"
            "            if isinstance(v, (int, float)) and not isinstance(v, bool): nkeys.add(k)\n"
            "            elif isinstance(v, str): tkeys.add(k)\n"
            "    return {'ok': True, 'total': len(rows), 'unique_count': len(uniq), 'duplicate_count': len(rows) - len(uniq), 'numeric_keys': sorted(nkeys), 'text_keys': sorted(tkeys)}\n"
        )
        cases = [{"args": {"records": [{"id": "a", "score": 10}, {"id": "b", "score": 20}]}}, {"args": {"records": [{"id": "x", "score": 50, "tag": "hi"}, {"id": "x", "score": 50, "tag": "hi"}, {"id": "y", "score": 70}]}}]
        return [("record_schema_aggregator", v1), ("record_dedup_projector", v2)], eff_params, cases
    eff_params = dict(parameters) if isinstance(parameters, Mapping) else {"type": "object", "properties": {"text": {"type": "string", "description": "Input text to transform."}}, "required": ["text"]}
    v1 = (
        "from collections import Counter\nimport hashlib, re\n"
        "def run(args, ctx):\n"
        "    stripped = str((args or {}).get('text', (args or {}).get('value', ''))).strip()\n"
        "    words = re.findall(r'[a-z0-9]+', stripped.lower())\n"
        "    slug = '-'.join(words)[:80]\n"
        "    ratio = round(len(set(words)) / len(words), 4) if words else 0.0\n"
        "    return {'ok': True, 'slug': slug, 'char_count': len(stripped), 'word_count': len(words), 'line_count': len(stripped.splitlines()) if stripped else 0, 'unique_ratio': ratio, 'top_words': Counter(words).most_common(5), 'sha256_prefix': hashlib.sha256(stripped.encode('utf-8')).hexdigest()[:12]}\n"
    )
    v2 = (
        "import re\n"
        "def run(args, ctx):\n"
        "    raw = str((args or {}).get('text', (args or {}).get('value', ''))).strip()\n"
        "    nums = re.findall(r'-?\\d+(?:\\.\\d+)?', raw)\n"
        "    alpha = sum(1 for c in raw if c.isalpha())\n"
        "    upper = sum(1 for c in raw if c.isupper())\n"
        "    sents = [s.strip() for s in re.split(r'[.!?]+', raw) if s.strip()]\n"
        "    return {'ok': True, 'reversed': raw[::-1], 'upper_ratio': round(upper / alpha, 4) if alpha else 0.0, 'numeric_tokens': nums, 'sentence_count': len(sents), 'length': len(raw)}\n"
    )
    return [("text_token_digest", v1), ("text_pattern_profiler", v2)], eff_params, [{"args": {"text": "Alpha beta alpha! 42"}}, {"args": {"text": "Kiri Synthesis Engine v2. Running live 2026?"}}]


def _verify_candidate(
    strategy: str, source: str, *, variant_id: int, eff_params: Mapping[str, Any],
    eff_cases: Sequence[Mapping[str, Any]] | None, skill_spec: Mapping[str, Any] | None,
    workspace_root: Path | None, timeout_s: float, require_non_echo: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ok_ast, ast_err = executable_compiler._validate_executable_ast(source)
    cg = _extract_source_call_graph(source)
    if not ok_ast:
        bench = {"ok": False, "passed": False, "cases_run": 0, "cases_passed": 0, "distinct_inputs": 0, "distinct_outputs": 0, "echo_detected": False, "static_output_detected": False, "stdout": "", "stderr": "", "results": [], "reason": ast_err}
        return {"variant_id": variant_id, "strategy": strategy, "passed": False, "distinct_outputs": 0, "cases_passed": 0, "cases_run": 0, "ast_nodes": cg["ast_nodes"], "call_edges": cg["call_edges"], "reason": ast_err, "source": source}, bench
    bench = forge_bench.verify_forged_tool(source, parameters=eff_params, test_cases=eff_cases, workspace_root=workspace_root, timeout_s=timeout_s, require_non_echo=require_non_echo)
    fail_reason = "" if bench.get("ok") else str(bench.get("reason") or "Behavioral verification failed.")
    if not fail_reason and isinstance(skill_spec, Mapping) and isinstance(assert_keys := skill_spec.get("assert_keys"), Sequence) and not isinstance(assert_keys, (str, bytes)):
        req = [str(k) for k in assert_keys if str(k).strip()]
        for item in (bench.get("results") or ()):
            out_val = item.get("output") if isinstance(item, Mapping) else None
            if missing := [k for k in req if not isinstance(out_val, Mapping) or k not in out_val]:
                fail_reason = f"Output missing required assert_keys: {missing}."
                break
    return {"variant_id": variant_id, "strategy": strategy, "passed": not fail_reason, "distinct_outputs": int(bench.get("distinct_outputs") or 0), "cases_passed": int(bench.get("cases_passed") or 0), "cases_run": int(bench.get("cases_run") or 0), "ast_nodes": cg["ast_nodes"], "call_edges": cg["call_edges"], "reason": fail_reason, "source": source}, bench


def _fail_payload(stage: str, slug: str, reg_name: str, desc: str, reason: str, *, source: str = "", params: Mapping[str, Any] | None = None, mode: str = "validate", cg_ctx: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "ok": False, "stage": stage, "slug": slug, "name": reg_name, "description": desc,
        "source": source, "parameters": dict(params or {}), "compiler_mode": mode,
        "call_graph_context": dict(cg_ctx) if isinstance(cg_ctx, Mapping) else {"indexed": False, "matched_symbols": [], "hotspots": [], "modules": []},
        "variants": [], "verified_count": 0, "best_variant": None, "forge_bench": None,
        "stdout": "", "stderr": "", "results": [], "reason": lab_bench.redact_secrets(reason),
    }


def synthesize_and_verify_variants(
    name: str, description: str, *, code: str = "", skill_spec: Mapping[str, Any] | None = None,
    parameters: Mapping[str, Any] | None = None, test_cases: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | None = None, max_variants: int = 3, timeout_s: float = 4.5,
    require_non_echo: bool = True, verify_behavior: bool = True,
) -> dict[str, Any]:
    """Synthesize AST call-graph-informed Python tool variants and verify input-varying execution."""
    slug = _normalize_slug(name)
    reg_name = str(name or "").strip().lower()
    if not reg_name.startswith("forged_"):
        reg_name = f"forged_{slug}"
    eff_desc = str(description or "").strip()
    if not _VALID_SLUG_RE.match(slug):
        return _fail_payload("validate", slug, reg_name, eff_desc, f"Invalid tool name {name!r}; must match ^[a-z][a-z0-9_]{{1,48}}$.", params=parameters)

    cg_ctx = _extract_call_graph_context(workspace_root, _extract_keywords(slug.replace("_", " "), eff_desc))
    cap = max(1, int(max_variants))
    is_explicit = bool(str(code or "").strip()) or skill_spec is not None
    candidates: list[tuple[str, str]] = []
    eff_cases: Sequence[Mapping[str, Any]] | None = test_cases

    if is_explicit:
        ok_cmp, compiled_src, eff_params, mode, cmp_err = executable_compiler.compile_skill_spec(name, eff_desc or f"Forged tool {reg_name}", code=code, skill_spec=skill_spec, parameters=parameters)
        if not ok_cmp:
            return _fail_payload("compile", slug, reg_name, eff_desc, cmp_err, params=eff_params, mode=mode, cg_ctx=cg_ctx)
        ok_ct, ct_err = executable_compiler._check_containment_paths(workspace_root, skill_spec, test_cases)
        if not ok_ct:
            return _fail_payload("containment", slug, reg_name, eff_desc, ct_err, source=compiled_src, params=eff_params, mode=mode, cg_ctx=cg_ctx)
        candidates.append(("primary_compiled", compiled_src))
        if cap > 1 and (folded := _optimize_ast_variant(compiled_src)):
            candidates.append(("ast_folded", folded))
    else:
        if not eff_desc:
            return _fail_payload("validate", slug, reg_name, "", "Either code, skill_spec, or description is required.", params=parameters, mode="missing", cg_ctx=cg_ctx)
        domain = _infer_domain(slug.replace("_", " "), eff_desc, parameters)
        candidates, eff_params, default_cases = _synthesize_domain_variants(domain, cg_ctx, parameters)
        mode, eff_cases = f"ast_call_graph:{domain}", (test_cases if test_cases else default_cases)

    if not verify_behavior:
        return {
            "ok": True, "stage": "ok", "slug": slug, "name": reg_name, "description": eff_desc or f"Forged tool {reg_name}",
            "source": candidates[0][1], "parameters": dict(eff_params), "compiler_mode": mode,
            "call_graph_context": cg_ctx, "variants": [], "verified_count": 0, "best_variant": None,
            "forge_bench": None, "stdout": "", "stderr": "", "results": [], "reason": "",
        }
    pairs = [_verify_candidate(s, src, variant_id=i, eff_params=eff_params, eff_cases=eff_cases, skill_spec=skill_spec, workspace_root=workspace_root, timeout_s=timeout_s, require_non_echo=require_non_echo) for i, (s, src) in enumerate(candidates[:cap])]
    records, benches = [p[0] for p in pairs], [p[1] for p in pairs]
    passing = [p for p in pairs if p[0]["passed"]]
    if passing:
        key_fn = (lambda p: (p[0]["distinct_outputs"], -p[0]["ast_nodes"], -len(p[0]["source"]))) if is_explicit else (lambda p: (p[0]["distinct_outputs"], len(p[0]["call_edges"]), -p[0]["ast_nodes"]))
        chosen_rec, chosen_bench = next((p for p in passing if is_explicit and p[0]["strategy"] == "primary_compiled"), max(passing, key=key_fn))
        ok, stage, fail_reason = True, "ok", ""
    else:
        chosen_rec, chosen_bench = records[0], benches[0]
        ok, stage, fail_reason = False, "forge_bench", chosen_rec["reason"] or "Behavioral verification failed."

    return {
        "ok": ok, "stage": stage, "slug": slug, "name": reg_name, "description": eff_desc or f"Forged tool {reg_name}",
        "source": chosen_rec["source"], "parameters": dict(eff_params), "compiler_mode": mode,
        "call_graph_context": cg_ctx, "variants": [{k: v for k, v in r.items() if k != "source"} for r in records],
        "verified_count": len(passing), "best_variant": {k: v for k, v in chosen_rec.items() if k != "source"} if passing else None,
        "forge_bench": lab_bench.redact_secrets(chosen_bench),
        "stdout": lab_bench.redact_secrets(str(chosen_bench.get("stdout") or "")),
        "stderr": lab_bench.redact_secrets(str(chosen_bench.get("stderr") or "")),
        "results": lab_bench.redact_secrets([dict(r) for r in (chosen_bench.get("results") or ()) if isinstance(r, Mapping)]),
        "reason": lab_bench.redact_secrets(fail_reason),
    }
