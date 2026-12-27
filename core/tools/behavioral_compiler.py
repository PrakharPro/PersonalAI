"""Behavioral skill compiler and AST/execution verifier for ToolForge.

Lives in the canonical ``core/tools/`` package to avoid shadowing
``core/skills.py``. Validates both the static AST structure and real
input-varying execution behavior (via ``forge_bench``) before a forged
skill is allowed to register in ``ToolForge``.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
import time
from typing import Any

from core.tools import forge_bench
from core.tools.lab_bench import redact_secrets

_BRANCH_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.IfExp,
    ast.ListComp,
    ast.DictComp,
    ast.SetComp,
    ast.GeneratorExp,
)


def _is_constant_expr(node: ast.AST | None) -> bool:
    if node is None or isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_constant_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            _is_constant_expr(k) and _is_constant_expr(v)
            for k, v in zip(node.keys, node.values)
        )
    return False


def _strip_docstrings(body: Sequence[ast.stmt]) -> list[ast.stmt]:
    out: list[ast.stmt] = []
    for stmt in body:
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        out.append(stmt)
    return out


def _analyze_skill_ast(source: str) -> dict[str, Any]:
    """Statically inspect skill source for a real, input-referencing ``run()`` entry point."""
    src = str(source or "")
    base: dict[str, Any] = {
        "ok": False,
        "is_async": False,
        "references_args": False,
        "branch_count": 0,
        "call_count": 0,
        "reason": "",
    }
    if not src.strip():
        return {**base, "reason": "Skill source must not be empty."}
    try:
        tree = ast.parse(src, filename="<behavioral_skill>")
    except SyntaxError as exc:
        return {**base, "reason": f"SyntaxError at line {exc.lineno}: {exc.msg}"}

    run_node = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run"
        ),
        None,
    )
    if run_node is None:
        return {
            **base,
            "reason": "Behavioral skill must define a top-level `def run(args, ctx)` or `async def run(args, ctx)` function.",
        }

    is_async = isinstance(run_node, ast.AsyncFunctionDef)
    params = list(run_node.args.posonlyargs) + list(run_node.args.args)
    if len(params) < 1:
        return {
            **base,
            "is_async": is_async,
            "reason": "Skill `run()` must accept at least one input parameter (`args`).",
        }
    first_param = params[0].arg

    body = _strip_docstrings(run_node.body)
    if not body or all(isinstance(stmt, ast.Pass) for stmt in body):
        return {
            **base,
            "is_async": is_async,
            "reason": "Skill `run()` must contain real logic, not an empty/pass stub.",
        }

    if len(body) == 1 and isinstance(body[0], ast.Return):
        ret_val = body[0].value
        if _is_constant_expr(ret_val):
            return {
                **base,
                "is_async": is_async,
                "reason": "Skill `run()` returns a static constant literal without computation.",
            }
        if isinstance(ret_val, ast.Name) and ret_val.id == first_param:
            return {
                **base,
                "is_async": is_async,
                "references_args": True,
                "reason": "Skill `run()` directly echoes its input parameter without transformation.",
            }

    branch_count = 0
    call_count = 0
    references_args = False
    for node in ast.walk(run_node):
        if isinstance(node, _BRANCH_NODES):
            branch_count += 1
        elif isinstance(node, ast.Call):
            call_count += 1
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == first_param:
            references_args = True

    if not references_args:
        return {
            **base,
            "is_async": is_async,
            "branch_count": branch_count,
            "call_count": call_count,
            "reason": f"Skill `run()` does not reference its input parameter `{first_param}`.",
        }

    return {
        "ok": True,
        "is_async": is_async,
        "references_args": references_args,
        "branch_count": branch_count,
        "call_count": call_count,
        "reason": "",
    }


def verify_skill_execution(
    source: str,
    *,
    parameters: Mapping[str, Any] | None = None,
    test_cases: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | None = None,
    timeout_s: float = 4.5,
    require_non_echo: bool = True,
) -> dict[str, Any]:
    """Verify a skill via static AST inspection and input-varying isolated execution."""
    t0 = time.monotonic()
    ast_info = _analyze_skill_ast(source)
    if not ast_info.get("ok"):
        return redact_secrets(
            {
                "ok": False,
                "verified": False,
                "stage": "ast_analysis",
                "ast_analysis": ast_info,
                "cases_run": 0,
                "cases_passed": 0,
                "distinct_inputs": 0,
                "distinct_outputs": 0,
                "echo_detected": False,
                "static_output_detected": False,
                "stdout": "",
                "stderr": "",
                "results": [],
                "reason": str(ast_info.get("reason") or "AST verification failed."),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
        )

    cases = list(test_cases) if test_cases else forge_bench.synthesize_behavioral_cases(parameters)
    report = forge_bench.execute_forged_skill(
        source,
        cases,
        workspace_root=workspace_root,
        timeout_s=timeout_s,
        require_non_echo=require_non_echo,
    )

    distinct_inputs = int(report.get("distinct_inputs") or 0)
    distinct_outputs = int(report.get("distinct_outputs") or 0)
    echo_detected = bool(report.get("echo_detected"))
    static_detected = bool(report.get("static_output_detected"))

    verified = bool(report.get("ok")) and distinct_inputs >= 2
    reason = str(report.get("reason") or "")
    if verified and require_non_echo:
        if echo_detected:
            verified = False
            reason = "Echo-only skill output detected; run() must transform inputs."
        elif static_detected or distinct_outputs < 2:
            verified = False
            reason = "Static/constant output detected across differing inputs; run() must vary with inputs."

    return redact_secrets(
        {
            "ok": verified,
            "verified": verified,
            "stage": "verified" if verified else "behavioral_execution",
            "ast_analysis": ast_info,
            "cases_run": int(report.get("cases_run") or 0),
            "cases_passed": int(report.get("cases_passed") or 0),
            "distinct_inputs": distinct_inputs,
            "distinct_outputs": distinct_outputs,
            "echo_detected": echo_detected,
            "static_output_detected": static_detected,
            "stdout": str(report.get("stdout") or ""),
            "stderr": str(report.get("stderr") or ""),
            "results": list(report.get("results") or ()),
            "reason": reason,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
    )
