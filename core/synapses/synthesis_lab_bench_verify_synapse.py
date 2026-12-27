"""Verify-Before-Speak Lab Bench synapse for synthesized Python variants.

Executes synthesized variants from ``synthesis_executor`` across at least two
differing inputs, evaluates equivalence and falsification conditions via
``lab_bench``, and records compact falsification evidence in a bounded ledger.
"""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from core.cognition import synthesis_executor
from core.tools import lab_bench

_MAX_HISTORY: Final[int] = 64
_FALSIFICATION_HISTORY: deque[dict[str, Any]] = deque(maxlen=_MAX_HISTORY)


def _get_falsification_history(limit: int = 20) -> list[dict[str, Any]]:
    """Return up to ``limit`` most recent falsification ledger records (newest first)."""
    cap = max(0, int(limit))
    return [] if cap == 0 else list(reversed(list(_FALSIFICATION_HISTORY)[-cap:]))


def _clear_falsification_history() -> None:
    """Clear the in-memory falsification ledger."""
    _FALSIFICATION_HISTORY.clear()


def _scrub(value: Any) -> Any:
    """Apply both Lab Bench and Synthesis Executor secret redaction recursively."""
    val = lab_bench.redact_secrets(value)
    if isinstance(val, str):
        return synthesis_executor._redact_secrets(val)[0]
    if isinstance(val, dict):
        return {k: _scrub(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_scrub(v) for v in val]
    if isinstance(val, tuple):
        return tuple(_scrub(v) for v in val)
    return val


def _record_report(report: Mapping[str, Any]) -> None:
    _FALSIFICATION_HISTORY.append({
        "entry_func": str(report.get("entry_func") or ""),
        "variant_name": str(report.get("variant_name") or ""),
        "verified": bool(report.get("verified")),
        "falsified": bool(report.get("falsified")),
        "verdict": str(report.get("verdict") or "falsified"),
        "distinct_inputs": int(report.get("distinct_inputs") or 0),
        "distinct_outputs": int(report.get("distinct_outputs") or 0),
        "falsification_results": list(report.get("falsification_results") or ()),
    })


def _finding(kind: str, reason: str, **detail: Any) -> dict[str, Any]:
    return {"kind": kind, "reason": reason, **detail} if detail else {"kind": kind, "reason": reason}


def _case_signature(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    return repr((args, sorted(kwargs.items())))


def _perturb_value(val: Any) -> Any:
    if isinstance(val, bool):
        return not val
    if isinstance(val, int):
        return val + 7 if val >= 0 else -val + 3
    if isinstance(val, float):
        return val + 2.5 if val >= 0 else -val + 1.25
    if isinstance(val, str):
        return f"{val}_alt" if val else "alt_probe"
    if isinstance(val, list):
        return [*val, 1] if val else [1, 2]
    if isinstance(val, dict):
        return {**val, "_probe": 1}
    if isinstance(val, tuple):
        return (*val, 1) if val else (1, 2)
    return 1 if val is None else None


def _ensure_differing_cases(
    fn_node: ast.FunctionDef,
    test_cases: Sequence[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], int]:
    """Normalize cases, deduplicate inputs, and augment to >= 2 differing inputs when possible."""
    cases: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()
    for raw in test_cases or ():
        args, kwargs = tuple(raw.get("args") or ()), dict(raw.get("kwargs") or {})
        sig = _case_signature(args, kwargs)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        normalized: dict[str, Any] = {"args": args, "kwargs": kwargs}
        if "expected" in raw:
            normalized["expected"] = raw["expected"]
        cases.append(normalized)

    has_params = bool(fn_node.args.args or fn_node.args.kwonlyargs or fn_node.args.posonlyargs)
    if has_params and len(cases) < 2:
        candidates: list[dict[str, Any]] = []
        if cases:
            first = cases[0]
            candidates.append({
                "args": tuple(_perturb_value(v) for v in first["args"]),
                "kwargs": {k: _perturb_value(v) for k, v in first["kwargs"].items()},
            })
        for probe in synthesis_executor._auto_probe_cases(fn_node):
            candidates.append({"args": tuple(probe.get("args") or ()), "kwargs": dict(probe.get("kwargs") or {})})
        for cand in candidates:
            sig = _case_signature(cand["args"], cand["kwargs"])
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                cases.append(cand)
            if len(cases) >= 2:
                break
    return cases, len(seen_sigs)


def _finalize(
    *, ok: bool, verified: bool, entry_func: str, variant_name: str, findings: list[dict[str, Any]],
    reason: str, distinct_inputs: int = 0, distinct_outputs: int = 0,
    trace: list[dict[str, Any]] | None = None, prop_res: dict[str, Any] | None = None,
    profile_res: dict[str, Any] | None = None, stats_res: dict[str, Any] | None = None,
    claim_res: dict[str, Any] | None = None,
) -> dict[str, Any]:
    report = _scrub({
        "ok": ok, "verified": verified, "falsified": not verified,
        "verdict": "verified" if verified else "falsified",
        "entry_func": entry_func, "variant_name": variant_name, "cases_executed": len(trace or ()),
        "distinct_inputs": distinct_inputs, "distinct_outputs": distinct_outputs,
        "input_varying": distinct_inputs >= 2 and distinct_outputs >= 2,
        "falsification_results": findings, "execution_trace": list(trace or ()),
        "lab_property": prop_res, "lab_profile": profile_res,
        "lab_stats": stats_res, "claim_verification": claim_res, "reason": reason,
    })
    _record_report(report)
    report["recorded_history_count"] = len(_FALSIFICATION_HISTORY)
    return report


def _resolve_input(
    variant_or_result: Mapping[str, Any] | str | None,
    entry_func: str | None,
    baseline_code: str | None,
    test_cases: Sequence[Mapping[str, Any]] | None,
    timeout_s: float,
) -> tuple[str, str, str, str | None]:
    variant_code, variant_name, target_name = "", "unknown", str(entry_func or "").strip()
    eff_baseline = baseline_code
    if isinstance(variant_or_result, str):
        synth = synthesis_executor.synthesize_and_verify_variants(
            variant_or_result, entry_func=entry_func, test_cases=test_cases,
            timeout_s=timeout_s, run_lab_bench=False,
        )
        best = synth.get("best_variant")
        if isinstance(best, Mapping):
            variant_code, variant_name = str(best.get("code") or ""), str(best.get("name") or "best")
        target_name = str(entry_func or synth.get("entry_func") or target_name)
        eff_baseline = variant_or_result if eff_baseline is None else eff_baseline
    elif isinstance(variant_or_result, Mapping):
        if "best_variant" in variant_or_result:
            best = variant_or_result.get("best_variant")
            if isinstance(best, Mapping):
                variant_code, variant_name = str(best.get("code") or ""), str(best.get("name") or "best")
        else:
            variant_code = str(variant_or_result.get("code") or "")
            variant_name = str(variant_or_result.get("name") or "variant")
        target_name = str(entry_func or variant_or_result.get("entry_func") or target_name)
    return variant_code, variant_name, target_name, eff_baseline


def run_verified_variant(
    variant_or_result: Mapping[str, Any] | str | None = None,
    *,
    entry_func: str | None = None,
    baseline_code: str | None = None,
    test_cases: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | str | None = None,
    timeout_s: float = 1.0,
    verify_claims: bool = False,
    claims: Sequence[str] | None = None,
    belief_graph: Any = None,
    belief_db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute a synthesized variant in Lab Bench with >=2 differing inputs and record falsification evidence."""
    variant_code, variant_name, target_name, eff_baseline = _resolve_input(
        variant_or_result, entry_func, baseline_code, test_cases, timeout_s
    )
    if not variant_code.strip():
        return _finalize(ok=False, verified=False, entry_func=target_name, variant_name=variant_name,
                         findings=[_finding("missing_variant", "No synthesized variant code available to verify.")],
                         reason="Missing variant code.")

    safe_code, _ = synthesis_executor._redact_secrets(variant_code)
    try:
        tree = ast.parse(safe_code)
    except SyntaxError as exc:
        return _finalize(ok=False, verified=False, entry_func=target_name, variant_name=variant_name,
                         findings=[_finding("syntax_error", f"Syntax error: {exc.msg} (line {exc.lineno}).")],
                         reason=f"Syntax error in variant: {exc.msg}")

    safety_issues = synthesis_executor._validate_safe_ast(tree)
    if safety_issues:
        return _finalize(ok=False, verified=False, entry_func=target_name, variant_name=variant_name,
                         findings=[_finding("unsafe_ast", f"Unsafe AST rejected: {'; '.join(safety_issues[:4])}.")],
                         reason="Unsafe AST rejected.")

    fn_nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    target_fn = next((n for n in fn_nodes if n.name == target_name), None) if target_name else (fn_nodes[0] if fn_nodes else None)
    if target_fn is None:
        return _finalize(ok=False, verified=False, entry_func=target_name, variant_name=variant_name,
                         findings=[_finding("missing_entry_func", f"Entry function '{target_name or '<none>'}' not found.")],
                         reason="Entry function not found in variant.")
    target_name = target_fn.name

    cases, distinct_inputs = _ensure_differing_cases(target_fn, test_cases)
    findings: list[dict[str, Any]] = []
    if distinct_inputs < 2:
        findings.append(_finding("insufficient_input_variance", f"Only {distinct_inputs} distinct input(s) available; need >= 2."))

    try:
        variant_fn = synthesis_executor._compile_and_load(safe_code, target_name)
    except Exception as exc:
        return _finalize(ok=False, verified=False, entry_func=target_name, variant_name=variant_name,
                         findings=[_finding("compile_error", f"Variant compile/load failed: {exc}.")],
                         reason="Variant failed to compile or load.", distinct_inputs=distinct_inputs)

    base_results: list[tuple[bool, Any]] | None = None
    if eff_baseline:
        safe_base, _ = synthesis_executor._redact_secrets(eff_baseline)
        try:
            base_results = synthesis_executor._run_cases(
                synthesis_executor._compile_and_load(safe_base, target_name), cases, timeout_s
            )
        except Exception as exc:
            findings.append(_finding("baseline_compile_error", f"Baseline failed to load: {exc}."))

    var_results = synthesis_executor._run_cases(variant_fn, cases, timeout_s)
    trace_rows: list[dict[str, Any]] = []
    numeric_outputs: list[float] = []
    ok_outputs: set[str] = set()
    exec_errors = 0

    for idx, case in enumerate(cases):
        v_ok, v_val = var_results[idx]
        sig = _case_signature(tuple(case.get("args") or ()), dict(case.get("kwargs") or {}))
        err_msg = "" if v_ok else f"{type(v_val).__name__}: {v_val}"
        out_repr = repr(v_val) if v_ok else f"ERR:{type(v_val).__name__}"
        expected_ok, baseline_ok = True, True
        is_num = v_ok and isinstance(v_val, (int, float)) and not isinstance(v_val, bool)
        if not v_ok:
            exec_errors += 1
            findings.append(_finding("execution_error", f"Case {idx} raised {err_msg}", case_index=idx))
        else:
            ok_outputs.add(out_repr)
            if is_num:
                numeric_outputs.append(float(v_val))
        if "expected" in case:
            expected_ok = v_ok and v_val == case["expected"]
            if not expected_ok:
                findings.append(_finding("expected_mismatch", f"Case {idx} output {out_repr} != expected {case['expected']!r}", case_index=idx))
        if base_results is not None:
            b_ok, b_val = base_results[idx]
            baseline_ok = (v_val == b_val) if (b_ok and v_ok) else (not b_ok and not v_ok and type(b_val) is type(v_val))
            if not baseline_ok:
                findings.append(_finding("baseline_divergence", f"Case {idx} diverged from baseline ({out_repr} vs {b_val!r})", case_index=idx))
        trace_rows.append({
            "case_index": idx, "input_signature": sig, "ok": v_ok, "ok_str": "true" if v_ok else "false",
            "output_repr": out_repr, "output_type": type(v_val).__name__,
            "numeric_output": float(v_val) if is_num else None,
            "expected_matched_str": "true" if expected_ok else "false",
            "baseline_matched_str": "true" if baseline_ok else "false", "error": err_msg,
        })

    distinct_outputs = len(ok_outputs)
    if distinct_inputs >= 2 and distinct_outputs < 2 and exec_errors < len(cases):
        findings.append(_finding("constant_output_echo", f"Output did not vary across {distinct_inputs} differing inputs (distinct={distinct_outputs})."))

    ws_root = Path(workspace_root).resolve() if workspace_root is not None else Path.cwd().resolve()
    lab_timeout = max(0.05, min(4.9, float(timeout_s) * 2.0))
    prop_checks = [
        {"name": "variant_ok", "op": "in_set", "field": "ok_str", "values": ["true"]},
        {"name": "expected_match", "op": "in_set", "field": "expected_matched_str", "values": ["true"]},
        {"name": "baseline_match", "op": "in_set", "field": "baseline_matched_str", "values": ["true"]},
    ]
    prop_res = lab_bench.run_lab_experiment("property", workspace_root=ws_root, data=trace_rows, checks=prop_checks, timeout_s=lab_timeout)
    if not prop_res.get("ok") or not prop_res.get("all_passed"):
        findings.append(_finding("lab_property_violation", "Lab Bench property check failed for synthesized variant."))
    profile_res = lab_bench.run_lab_experiment("profile", workspace_root=ws_root, data=trace_rows, timeout_s=lab_timeout)
    stats_res = lab_bench.run_lab_experiment("stats", workspace_root=ws_root, values=numeric_outputs, timeout_s=lab_timeout) if len(numeric_outputs) >= 2 else None

    claim_res: dict[str, Any] | None = None
    if verify_claims or claims:
        try:
            claim_res = lab_bench.run_lab_experiment(
                "claim_verify", workspace_root=ws_root, generated_code=safe_code,
                claims=list(claims or ()), belief_graph=belief_graph, belief_db_path=belief_db_path, timeout_s=lab_timeout,
            )
        except lab_bench.LabContainmentError as exc:
            findings.append(_finding("claim_verification_blocked", str(exc)))

    verified = (not findings) and distinct_inputs >= 2 and distinct_outputs >= 2 and bool(prop_res.get("all_passed"))
    reason = f"Verified across {distinct_inputs} differing inputs with {distinct_outputs} distinct outputs." if verified else str(findings[0]["reason"])
    return _finalize(
        ok=True, verified=verified, entry_func=target_name, variant_name=variant_name, findings=findings,
        reason=reason, distinct_inputs=distinct_inputs, distinct_outputs=distinct_outputs,
        trace=trace_rows, prop_res=prop_res, profile_res=profile_res, stats_res=stats_res, claim_res=claim_res,
    )
