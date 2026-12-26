from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Final

from core.tools.lab_bench import redact_secrets
from core.tools.workspace import build_sanitized_subprocess_env, hidden_window_creationflags

_SENTINEL: Final[str] = "__FORGE_BENCH_JSON__="
_ENVELOPE_KEYS: Final[frozenset[str]] = frozenset({"ok", "status", "success", "tool", "name", "message"})
_MIN_TIMEOUT_S: Final[float] = 0.1
_MAX_TIMEOUT_S: Final[float] = 4.9

_SUBPROCESS_HARNESS: Final[str] = r"""
import asyncio, builtins, contextlib, importlib.util, inspect, io, json, os, sys, traceback
from pathlib import Path
from types import SimpleNamespace

SENTINEL = "__FORGE_BENCH_JSON__="
mod_path, cases_path = Path(sys.argv[1]), Path(sys.argv[2])
ws_root = Path(sys.argv[3]).resolve(strict=False)
mod_dir = mod_path.resolve(strict=False).parent

def _check_path(raw):
    if not isinstance(raw, (str, os.PathLike)): return
    p = Path(raw)
    if "\x00" in str(p): raise PermissionError("Path contains null byte.")
    resolved = (p if p.is_absolute() else (ws_root / p)).resolve(strict=False)
    if resolved.name == ".env" or resolved.name.startswith(".env."):
        raise PermissionError(f"Access to .env file is blocked: {resolved.name}")
    for allowed in (ws_root, mod_dir):
        try:
            resolved.relative_to(allowed); return
        except ValueError: pass
    raise PermissionError(f"Path escapes contained workspace root: {raw}")

def _to_jsonable(val):
    try:
        json.dumps(val, ensure_ascii=False); return val
    except (TypeError, ValueError):
        return repr(val)

def main():
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location("_kiri_forge_bench_mod", str(mod_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not create module spec for {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    run_fn = getattr(mod, "run", None)
    if not callable(run_fn):
        raise AssertionError("Module does not export a callable `run(args, ctx)` function.")
    is_async = inspect.iscoroutinefunction(run_fn)
    orig_builtin_open, orig_io_open = builtins.open, io.open
    def _guarded_open(file, *args, **kwargs):
        _check_path(file)
        return orig_builtin_open(file, *args, **kwargs)
    ctx, results = SimpleNamespace(active_workspace_path=str(ws_root)), []
    for idx, case in enumerate(cases):
        case_args = dict(case.get("args") or {})
        out_buf, err_buf = io.StringIO(), io.StringIO()
        entry = {"index": idx, "args": _to_jsonable(case_args), "ok": False, "output": None, "stdout": "", "stderr": "", "error": ""}
        try:
            builtins.open = io.open = _guarded_open
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                raw_out = asyncio.run(run_fn(case_args, ctx)) if is_async else run_fn(case_args, ctx)
            entry["ok"], entry["output"] = True, _to_jsonable(raw_out)
        except Exception as exc:
            entry["ok"], entry["error"] = False, f"{type(exc).__name__}: {exc}"
            err_buf.write(traceback.format_exc())
        finally:
            builtins.open, io.open = orig_builtin_open, orig_io_open
            entry["stdout"], entry["stderr"] = out_buf.getvalue(), err_buf.getvalue()
        results.append(entry)
    sys.stdout.write(SENTINEL + json.dumps({"results": results}, ensure_ascii=False) + "\n")

if __name__ == "__main__":
    main()
"""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(value)


def _validate_source(source: str) -> tuple[bool, str]:
    src = str(source or "")
    if not src.strip():
        return False, "Skill source must not be empty."
    try:
        tree = ast.parse(src, filename="<forged_skill>")
    except SyntaxError as exc:
        return False, f"SyntaxError at line {exc.lineno}: {exc.msg}"
    has_run = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "run"
        for n in tree.body
    )
    if not has_run:
        return False, "Forged skill must define a top-level `def run(args, ctx)` or `async def run(args, ctx)` function."
    return True, ""


def _sample_values_for_schema(prop: Mapping[str, Any]) -> tuple[Any, Any]:
    enum_vals = prop.get("enum")
    if isinstance(enum_vals, list):
        non_null = [v for v in enum_vals if v is not None]
        if len(non_null) >= 2:
            return non_null[0], non_null[1]
        if len(non_null) == 1:
            return non_null[0], non_null[0]
    raw_type = prop.get("type")
    if isinstance(raw_type, list):
        raw_type = next((t for t in raw_type if t != "null"), "string")
    typ = str(raw_type or "string").strip().lower()
    samples: dict[str, tuple[Any, Any]] = {
        "integer": (3, 17),
        "number": (2.5, 14.75),
        "boolean": (True, False),
        "array": ([1, 2, 3], [10, 20, 30, 40]),
        "object": ({"a": 1}, {"b": 2, "c": 3}),
    }
    return samples.get(typ, ("alpha_sample", "beta two three 789"))


def synthesize_behavioral_cases(parameters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Deterministically synthesize two differing input cases from a JSON Schema parameters mapping."""
    props = parameters.get("properties") if isinstance(parameters, Mapping) else None
    if not isinstance(props, Mapping) or not props:
        return [{"args": {"value": "alpha_probe", "n": 3}}, {"args": {"value": "beta_probe_42", "n": 17}}]
    case_a: dict[str, Any] = {}
    case_b: dict[str, Any] = {}
    for key, raw_prop in props.items():
        val_a, val_b = _sample_values_for_schema(raw_prop if isinstance(raw_prop, Mapping) else {})
        case_a[str(key)], case_b[str(key)] = val_a, val_b
    if _canonical(case_a) == _canonical(case_b):
        case_b = {**case_b, "__forge_bench_alt__": 1}
    return [{"args": case_a}, {"args": case_b}]


def is_echo_output(input_args: Mapping[str, Any], output: Any) -> bool:
    """Return True when `output` trivially echoes `input_args` without real transformation."""
    inp = dict(input_args or {})
    if inp and output == inp:
        return True
    if len(inp) == 1 and output == next(iter(inp.values())):
        return True
    if isinstance(output, Mapping):
        payload = {k: v for k, v in output.items() if str(k) not in _ENVELOPE_KEYS}
        if not payload or (inp and payload == inp):
            return True
        if len(payload) == 1:
            sole_out = next(iter(payload.values()))
            if (inp and sole_out == inp) or (len(inp) == 1 and sole_out == next(iter(inp.values()))):
                return True
    return False


def _normalize_cases(test_cases: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in (test_cases or ()):
        if not isinstance(item, Mapping):
            continue
        if isinstance(item.get("args"), Mapping):
            rec: dict[str, Any] = {"args": dict(item["args"])}
            for k in ("expected", "expect_contains"):
                if k in item:
                    rec[k] = item[k]
            normalized.append(rec)
        else:
            normalized.append({"args": dict(item)})
    return normalized


def _base_report(reason: str, *, cases_run: int = 0, distinct_inputs: int = 0, stdout: str = "", stderr: str = "") -> dict[str, Any]:
    return {
        "ok": False, "passed": False, "cases_run": cases_run, "cases_passed": 0,
        "distinct_inputs": distinct_inputs, "distinct_outputs": 0, "echo_detected": False,
        "static_output_detected": False, "stdout": stdout, "stderr": stderr, "results": [], "reason": reason,
    }


def execute_forged_skill(
    source: str,
    test_cases: Sequence[Mapping[str, Any]],
    *,
    workspace_root: Path | None = None,
    timeout_s: float = 4.5,
    require_non_echo: bool = True,
) -> dict[str, Any]:
    """Execute forged Python skill source against differing inputs inside LabBench containment."""
    t0 = time.monotonic()
    eff_timeout = max(_MIN_TIMEOUT_S, min(_MAX_TIMEOUT_S, float(timeout_s or 4.5)))

    def _finish(payload: dict[str, Any]) -> dict[str, Any]:
        payload["duration_ms"] = int((time.monotonic() - t0) * 1000)
        return redact_secrets(payload)

    ok_src, src_err = _validate_source(source)
    if not ok_src:
        return _finish(_base_report(src_err))

    cases = _normalize_cases(test_cases)
    distinct_inputs = len({_canonical(c["args"]) for c in cases})
    if len(cases) < 2 or distinct_inputs < 2:
        return _finish(_base_report("Behavioral verification requires at least 2 differing input test cases.", cases_run=len(cases), distinct_inputs=distinct_inputs))

    env = build_sanitized_subprocess_env(extra_env={"PYTHONNOUSERSITE": "1"}, scrub_assistant_keys_only=True)
    with tempfile.TemporaryDirectory(prefix="kiri_forge_bench_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        mod_path, cases_path = tmp_dir / "forged_skill.py", tmp_dir / "cases.json"
        mod_path.write_text(str(source), encoding="utf-8")
        cases_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        ws_dir = Path(workspace_root).resolve(strict=False) if workspace_root is not None else tmp_dir
        ws_dir.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-c", _SUBPROCESS_HARNESS, str(mod_path), str(cases_path), str(ws_dir)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=eff_timeout, cwd=str(ws_dir), env=env, **hidden_window_creationflags())
        except subprocess.TimeoutExpired:
            return _finish(_base_report(f"Forged skill execution timed out after {eff_timeout:.2f}s.", cases_run=len(cases), distinct_inputs=distinct_inputs))
        except Exception as exc:
            return _finish(_base_report(f"ForgeBench harness error: {exc}", cases_run=len(cases), distinct_inputs=distinct_inputs))

    sentinel_line, non_sentinel = "", []
    for line in (proc.stdout or "").splitlines():
        if line.startswith(_SENTINEL):
            sentinel_line = line[len(_SENTINEL):]
        else:
            non_sentinel.append(line)
    raw_stderr = proc.stderr or ""
    if proc.returncode != 0 or not sentinel_line:
        return _finish(_base_report(f"Skill subprocess failed (exit={proc.returncode}).", cases_run=len(cases), distinct_inputs=distinct_inputs, stdout="\n".join(non_sentinel), stderr=raw_stderr))

    try:
        case_results = list(json.loads(sentinel_line).get("results") or ())
    except json.JSONDecodeError as exc:
        return _finish(_base_report(f"Invalid ForgeBench harness output: {exc}", cases_run=len(cases), distinct_inputs=distinct_inputs, stdout="\n".join(non_sentinel), stderr=raw_stderr))

    cases_passed, echo_detected = 0, False
    out_fps: set[str] = set()
    captured_out = list(non_sentinel)
    captured_err = [raw_stderr] if raw_stderr else []
    failures: list[str] = []
    for idx, res in enumerate(case_results):
        spec = cases[idx] if idx < len(cases) else {"args": {}}
        if res.get("stdout"):
            captured_out.append(str(res["stdout"]))
        if res.get("stderr"):
            captured_err.append(str(res["stderr"]))
        case_ok, case_out = bool(res.get("ok")), res.get("output")
        if case_ok and "expected" in spec and case_out != spec["expected"]:
            case_ok, res["error"] = False, f"Expected {spec['expected']!r}, got {case_out!r}."
        if case_ok and "expect_contains" in spec:
            needle = str(spec["expect_contains"])
            if needle not in (_canonical(case_out) + "\n" + str(res.get("stdout") or "")):
                case_ok, res["error"] = False, f"Output/stdout missing expected substring {needle!r}."
        if case_ok:
            cases_passed += 1
            out_fps.add(_canonical(case_out))
            if is_echo_output(spec["args"], case_out):
                echo_detected, res["echo"] = True, True
        else:
            failures.append(f"case[{idx}]: {res.get('error') or 'failed'}")
        res["passed"] = case_ok

    distinct_outputs = len(out_fps)
    static_detected = cases_passed >= 2 and distinct_outputs < 2
    passed = cases_passed == len(cases) and cases_passed >= 2
    reason = ""
    if not passed:
        reason = "; ".join(failures) or "One or more behavioral test cases failed."
    elif require_non_echo and echo_detected:
        passed, reason = False, "Echo-only skill output detected; run() must transform inputs."
    elif require_non_echo and static_detected:
        passed, reason = False, "Static/constant output detected across differing inputs; run() must depend on inputs."

    return _finish({
        "ok": passed, "passed": passed, "cases_run": len(case_results), "cases_passed": cases_passed,
        "distinct_inputs": distinct_inputs, "distinct_outputs": distinct_outputs,
        "echo_detected": echo_detected, "static_output_detected": static_detected,
        "stdout": "\n".join(captured_out).strip(), "stderr": "\n".join(captured_err).strip(),
        "results": case_results, "reason": reason,
    })


def verify_forged_tool(
    source: str,
    *,
    parameters: Mapping[str, Any] | None = None,
    test_cases: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | None = None,
    timeout_s: float = 4.5,
    require_non_echo: bool = True,
) -> dict[str, Any]:
    """Verify a forged tool by executing it against explicit or synthesized differing inputs."""
    cases = list(test_cases) if test_cases else synthesize_behavioral_cases(parameters)
    report = execute_forged_skill(
        source, cases, workspace_root=workspace_root, timeout_s=timeout_s, require_non_echo=require_non_echo,
    )
    report["stdout"] = redact_secrets(str(report.get("stdout") or ""))
    report["stderr"] = redact_secrets(str(report.get("stderr") or ""))
    report["results"] = redact_secrets(list(report.get("results") or ()))
    return redact_secrets(report)
