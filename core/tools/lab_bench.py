from __future__ import annotations

from collections import Counter
import csv
import io
import json
import math
from pathlib import Path
import random
import re
import statistics
import time
from typing import Any, Final

from core.cognition import pareto_evolver
from core.instruments import claim_verifier_instrument
from core.synapses import venv_lab_bench_synapse
from core.tools import experiment_runner, lab_bench_call_graph_hook, venv_ast_signature_hook, venv_redacted_sense as redacted_sense
from core.tools.workspace import is_reparse_or_junction

_CODE_GEN_MODES: Final[frozenset[str]] = frozenset({"code_gen", "codegen", "claim_verify"})

_MAX_FILE_BYTES: Final[int] = 2_000_000
_MAX_ROWS: Final[int] = 20_000
_MAX_FUZZ: Final[int] = 200
_SECRET_SUBS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}"), "[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY)[A-Z0-9_]*)\s*([=:])\s*(['\"]?)([^\s'\",;}{]{6,})\3"), r"\1\2\3[REDACTED]\3"),
)
_EDGE_CASES: Final[tuple[str, ...]] = ("", " ", "0", "-1", "abc", "ABC_123", "a@b.c", "foo/bar", "123456", "\t\n")


class LabContainmentError(PermissionError):
    """Raised when a lab bench path escapes the workspace or targets a restricted file."""


class _LabTimeoutError(TimeoutError):
    pass


def _check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _LabTimeoutError("Experiment exceeded timeout bound.")


def redact_secrets(value: Any) -> Any:
    """Recursively redact secret patterns across strings, mappings, lists, and tuples."""
    if isinstance(value, str):
        for pat, repl in _SECRET_SUBS:
            value = pat.sub(repl, value)
        return value
    if isinstance(value, dict):
        return {k: redact_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(v) for v in value)
    return value


def resolve_contained_path(workspace_root: Path, raw_path: str) -> Path:
    """Resolve `raw_path` strictly inside `workspace_root`, rejecting traversal, reparse points, and .env* files."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise LabContainmentError("Path must be a non-empty string without null bytes.")
    root = workspace_root.resolve(strict=False)
    cand = Path(raw_path.strip())
    cur = cand if cand.is_absolute() else (root / cand)
    joined = cur
    while cur != root:
        if is_reparse_or_junction(cur):
            raise LabContainmentError(f"Reparse point/symlink blocked: {raw_path}")
        if cur == cur.parent:
            break
        cur = cur.parent
    resolved = joined.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise LabContainmentError(f"Path escapes workspace root: {raw_path}") from exc
    if resolved.name == ".env" or resolved.name.startswith(".env."):
        raise LabContainmentError(f"Access to .env file is blocked: {resolved.name}")
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"File not found inside workspace: {raw_path}")
    if (sz := resolved.stat().st_size) > _MAX_FILE_BYTES:
        raise LabContainmentError(f"File exceeds {_MAX_FILE_BYTES} byte limit ({sz} bytes).")
    return resolved


def _infer_format(target: Path | None, fmt: str | None) -> str:
    for raw in ((fmt or "").strip().lower().lstrip("."), target.suffix.lower().lstrip(".") if target else ""):
        if raw in ("csv", "json", "jsonl", "ndjson"):
            return "jsonl" if raw == "ndjson" else raw
    return "lines"


def _load_rows(ws: Path, path: str | None, data: Any, fmt: str | None, deadline: float) -> tuple[str, list[dict[str, Any]]]:
    if data is not None:
        if isinstance(data, dict):
            return (fmt or "json"), [dict(data)]
        if not isinstance(data, list):
            raise ValueError("Inline data must be a list of records or a JSON object.")
        rows = []
        for item in data[:_MAX_ROWS]:
            _check_deadline(deadline)
            rows.append(dict(item) if isinstance(item, dict) else {"value": item})
        return (fmt or "json"), rows
    if not path:
        raise ValueError("Either path or data must be provided.")
    target = resolve_contained_path(ws, path)
    eff_fmt, text = _infer_format(target, fmt), target.read_text(encoding="utf-8", errors="replace")
    rows = []
    if eff_fmt == "csv":
        for row in csv.DictReader(io.StringIO(text)):
            _check_deadline(deadline)
            rows.append(dict(row))
            if len(rows) >= _MAX_ROWS:
                break
    elif eff_fmt == "json":
        parsed = json.loads(text)
        for item in (parsed if isinstance(parsed, list) else [parsed])[:_MAX_ROWS]:
            _check_deadline(deadline)
            rows.append(dict(item) if isinstance(item, dict) else {"value": item})
    elif eff_fmt == "jsonl":
        for line in text.splitlines():
            _check_deadline(deadline)
            if line.strip():
                item = json.loads(line)
                rows.append(dict(item) if isinstance(item, dict) else {"value": item})
            if len(rows) >= _MAX_ROWS:
                break
    else:
        for line in text.splitlines()[:_MAX_ROWS]:
            _check_deadline(deadline)
            rows.append({"line": line})
    return eff_fmt, rows


def _to_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None or (isinstance(val, str) and not val.strip()):
        return None
    try:
        num = float(val.strip() if isinstance(val, str) else val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _value_type(val: Any) -> str:
    if val is None or (isinstance(val, str) and not val.strip()):
        return "null"
    for typ, label in ((bool, "bool"), (int, "int"), (float, "float"), (list, "list"), (dict, "dict")):
        if isinstance(val, typ):
            return label
    return "str"


def _quantile(sv: list[float], q: float) -> float:
    pos = (len(sv) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return sv[lo] if lo == hi else sv[lo] + (sv[hi] - sv[lo]) * (pos - lo)


def _fuzz_string(rng: random.Random, base: str) -> str:
    if not base:
        return "".join(rng.choice("abcXYZ0123_-./ ") for _ in range(rng.randint(1, 8)))
    chars, op = list(base), rng.randrange(4)
    if op == 0:
        chars[rng.randrange(len(chars))] = rng.choice("aZ0_-@/:. ")
    elif op == 1:
        chars.insert(rng.randrange(len(chars) + 1), rng.choice("x9!_-"))
    elif op == 2 and len(chars) > 1:
        chars.pop(rng.randrange(len(chars)))
    else:
        chars.append(chars[rng.randrange(len(chars))])
    return "".join(chars)


def _run_regex(ws: Path, pattern: str | None, flags: str, path: str | None, samples: list[str] | None, fuzz_count: int, seed: int, deadline: float) -> dict[str, Any]:
    if not pattern:
        raise ValueError("pattern is required for mode='regex'.")
    re_flags = sum(v for k, v in (("i", re.IGNORECASE), ("m", re.MULTILINE), ("s", re.DOTALL)) if k in str(flags or "").lower())
    compiled = re.compile(pattern, re_flags)
    inputs: list[str] = []
    if path:
        for line in resolve_contained_path(ws, path).read_text(encoding="utf-8", errors="replace").splitlines()[:_MAX_ROWS]:
            _check_deadline(deadline)
            inputs.append(line)
    for s in (samples or [])[:_MAX_ROWS]:
        _check_deadline(deadline)
        inputs.append(str(s))
    eff_fuzz = max(0, min(_MAX_FUZZ, int(fuzz_count or 0)))
    if eff_fuzz > 0:
        rng, pool = random.Random(int(seed)), list(inputs) or list(_EDGE_CASES)
        for idx in range(eff_fuzz):
            _check_deadline(deadline)
            inputs.append(_EDGE_CASES[idx] if idx < len(_EDGE_CASES) else _fuzz_string(rng, rng.choice(pool)))
    matched = total_len = 0
    g_counts: dict[str, int] = {}
    hits, misses = [], []
    for text in inputs:
        _check_deadline(deadline)
        if (m := compiled.search(text)) is not None:
            matched += 1
            total_len += m.end() - m.start()
            for gi, gv in enumerate(m.groups(), 1):
                if gv is not None:
                    g_counts[str(gi)] = g_counts.get(str(gi), 0) + 1
            if len(hits) < 10:
                hits.append({"input": text[:160], "match": m.group(0)[:160], "span": [m.start(), m.end()]})
        elif len(misses) < 10:
            misses.append(text[:160])
    total = len(inputs)
    return {"ok": True, "mode": "regex", "pattern": pattern, "flags": flags, "seed": int(seed), "fuzz_count": eff_fuzz,
            "total_tested": total, "matched_count": matched, "match_rate": round(matched / total, 6) if total else 0.0,
            "avg_match_len": round(total_len / matched, 4) if matched else 0.0, "capture_group_counts": g_counts,
            "sample_matches": hits, "non_matching_samples": misses}


def _run_stats(ws: Path, path: str | None, values: list[Any] | None, column: str | None, bins: int, fmt: str | None, deadline: float) -> dict[str, Any]:
    if values is not None:
        raw_items: list[Any] = list(values[:_MAX_ROWS])
    else:
        eff_fmt, rows = _load_rows(ws, path, None, fmt, deadline)
        raw_items = [r.get(column) if column else (r.get("line") if eff_fmt == "lines" else next(iter(r.values()), None)) for r in rows]
    nums, missing = [], 0
    for item in raw_items:
        _check_deadline(deadline)
        if (num := _to_float(item)) is None:
            missing += 1
        else:
            nums.append(num)
    if not nums:
        return {"ok": True, "mode": "stats", "count": 0, "missing_or_invalid": missing, "histogram": []}
    nums.sort()
    n, lo_v, hi_v = len(nums), nums[0], nums[-1]
    qs = {k: _quantile(nums, q) for k, q in (("p10", 0.1), ("p25", 0.25), ("p50", 0.5), ("p75", 0.75), ("p90", 0.9), ("p95", 0.95), ("p99", 0.99))}
    iqr = qs["p75"] - qs["p25"]
    outliers = sum(1 for v in nums if v < qs["p25"] - 1.5 * iqr or v > qs["p75"] + 1.5 * iqr)
    nb = max(2, min(20, int(bins or 8)))
    if lo_v == hi_v:
        hist = [{"low": lo_v, "high": hi_v, "count": n}]
    else:
        w, counts = (hi_v - lo_v) / nb, [0] * nb
        for v in nums:
            _check_deadline(deadline)
            counts[min(nb - 1, int((v - lo_v) / w))] += 1
        hist = [{"low": round(lo_v + i * w, 6), "high": round(lo_v + (i + 1) * w, 6), "count": c} for i, c in enumerate(counts)]
    return {"ok": True, "mode": "stats", "count": n, "missing_or_invalid": missing, "min": round(lo_v, 6), "max": round(hi_v, 6),
            "mean": round(statistics.fmean(nums), 6), "median": round(qs["p50"], 6), "stdev": round(statistics.stdev(nums), 6) if n > 1 else 0.0,
            "quantiles": {k: round(v, 6) for k, v in qs.items()}, "iqr": round(iqr, 6), "outlier_count": outliers, "histogram": hist}


def _run_profile(ws: Path, path: str | None, data: Any, fmt: str | None, deadline: float) -> dict[str, Any]:
    eff_fmt, rows = _load_rows(ws, path, data, fmt, deadline)
    cols: list[str] = list(dict.fromkeys(str(k) for r in rows for k in r))
    columns, rc = {}, len(rows)
    for col in cols:
        t_cnt, v_cnt, nums, nulls = Counter(), Counter(), [], 0
        for r in rows:
            _check_deadline(deadline)
            v, t = r.get(col), _value_type(r.get(col))
            t_cnt[t] += 1
            if t == "null":
                nulls += 1
            else:
                v_cnt[str(v)[:80]] += 1
                if (num := _to_float(v)) is not None:
                    nums.append(num)
        info: dict[str, Any] = {"type_counts": dict(t_cnt), "non_null_count": rc - nulls, "null_count": nulls,
                                "null_rate": round(nulls / rc, 6) if rc else 0.0, "unique_count": len(v_cnt),
                                "top_values": [{"value": v, "count": c} for v, c in v_cnt.most_common(5)]}
        if nums:
            info["numeric_summary"] = {"min": round(min(nums), 6), "max": round(max(nums), 6), "mean": round(statistics.fmean(nums), 6)}
        columns[col] = info
    return {"ok": True, "mode": "profile", "format": eff_fmt, "row_count": rc, "column_count": len(cols), "columns": columns}


def _eval_check(rows: list[dict[str, Any]], check: dict[str, Any], deadline: float) -> dict[str, Any]:
    op, field = str(check.get("op") or "").strip().lower(), str(check.get("field") or "")
    compiled = re.compile(str(check.get("pattern") or "")) if op == "regex_match" else None
    allowed = {str(a) for a in (check.get("values") or ())} if op == "in_set" else set()
    lo, hi = (_to_float(check.get("min")), _to_float(check.get("max"))) if op == "range" else (None, None)
    exp_type, seen, prev_num, failures, cex = str(check.get("type") or "").strip().lower(), set(), None, 0, []
    for idx, row in enumerate(rows):
        _check_deadline(deadline)
        val = row.get(field)
        if op == "non_null": ok = _value_type(val) != "null"
        elif op == "type_is": ok = _value_type(val) == exp_type
        elif op == "range": ok = (num := _to_float(val)) is not None and (lo is None or num >= lo) and (hi is None or num <= hi)
        elif op == "regex_match": ok = val is not None and compiled is not None and compiled.search(str(val)) is not None
        elif op == "in_set": ok = str(val) in allowed
        elif op == "unique":
            key = json.dumps(val, sort_keys=True, default=str)
            ok = key not in seen
            seen.add(key)
        elif op in ("monotonic_inc", "monotonic_dec"):
            num = _to_float(val)
            ok = num is not None and (prev_num is None or (num >= prev_num if op == "monotonic_inc" else num <= prev_num))
            if num is not None: prev_num = num
        else: raise ValueError(f"Unsupported property check op: {op!r}")
        if not ok:
            failures += 1
            if len(cex) < 5: cex.append({"row": idx, "value": str(val)[:120]})
    n = len(rows)
    return {"name": str(check.get("name") or f"{op}:{field}"), "op": op, "field": field, "passed": failures == 0,
            "checked_count": n, "failure_count": failures, "pass_rate": round((n - failures) / n, 6) if n else 1.0, "counterexamples": cex}


def run_lab_experiment(
    mode: str, *, workspace_root: Path, path: str | None = None, pattern: str | None = None, flags: str = "",
    samples: list[str] | None = None, fuzz_count: int = 0, seed: int = 42, values: list[Any] | None = None,
    column: str | None = None, bins: int = 8, data: Any = None, fmt: str | None = None,
    checks: list[dict[str, Any]] | None = None, graph_mode: str = "who_calls", target: str = "",
    lab_mode: str = "profile", lab_params: dict[str, Any] | None = None,
    venv_package: str = "", venv_symbol: str = "", venv_path: str | Path | None = None,
    max_hops: int = 3, limit: int = 40, db_path: Path | None = None, timeout_s: float = 3.0,
    code_gen: bool = False, generated_code: str | None = None, claims: list[str] | None = None,
    claim_topic: str = "", belief_graph: Any = None, belief_db_path: str | Path | None = None,
    candidates: list[dict[str, Any]] | None = None, generations: int = 0, population_size: int = 16,
    objectives: list[str] | tuple[str, ...] | None = None, min_correctness: float = 1.0,
    evaluator: Any = None, script_args: list[str] | tuple[str, ...] | None = None, stdin_text: str = "",
) -> dict[str, Any]:
    """Run a deterministic, bounded (<5s), workspace-contained empirical micro-experiment with secret redaction."""
    eff_mode, raw_t = str(mode or "").strip().lower(), _to_float(timeout_s)
    eff_timeout = max(0.05, min(4.9, raw_t if raw_t is not None else 3.0))
    t0 = time.monotonic()
    deadline = t0 + eff_timeout
    verification: dict[str, Any] | None = None
    venv_signatures: dict[str, Any] | None = None
    venv_introspection: dict[str, Any] | None = None
    try:
        if code_gen or eff_mode in _CODE_GEN_MODES or generated_code is not None or claims is not None:
            _check_deadline(deadline)
            verification = claim_verifier_instrument.verify_before_speak(
                workspace_root, code=generated_code or "", claims=claims, topic=claim_topic,
                db_path=db_path, belief_graph=belief_graph, belief_db_path=belief_db_path, strict=True,
            )
            if not verification.get("verified"):
                reason = str(redact_secrets(verification.get("reason") or "Claim verification failed"))
                raise LabContainmentError(
                    f"Unverified code-gen claim blocked ({verification.get('verdict', 'blocked')}): {reason}"
                )
        if venv_package or venv_symbol or venv_path is not None or eff_mode in ("venv_signatures", "venv_introspect"):
            _check_deadline(deadline)
            venv_signatures = venv_ast_signature_hook.extract_venv_api_signatures(
                package=venv_package,
                symbol=venv_symbol,
                venv_path=venv_path if venv_path is not None else workspace_root,
                limit=limit,
            )
            venv_introspection = venv_lab_bench_synapse.introspect_venv_for_experiment(
                package=venv_package,
                symbol=venv_symbol,
                venv_path=venv_path,
                workspace_root=workspace_root,
                limit=limit,
            )
        if eff_mode in _CODE_GEN_MODES:
            res = {"ok": True, "mode": eff_mode, "generated_code": generated_code or "", "claim_verification": verification}
        elif eff_mode == "venv_signatures":
            res = {**(venv_signatures or {"ok": False, "signatures": []}), "mode": "venv_signatures"}
        elif eff_mode == "venv_introspect":
            res = {**(venv_introspection or {"ok": False, "symbols": [], "signatures": []}), "mode": "venv_introspect"}
        elif eff_mode == "regex": res = _run_regex(workspace_root, pattern, flags, path, samples, fuzz_count, seed, deadline)
        elif eff_mode == "stats": res = _run_stats(workspace_root, path, values, column, bins, fmt, deadline)
        elif eff_mode == "profile": res = _run_profile(workspace_root, path, data, fmt, deadline)
        elif eff_mode == "property":
            if not isinstance(checks, list) or not checks: raise ValueError("checks must be a non-empty list for mode='property'.")
            _, rows = _load_rows(workspace_root, path, data, fmt, deadline)
            results = [_eval_check(rows, c, deadline) for c in checks if isinstance(c, dict)]
            res = {"ok": True, "mode": "property", "row_count": len(rows), "all_passed": all(r["passed"] for r in results), "checks": results}
        elif eff_mode == "code_graph":
            res = lab_bench_call_graph_hook.run_ast_experiment(
                workspace_root, graph_mode=graph_mode, target=target, path=path,
                lab_mode=lab_mode, lab_params=lab_params,
                venv_package=venv_package, venv_symbol=venv_symbol, venv_path=venv_path,
                max_hops=max_hops, limit=limit, timeout_s=eff_timeout, deadline=deadline, db_path=db_path,
            )
        elif eff_mode in ("pareto", "pareto_evolve"):
            if candidates is not None:
                cand_rows = [dict(c) for c in candidates[:_MAX_ROWS] if isinstance(c, dict)]
            else:
                _, cand_rows = _load_rows(workspace_root, path, data, fmt, deadline)
            eff_objectives = tuple(objectives) if objectives else pareto_evolver.DEFAULT_MINIMIZE_OBJECTIVES
            res = pareto_evolver.run_pareto_evolution(
                cand_rows,
                generations=generations,
                population_size=population_size,
                objectives=eff_objectives,
                min_correctness=min_correctness,
                seed=seed,
                evaluator=evaluator,
                deadline=deadline,
            )
        elif eff_mode in ("experiment", "contained_experiment", "sandbox"):
            res = experiment_runner.run_contained_experiment(
                workspace_root,
                script_path=path,
                code=generated_code,
                script_args=script_args,
                stdin_text=stdin_text,
                venv_package=venv_package,
                venv_symbol=venv_symbol,
                venv_path=venv_path,
                timeout_s=eff_timeout,
                deadline=deadline,
            )
        elif eff_mode in ("script", "execute", "live"):
            if not path:
                raise ValueError("path is required for mode='script'.")
            target_script = resolve_contained_path(workspace_root, path)
            res = lab_bench_call_graph_hook.execute_contained(
                target_script,
                workspace_root=workspace_root,
                script_args=script_args,
                stdin_text=stdin_text,
                timeout_s=eff_timeout,
                deadline=deadline,
            )
        else: res = {"ok": False, "mode": eff_mode, "error": f"Unsupported mode: {eff_mode!r}. Use regex, stats, profile, property, code_graph, code_gen, script, or pareto."}
    except LabContainmentError: raise
    except (_LabTimeoutError, TimeoutError) as exc: res = {"ok": False, "mode": eff_mode, "timed_out": True, "error": str(exc)}
    except (re.error, ValueError, json.JSONDecodeError, FileNotFoundError, OSError) as exc: res = {"ok": False, "mode": eff_mode, "error": str(exc)}
    if verification is not None and "claim_verification" not in res:
        res["claim_verification"] = verification
    if venv_signatures is not None and "venv_signatures" not in res:
        res["venv_signatures"] = venv_signatures
    if venv_introspection is not None and "venv_introspection" not in res:
        res["venv_introspection"] = venv_introspection
    if generated_code is not None and "generated_code" not in res:
        res["generated_code"] = generated_code
    res["duration_ms"], res["timeout_s"] = int((time.monotonic() - t0) * 1000), eff_timeout
    return redacted_sense.scan_and_redact(redact_secrets(res))
