from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
from typing import Any

from core.tools.forge_bench import synthesize_behavioral_cases, verify_forged_tool
from core.tools.lab_bench import redact_secrets, run_lab_experiment

_WORD_RE = re.compile(r"[a-zA-Z0-9_]{3,}")
_PARAM_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_-]{0,47})\s*\}\}")
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "from", "into", "that", "this", "when", "then",
    "use", "run", "are", "was", "were", "will", "can", "all", "any", "not", "but",
})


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


def compile_prompt_to_skill_source(
    skill_or_genome: Mapping[str, Any] | str,
    *,
    skill_name: str = "",
) -> str:
    """Compile a PromptEvolverEngine genome or skill definition into executable Python source."""
    if isinstance(skill_or_genome, Mapping):
        for key in ("python_source", "source_code"):
            raw_src = skill_or_genome.get(key)
            if isinstance(raw_src, str) and raw_src.strip():
                ast.parse(raw_src, filename="<compiled_skill>")
                return raw_src
        prompt = str(skill_or_genome.get("prompt_text") or skill_or_genome.get("instructions") or skill_or_genome.get("description") or "")
        domain = str(skill_or_genome.get("domain") or "general").strip() or "general"
        name = str(skill_name or skill_or_genome.get("slug") or skill_or_genome.get("name") or "compiled-skill").strip()
        params = [str(p).strip() for p in (skill_or_genome.get("params") or ()) if str(p).strip()]
    else:
        prompt = str(skill_or_genome or "")
        domain = "general"
        name = str(skill_name or "compiled-skill").strip()
        params = []
    for found in _PARAM_RE.findall(prompt):
        if found not in params:
            params.append(found)
    directives = _extract_directives(prompt)
    keywords = _extract_keywords(prompt, directives)
    source = (
        "import re\n\n"
        f"SKILL_NAME = {name!r}\n"
        f"DOMAIN = {domain!r}\n"
        f"DIRECTIVES = {directives!r}\n"
        f"KEYWORDS = {keywords!r}\n"
        f"REQUIRED_PARAMS = {params!r}\n\n"
        "def run(args, ctx):\n"
        "    inp = dict(args or {})\n"
        "    raw_text = str(inp.get('text') or inp.get('prompt') or inp.get('query') or inp.get('value') or '')\n"
        "    rendered = raw_text\n"
        "    missing = []\n"
        "    for pname in REQUIRED_PARAMS:\n"
        "        val = inp.get(pname)\n"
        "        if val is None or str(val) == '':\n"
        "            missing.append(pname)\n"
        "        else:\n"
        "            rendered = re.sub(r'\\{\\{\\s*' + re.escape(pname) + r'\\s*\\}\\}', str(val), rendered)\n"
        "    tokens = re.findall(r'[a-zA-Z0-9_]+', rendered.lower())\n"
        "    matched = [kw for kw in KEYWORDS if kw in tokens]\n"
        "    limit_raw = inp.get('limit', inp.get('n', len(DIRECTIVES)))\n"
        "    limit = max(1, min(len(DIRECTIVES), int(limit_raw))) if isinstance(limit_raw, (int, float)) and not isinstance(limit_raw, bool) else len(DIRECTIVES)\n"
        "    selected = [d for d in DIRECTIVES if any(k in d.lower() for k in tokens)][:limit] or list(DIRECTIVES[:limit])\n"
        "    seq = inp.get('values') if isinstance(inp.get('values'), (list, tuple)) else (inp.get('items') if isinstance(inp.get('items'), (list, tuple)) else (inp.get('numbers') if isinstance(inp.get('numbers'), (list, tuple)) else []))\n"
        "    nums = [float(x) for x in seq if isinstance(x, (int, float)) and not isinstance(x, bool)]\n"
        "    num_sum = round(sum(nums), 6)\n"
        "    num_mean = round(num_sum / len(nums), 6) if nums else 0.0\n"
        "    coverage = round(len(matched) / len(KEYWORDS), 4) if KEYWORDS else 0.0\n"
        "    score = round(coverage * 100.0 + len(tokens) * 0.5 + num_mean * 0.1 + len(selected), 4)\n"
        "    return {\n"
        "        'skill': SKILL_NAME, 'domain': DOMAIN, 'rendered_prompt': rendered,\n"
        "        'selected_directives': selected, 'matched_keywords': matched,\n"
        "        'word_count': len(tokens), 'char_count': len(rendered), 'coverage_ratio': coverage,\n"
        "        'missing_params': missing, 'item_count': len(seq), 'unique_count': len({repr(x) for x in seq}),\n"
        "        'numeric_sum': num_sum, 'numeric_mean': num_mean, 'score': score,\n"
        "    }\n"
    )
    ast.parse(source, filename="<compiled_skill>")
    return source


def build_verification_cases(
    skill_entry: Mapping[str, Any] | None = None,
    *,
    parameters: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build differing multi-shape behavioral verification cases for a synthesized skill."""
    if isinstance(parameters, Mapping) and isinstance(parameters.get("properties"), Mapping) and parameters["properties"]:
        cases = synthesize_behavioral_cases(parameters)
        if len(cases) >= 2:
            return cases
    entry = skill_entry if isinstance(skill_entry, Mapping) else {}
    raw_text = str(entry.get("prompt_text") or entry.get("instructions") or entry.get("description") or "")
    kws = _extract_keywords(raw_text, _extract_directives(raw_text))
    kw_phrase = " ".join(kws[:4]) if kws else "verify pytest diff"
    params = [str(p).strip() for p in (entry.get("params") or ()) if str(p).strip()]
    base_cases = [
        {"args": {"text": "quick alpha check", "values": [2, 4, 6], "n": 1}},
        {"args": {"text": f"detailed verification run for {kw_phrase} and regression suite", "values": [10, 20, 30, 40], "n": 3}},
        {"args": {"text": f"edge probe {kws[0] if kws else 'target'}", "values": [1.5, 2.5], "n": 2}},
    ]
    for idx, case in enumerate(base_cases):
        for pname in params:
            case["args"][pname] = f"{pname}_v{idx + 1}"
    return base_cases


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
            for k, v in out.items():
                if isinstance(v, (int, float, bool, str)) or v is None:
                    row[str(k)] = v
        rows.append(row)
    return rows


def verify_synthesized_skill(
    skill_entry: Mapping[str, Any] | str,
    *,
    source: str | None = None,
    test_cases: Sequence[Mapping[str, Any]] | None = None,
    evolver: Any = None,
    domain: str | None = None,
    workspace_root: Path | None = None,
    timeout_s: float = 4.0,
) -> dict[str, Any]:
    """Synthesize (or accept) Python skill code, run varying-input verification, and profile via LabBench."""
    merged: dict[str, Any] = dict(skill_entry) if isinstance(skill_entry, Mapping) else {"name": str(skill_entry), "instructions": str(skill_entry)}
    slug = str(merged.get("slug") or merged.get("name") or "compiled-skill").strip() or "compiled-skill"
    eff_domain = str(domain or merged.get("domain") or "general").strip() or "general"
    merged["slug"], merged["domain"] = slug, eff_domain
    if evolver is not None and callable(getattr(evolver, "get_champion", None)):
        champ = evolver.get_champion(eff_domain)
        if isinstance(champ, Mapping):
            merged["champion_generation"] = champ.get("generation")
            merged["champion_fitness"] = champ.get("fitness_score")
            champ_prompt = str(champ.get("prompt_text") or "").strip()
            existing_prompt = str(merged.get("prompt_text") or merged.get("instructions") or "").strip()
            merged["prompt_text"] = f"{champ_prompt}\n{existing_prompt}".strip() if (champ_prompt and existing_prompt) else (champ_prompt or existing_prompt)
    compiled_source = source if (isinstance(source, str) and source.strip()) else compile_prompt_to_skill_source(merged, skill_name=slug)
    cases = list(test_cases) if test_cases else build_verification_cases(merged, parameters=merged.get("parameters"))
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
        "ok": verified, "verified": verified, "slug": slug, "domain": eff_domain,
        "compiled_source": compiled_source, "cases_run": int(bench.get("cases_run") or 0),
        "cases_passed": int(bench.get("cases_passed") or 0), "distinct_inputs": int(bench.get("distinct_inputs") or 0),
        "distinct_outputs": int(bench.get("distinct_outputs") or 0), "echo_detected": bool(bench.get("echo_detected")),
        "static_output_detected": bool(bench.get("static_output_detected")), "results": list(bench.get("results") or ()),
        "lab_bench": lab_bench, "reason": str(bench.get("reason") or ""),
    })
