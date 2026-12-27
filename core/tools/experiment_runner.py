"""Sandboxed lab bench experiment runner (canonical core/tools/ placement per Gate 7; wired by core/tools/lab_bench.py)."""

from __future__ import annotations

import ast
from collections.abc import Sequence
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from core.tools import venv_ast_signature_hook
from core.tools.workspace import build_sanitized_subprocess_env, hidden_window_creationflags


def _summarize_python_ast(source: str) -> tuple[dict[str, Any], str]:
    try:
        tree = ast.parse(source, filename="<experiment>")
    except SyntaxError as exc:
        return (
            {
                "valid_syntax": False,
                "functions": [],
                "classes": [],
                "imports": [],
                "line_count": len(source.splitlines()),
            },
            f"{exc.msg} (line {exc.lineno})",
        )
    functions: list[str] = []
    classes: list[str] = []
    imports: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node.name)
        elif isinstance(node, ast.ClassDef):
            classes.append(node.name)
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return (
        {
            "valid_syntax": True,
            "functions": functions[:40],
            "classes": classes[:40],
            "imports": sorted(set(imports))[:40],
            "line_count": len(source.splitlines()),
        },
        "",
    )


def _clamp_timeout(timeout_s: float, deadline: float | None, start: float) -> float:
    base = float(timeout_s or 3.0)
    if deadline is not None:
        return max(0.05, min(4.9, base, deadline - start))
    return max(0.05, min(4.9, base))


def _parse_stdout_json(stdout_text: str) -> Any:
    stripped = stdout_text.strip()
    if stripped and stripped[0] in "{[":
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return None
    return None


def _run_subprocess(
    target_py: Path,
    *,
    ws_root: Path,
    script_args: Sequence[str] | None,
    stdin_text: str,
    eff_timeout: float,
    cap: int,
) -> tuple[int, bool, str, str, str]:
    cmd = [sys.executable, str(target_py), *[str(a) for a in (script_args or ())]]
    env = build_sanitized_subprocess_env(
        extra_env={"PYTHONNOUSERSITE": "1"},
        scrub_assistant_keys_only=True,
    )
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text if stdin_text else None,
            capture_output=True,
            text=True,
            timeout=eff_timeout,
            cwd=str(ws_root),
            env=env,
            **hidden_window_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        out_raw = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
        err_raw = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or "")
        return -1, True, out_raw[:cap], err_raw[:cap], f"Experiment timed out after {eff_timeout:.2f}s."
    return int(proc.returncode), False, (proc.stdout or "")[:cap], (proc.stderr or "")[:cap], ""


def run_contained_experiment(
    workspace_root: Path,
    *,
    script_path: str | Path | None = None,
    code: str | None = None,
    script_args: Sequence[str] | None = None,
    stdin_text: str = "",
    venv_package: str = "",
    venv_symbol: str = "",
    venv_path: str | Path | None = None,
    timeout_s: float = 3.0,
    deadline: float | None = None,
    max_output_chars: int = 16_000,
) -> dict[str, Any]:
    """Execute a workspace-contained Python experiment with AST summary and optional venv introspection."""
    from core.tools.lab_bench import LabContainmentError, redact_secrets, resolve_contained_path

    t0 = time.monotonic()
    ws_root = Path(workspace_root).resolve(strict=False)
    if not ws_root.exists() or not ws_root.is_dir():
        raise FileNotFoundError(f"Workspace root directory not found: {ws_root}")

    cap = max(256, int(max_output_chars or 16_000))
    eff_timeout = _clamp_timeout(timeout_s, deadline, t0)

    venv_info: dict[str, Any] | None = None
    if venv_package or venv_symbol or venv_path is not None:
        venv_info = venv_ast_signature_hook.extract_venv_api_signatures(
            package=venv_package,
            symbol=venv_symbol,
            venv_path=venv_path if venv_path is not None else ws_root,
        )

    script_rel = "<inline>"
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if script_path is not None and str(script_path).strip():
            resolved = resolve_contained_path(ws_root, str(script_path))
            if resolved.suffix.lower() != ".py":
                raise LabContainmentError(f"Contained experiment only supports .py scripts, got: {resolved.name}")
            source = resolved.read_text(encoding="utf-8", errors="replace")
            script_rel = resolved.relative_to(ws_root).as_posix()
            target_py = resolved
        elif code is not None and str(code).strip():
            source = str(code)
            ast_summary, syntax_err = _summarize_python_ast(source)
            if syntax_err:
                return redact_secrets(
                    {
                        "ok": False,
                        "mode": "contained_experiment",
                        "script_rel": script_rel,
                        "exit_code": -1,
                        "timed_out": False,
                        "stdout": "",
                        "stderr": syntax_err,
                        "parsed_json": None,
                        "ast_summary": ast_summary,
                        "venv_introspection": venv_info,
                        "error": f"SyntaxError: {syntax_err}",
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }
                )
            temp_dir = tempfile.TemporaryDirectory(prefix="kiri_lab_exp_")
            target_py = Path(temp_dir.name) / "experiment.py"
            target_py.write_text(source, encoding="utf-8")
        else:
            raise ValueError("Either script_path or code must be provided for run_contained_experiment().")

        ast_summary, syntax_err = _summarize_python_ast(source)
        if syntax_err:
            return redact_secrets(
                {
                    "ok": False,
                    "mode": "contained_experiment",
                    "script_rel": script_rel,
                    "exit_code": -1,
                    "timed_out": False,
                    "stdout": "",
                    "stderr": syntax_err,
                    "parsed_json": None,
                    "ast_summary": ast_summary,
                    "venv_introspection": venv_info,
                    "error": f"SyntaxError: {syntax_err}",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            )

        rc, timed_out, stdout_s, stderr_s, timeout_err = _run_subprocess(
            target_py,
            ws_root=ws_root,
            script_args=script_args,
            stdin_text=stdin_text,
            eff_timeout=eff_timeout,
            cap=cap,
        )
        result: dict[str, Any] = {
            "ok": (rc == 0) and (not timed_out),
            "mode": "contained_experiment",
            "script_rel": script_rel,
            "exit_code": rc,
            "timed_out": timed_out,
            "stdout": stdout_s,
            "stderr": stderr_s,
            "parsed_json": _parse_stdout_json(stdout_s),
            "ast_summary": ast_summary,
            "venv_introspection": venv_info,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
        if timeout_err:
            result["error"] = timeout_err
        return redact_secrets(result)
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
