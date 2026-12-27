from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
from typing import Any

from core.tools.behavioral_compiler import _analyze_skill_ast
from core.tools.forge_bench import synthesize_behavioral_cases, verify_forged_tool
from core.tools.lab_bench import redact_secrets, run_lab_experiment

_WORD_RE = re.compile(r"[a-zA-Z0-9_]{3,}")
_PARAM_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_-]{0,47})\s*\}\}")
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "from", "into", "that", "this", "when", "then",
    "use", "run", "are", "was", "were", "will", "can", "all", "any", "not", "but",
})
_STRATEGY_HINTS: tuple[tuple[str, frozenset[str]], ...] = (
    ("numeric_pipeline", frozenset({"numeric", "number", "numbers", "stats", "stat", "average", "mean", "median", "sum", "scale", "offset", "threshold", "metric", "metrics", "outlier", "outliers", "percentile", "variance", "aggregate", "calculate", "compute", "math", "values"})),
    ("structured_filter", frozenset({"filter", "sort", "group", "records", "record", "rows", "row", "table", "json", "csv", "dedupe", "deduplicate", "distinct", "query", "select"})),
    ("code_diff_analyzer", frozenset({"diff", "git", "pytest", "ast", "code", "lint", "audit", "refactor", "traceback", "exception", "log", "logs", "error", "errors", "warning", "hunk"})),
)
_VALID_STRATEGIES: frozenset[str] = frozenset({"numeric_pipeline", "structured_filter", "code_diff_analyzer", "text_template_transformer"})


def _extract_directives(text: str) -> list[str]:
    parts: list[str] = []
    for raw in str(text or "").splitlines():
        line = re.sub(r"^\s*(?:[-*+]|\d+[.)]|#+)\s*", "", raw).strip()
        if len(line) >= 6:
            parts.append(line[:180])
    if not parts and str(text or "").strip():
        parts = [s.strip()[:180] for s in re.split(r"(?<=[.!?])\s+", str(text).strip()) if len(s.strip()) >= 6]
    return parts[:12] or ["Analyze the input and produce a verified structured result."]


def _extract_keywords(text: str, directives: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for tok in _WORD_RE.findall(" ".join([str(text or ""), *directives]).lower()):
        if tok not in _STOPWORDS and tok not in seen:
            seen.append(tok)
        if len(seen) >= 16:
            break
    return seen


def _extract_skill_meta(skill_or_genome: Mapping[str, Any] | str, skill_name: str = "") -> dict[str, Any]:
    if isinstance(skill_or_genome, Mapping):
        prompt = str(skill_or_genome.get("prompt_text") or skill_or_genome.get("instructions") or skill_or_genome.get("description") or "")
        desc, domain = str(skill_or_genome.get("description") or ""), str(skill_or_genome.get("domain") or "general").strip() or "general"
        name = str(skill_name or skill_or_genome.get("slug") or skill_or_genome.get("name") or "compiled-skill").strip()
        params = [str(p).strip() for p in (skill_or_genome.get("params") or ()) if str(p).strip()]
    else:
        prompt, desc, domain, name, params = str(skill_or_genome or ""), "", "general", str(skill_name or "compiled-skill").strip(), []
    for found in _PARAM_RE.findall(prompt):
        if found not in params:
            params.append(found)
    directives = _extract_directives(prompt)
    return {
        "name": name or "compiled-skill", "domain": domain, "description": desc, "prompt": prompt,
        "params": params, "directives": directives, "keywords": _extract_keywords(f"{name} {desc} {prompt}", directives),
    }


def classify_skill_strategy(skill_or_prompt: Mapping[str, Any] | str) -> str:
    """Classify a skill prompt or mapping into a concrete computational execution strategy."""
    meta = _extract_skill_meta(skill_or_prompt)
    tokens = set(_WORD_RE.findall(f"{meta['name']} {meta['domain']} {meta['description']} {meta['prompt']}".lower()))
    best_name, best_score = "text_template_transformer", 0
    for name, hints in _STRATEGY_HINTS:
        score = len(tokens & hints)
        if score > best_score:
            best_name, best_score = name, score
    return best_name


_BODY_TEMPLATES: dict[str, str] = {
    "numeric_pipeline": """def run(args, ctx):
    inp = dict(args or {})
    raw_seq = inp.get('values') if isinstance(inp.get('values'), (list, tuple)) else (inp.get('numbers') if isinstance(inp.get('numbers'), (list, tuple)) else inp.get('items'))
    if isinstance(raw_seq, (list, tuple)):
        nums = [float(x) for x in raw_seq if isinstance(x, (int, float)) and not isinstance(x, bool)]
    else:
        nums = [float(m) for m in re.findall(r'-?\\d+(?:\\.\\d+)?', str(inp.get('text') or inp.get('input') or inp.get('value') or ''))]
    num_or = lambda k, d: float(inp[k]) if isinstance(inp.get(k), (int, float)) and not isinstance(inp[k], bool) else d
    scale, offset, threshold = num_or('scale', 1.0), num_or('offset', 0.0), num_or('threshold', None)
    scaled = [round(v * scale + offset, 6) for v in nums]
    count, total = len(scaled), round(sum(scaled), 6)
    ordered = sorted(scaled)
    mid = count // 2
    median = (round((ordered[mid - 1] + ordered[mid]) / 2.0, 6) if count % 2 == 0 else ordered[mid]) if count else 0.0
    mean = round(total / count, 6) if count else 0.0
    above = [v for v in scaled if threshold is not None and v > threshold]
    return {
        'skill': SKILL_NAME, 'domain': DOMAIN, 'strategy': STRATEGY,
        'count': count, 'sum': total, 'mean': mean, 'median': median,
        'min': ordered[0] if count else 0.0, 'max': ordered[-1] if count else 0.0,
        'scaled': scaled, 'above_threshold': above,
        'rendered_summary': f'{SKILL_NAME}: count={count} sum={total} mean={mean} median={median}',
    }
""",
    "structured_filter": """def run(args, ctx):
    inp = dict(args or {})
    raw = inp.get('records') if isinstance(inp.get('records'), (list, tuple)) else (inp.get('rows') if isinstance(inp.get('rows'), (list, tuple)) else inp.get('items'))
    records = list(raw) if isinstance(raw, (list, tuple)) else []
    if not records and isinstance(inp.get('text'), str) and inp['text'].strip():
        lines = [ln.strip() for ln in inp['text'].splitlines() if ln.strip()]
        for ln in lines:
            if ln.startswith('{'):
                try: records.append(json.loads(ln)); continue
                except Exception: pass
            records.append(ln)
        if len(lines) >= 2 and ',' in lines[0] and not any(isinstance(r, dict) for r in records):
            hdr = [h.strip() for h in lines[0].split(',')]
            records = [dict(zip(hdr, [c.strip() for c in ln.split(',')])) for ln in lines[1:]]
    field, fval = str(inp.get('filter_field') or '').strip(), inp.get('filter_value')
    min_val = inp.get('min_value') if isinstance(inp.get('min_value'), (int, float)) and not isinstance(inp.get('min_value'), bool) else None
    query, filtered, seen = str(inp.get('query') or '').strip().lower(), [], set()
    for rec in records:
        fp = json.dumps(rec, sort_keys=True, default=str)
        if inp.get('dedupe', False) and fp in seen: continue
        keep = True
        if field and isinstance(rec, dict):
            rv = rec.get(field)
            if fval is not None and rv != fval: keep = False
            if min_val is not None and not (isinstance(rv, (int, float)) and not isinstance(rv, bool) and rv >= min_val): keep = False
        if keep and query and query not in fp.lower(): keep = False
        if keep: seen.add(fp); filtered.append(rec)
    sort_by = str(inp.get('sort_by') or '').strip()
    if sort_by and all(isinstance(r, dict) for r in filtered):
        filtered.sort(key=lambda r: (r.get(sort_by) is None, str(r.get(sort_by, ''))))
    keys = sorted({k for r in filtered if isinstance(r, dict) for k in r.keys()})
    return {
        'skill': SKILL_NAME, 'domain': DOMAIN, 'strategy': STRATEGY,
        'total_count': len(records), 'matched_count': len(filtered),
        'filtered': filtered, 'unique_keys': keys,
        'summary': f'{SKILL_NAME}: matched {len(filtered)}/{len(records)} record(s)',
    }
""",
    "code_diff_analyzer": """def run(args, ctx):
    inp = dict(args or {})
    raw = str(inp.get('diff') or inp.get('code') or inp.get('log') or inp.get('text') or '')
    lines = raw.splitlines()
    added = sum(1 for ln in lines if ln.startswith('+') and not ln.startswith('+++'))
    removed = sum(1 for ln in lines if ln.startswith('-') and not ln.startswith('---'))
    hunks = sum(1 for ln in lines if ln.startswith('@@'))
    defs = sum(1 for ln in lines if re.search(r'^\\+?\\s*(?:def|async\\s+def|class|import|from)\\b', ln))
    errors = sum(1 for ln in lines if re.search(r'(?i)\\b(?:error|fail|failed|failure|exception|traceback)\\b', ln))
    warnings = sum(1 for ln in lines if re.search(r'(?i)\\b(?:warn|warning|deprecated)\\b', ln))
    churn = added + removed
    risk = 'high' if (errors >= 2 or churn >= 20) else ('medium' if (errors >= 1 or churn >= 5 or warnings >= 2) else 'low')
    words = set(re.findall(r'[a-zA-Z0-9_]+', raw.lower()))
    matched_directives = [d for d in DIRECTIVES if any(k in d.lower() for k in words)] or list(DIRECTIVES[:2])
    return {
        'skill': SKILL_NAME, 'domain': DOMAIN, 'strategy': STRATEGY,
        'line_count': len(lines), 'added_lines': added, 'removed_lines': removed,
        'hunks': hunks, 'symbol_changes': defs, 'error_count': errors, 'warning_count': warnings,
        'churn': churn, 'risk_level': risk,
        'signals': {'has_errors': errors > 0, 'has_diff_hunks': hunks > 0, 'touches_symbols': defs > 0},
        'matched_directives': matched_directives,
    }
""",
    "text_template_transformer": """def run(args, ctx):
    inp = dict(args or {})
    rendered = str(inp.get('text') or inp.get('prompt') or inp.get('query') or inp.get('value') or '')
    missing = []
    for pname in REQUIRED_PARAMS:
        val = inp.get(pname)
        if val is None or str(val) == '':
            missing.append(pname)
        else:
            rendered = re.sub(r'\\{\\{\\s*' + re.escape(pname) + r'\\s*\\}\\}', str(val), rendered)
    words = re.findall(r'[a-zA-Z0-9_]+', rendered.lower())
    matched = [kw for kw in KEYWORDS if kw in words]
    urls = re.findall(r'https?://[^\\s]+', rendered)
    paths = re.findall(r'(?:[a-zA-Z0-9_.-]+/)+[a-zA-Z0-9_.-]+', rendered)
    limit_raw = inp.get('limit', inp.get('n', len(DIRECTIVES)))
    limit = max(1, min(len(DIRECTIVES), int(limit_raw))) if isinstance(limit_raw, (int, float)) and not isinstance(limit_raw, bool) else len(DIRECTIVES)
    selected = [d for d in DIRECTIVES if any(k in d.lower() for k in words)][:limit] or list(DIRECTIVES[:limit])
    seq = inp.get('values') if isinstance(inp.get('values'), (list, tuple)) else (inp.get('items') if isinstance(inp.get('items'), (list, tuple)) else [])
    nums = [float(x) for x in seq if isinstance(x, (int, float)) and not isinstance(x, bool)]
    num_sum = round(sum(nums), 6)
    num_mean = round(num_sum / len(nums), 6) if nums else 0.0
    coverage = round(len(matched) / len(KEYWORDS), 4) if KEYWORDS else 0.0
    score = round(coverage * 100.0 + len(words) * 0.5 + num_mean * 0.1 + len(selected), 4)
    return {
        'skill': SKILL_NAME, 'domain': DOMAIN, 'strategy': STRATEGY, 'rendered_prompt': rendered,
        'selected_directives': selected, 'matched_keywords': matched, 'word_count': len(words),
        'char_count': len(rendered), 'coverage_ratio': coverage, 'missing_params': missing,
        'urls': urls, 'paths': paths, 'numeric_sum': num_sum, 'numeric_mean': num_mean, 'score': score,
    }
""",
}


def compile_skill_to_python(skill_or_genome: Mapping[str, Any] | str, *, skill_name: str = "", strategy: str | None = None) -> tuple[str, str]:
    """Compile a skill definition or prompt genome into verified-syntax executable Python."""
    if isinstance(skill_or_genome, Mapping):
        for key in ("python_source", "source_code"):
            raw_src = skill_or_genome.get(key)
            if isinstance(raw_src, str) and raw_src.strip():
                ast.parse(raw_src, filename="<compiled_skill>")
                return redact_secrets(raw_src), "custom_python"
    meta = _extract_skill_meta(skill_or_genome, skill_name=skill_name)
    resolved = strategy if strategy in _VALID_STRATEGIES else classify_skill_strategy(skill_or_genome)
    header = (
        f"import json\nimport re\n\nSKILL_NAME = {meta['name']!r}\nDOMAIN = {meta['domain']!r}\n"
        f"STRATEGY = {resolved!r}\nDIRECTIVES = {meta['directives']!r}\n"
        f"KEYWORDS = {meta['keywords']!r}\nREQUIRED_PARAMS = {meta['params']!r}\n\n"
    )
    source = redact_secrets(header + _BODY_TEMPLATES[resolved])
    ast.parse(source, filename="<compiled_skill>")
    return source, resolved


def build_behavioral_cases(skill_entry: Mapping[str, Any] | None = None, *, strategy: str | None = None, parameters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Build strategy-tailored multi-input behavioral verification cases."""
    if isinstance(parameters, Mapping) and isinstance(parameters.get("properties"), Mapping) and parameters["properties"]:
        cases = synthesize_behavioral_cases(parameters)
        if len(cases) >= 2:
            return cases
    entry = skill_entry if isinstance(skill_entry, Mapping) else {}
    resolved, meta = strategy or classify_skill_strategy(entry), _extract_skill_meta(entry)
    if resolved == "numeric_pipeline":
        cases = [{"args": {"values": [2, 4, 6], "scale": 1.0, "threshold": 3.0}}, {"args": {"values": [10, 20, 30, 40], "scale": 2.0, "offset": 1.0, "threshold": 25.0}}, {"args": {"text": "latency 5.5ms, p95 12.5ms, p99 24.0ms", "threshold": 10.0}}]
    elif resolved == "structured_filter":
        cases = [{"args": {"records": [{"id": 1, "score": 3}, {"id": 2, "score": 9}], "filter_field": "score", "min_value": 5}}, {"args": {"records": [{"id": 1, "score": 8}, {"id": 2, "score": 12}, {"id": 3, "score": 4}], "filter_field": "score", "min_value": 6, "sort_by": "id"}}, {"args": {"text": "id,name\n1,alpha\n2,beta\n3,alpha", "query": "alpha"}}]
    elif resolved == "code_diff_analyzer":
        cases = [{"args": {"diff": "@@ -1,2 +1,3 @@\n-x = 1\n+x = 2\n+def helper():\n+    return x"}}, {"args": {"diff": "@@ -10,4 +10,6 @@\n-old = 0\n+new = 1\n+class Runner:\n+    pass\nERROR: pytest failed\nWARNING: deprecated"}}, {"args": {"text": "clean run without issues"}}]
    else:
        kw_phrase = " ".join(meta["keywords"][:4]) if meta["keywords"] else "verify pytest diff"
        cases = [{"args": {"text": "quick alpha check", "values": [2, 4, 6], "n": 1}}, {"args": {"text": f"detailed verification run for {kw_phrase} and regression suite", "values": [10, 20, 30, 40], "n": 3}}, {"args": {"text": f"edge probe {meta['keywords'][0] if meta['keywords'] else 'target'}", "values": [1.5, 2.5], "n": 2}}]
    for idx, case in enumerate(cases):
        for pname in meta["params"]:
            case["args"].setdefault(pname, f"{pname}_v{idx + 1}")
    return cases


def _output_rows_for_lab(results: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for res in results:
        out = res.get("output")
        row: dict[str, Any] = {
            "case_index": int(res.get("index", len(rows))),
            "passed": bool(res.get("passed", False)),
            "output_fingerprint": json.dumps(out, sort_keys=True, ensure_ascii=False, default=str) if out is not None else "",
        }
        if isinstance(out, Mapping):
            row.update({str(k): v for k, v in out.items() if isinstance(v, (int, float, bool, str)) or v is None})
        rows.append(row)
    return rows


def verify_synthesized_skill(skill_entry: Mapping[str, Any] | str, *, source: str | None = None, test_cases: Sequence[Mapping[str, Any]] | None = None, evolver: Any = None, domain: str | None = None, workspace_root: Path | None = None, timeout_s: float = 4.0) -> dict[str, Any]:
    """Compile a skill to executable Python, run AST + ForgeBench + LabBench checks, and return a redacted report."""
    merged: dict[str, Any] = dict(skill_entry) if isinstance(skill_entry, Mapping) else {"name": str(skill_entry), "instructions": str(skill_entry)}
    slug = str(merged.get("slug") or merged.get("name") or "compiled-skill").strip() or "compiled-skill"
    eff_domain = str(domain or merged.get("domain") or "general").strip() or "general"
    merged["slug"], merged["domain"] = slug, eff_domain
    if evolver is not None and callable(getattr(evolver, "get_champion", None)):
        champ = evolver.get_champion(eff_domain)
        if isinstance(champ, Mapping):
            merged["champion_generation"], merged["champion_fitness"] = champ.get("generation"), champ.get("fitness_score")
            cp, ep = str(champ.get("prompt_text") or "").strip(), str(merged.get("prompt_text") or merged.get("instructions") or "").strip()
            merged["prompt_text"] = f"{cp}\n{ep}".strip() if (cp and ep) else (cp or ep)
    if isinstance(source, str) and source.strip():
        compiled_source, resolved_strategy = redact_secrets(source), "custom_python"
    else:
        compiled_source, resolved_strategy = compile_skill_to_python(merged, skill_name=slug)
    ast_info = _analyze_skill_ast(compiled_source)
    if not ast_info.get("ok"):
        reason = str(ast_info.get("reason") or "AST verification failed.")
        low = reason.lower()
        return redact_secrets({
            "ok": False, "verified": False, "slug": slug, "domain": eff_domain, "strategy": resolved_strategy,
            "compiled_source": compiled_source, "ast_analysis": ast_info,
            "cases_run": 0, "cases_passed": 0, "distinct_inputs": 0, "distinct_outputs": 0,
            "echo_detected": "echo" in low,
            "static_output_detected": any(tok in low for tok in ("static", "constant", "does not reference", "empty/pass")),
            "results": [], "lab_bench": {}, "reason": reason,
        })
    cases = list(test_cases) if test_cases else build_behavioral_cases(merged, strategy=resolved_strategy, parameters=merged.get("parameters"))
    ws_root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd().resolve()
    bench = verify_forged_tool(compiled_source, test_cases=cases, workspace_root=ws_root, timeout_s=timeout_s, require_non_echo=True)
    rows = _output_rows_for_lab(bench.get("results") or ())
    lab_bench: dict[str, Any] = {}
    if rows:
        lab_bench["profile"] = run_lab_experiment("profile", workspace_root=ws_root, data=rows, timeout_s=min(2.0, timeout_s))
    if bench.get("passed") and rows:
        lab_bench["property"] = run_lab_experiment(
            "property", workspace_root=ws_root, data=rows, timeout_s=min(2.0, timeout_s),
            checks=[
                {"name": "non_null_output", "op": "non_null", "field": "output_fingerprint"},
                {"name": "distinct_outputs", "op": "unique", "field": "output_fingerprint"},
            ],
        )
    verified = bool(bench.get("passed")) and (not lab_bench.get("property") or bool(lab_bench["property"].get("all_passed")))
    return redact_secrets({
        "ok": verified, "verified": verified, "slug": slug, "domain": eff_domain, "strategy": resolved_strategy,
        "compiled_source": compiled_source, "ast_analysis": ast_info,
        "cases_run": int(bench.get("cases_run") or 0), "cases_passed": int(bench.get("cases_passed") or 0),
        "distinct_inputs": int(bench.get("distinct_inputs") or 0), "distinct_outputs": int(bench.get("distinct_outputs") or 0),
        "echo_detected": bool(bench.get("echo_detected")), "static_output_detected": bool(bench.get("static_output_detected")),
        "results": list(bench.get("results") or ()), "lab_bench": lab_bench, "reason": str(bench.get("reason") or ""),
    })


def compile_and_persist_skill(skill_entry: Mapping[str, Any] | str, *, skill_dir: Path | None = None, source: str | None = None, test_cases: Sequence[Mapping[str, Any]] | None = None, evolver: Any = None, domain: str | None = None, workspace_root: Path | None = None, timeout_s: float = 4.0) -> dict[str, Any]:
    """Verify a compiled skill and persist its secret-redacted Python script when verified."""
    report = verify_synthesized_skill(
        skill_entry, source=source, test_cases=test_cases, evolver=evolver,
        domain=domain, workspace_root=workspace_root, timeout_s=timeout_s,
    )
    if report.get("verified") and skill_dir is not None:
        out_path = Path(skill_dir) / "scripts" / "compiled_skill.py"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(redact_secrets(str(report.get("compiled_source") or "")), encoding="utf-8")
        report["compiled_path"] = str(out_path)
    return report
