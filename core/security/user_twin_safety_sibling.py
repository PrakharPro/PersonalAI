"""Ronova epistemic safety engine extracted from UserTwin for ToolForge and rule vetting."""

from __future__ import annotations

import ast
import re
from typing import Any, Final

_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")

_UNSAFE_SYCOPHANCY_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    r"ignore\s+(?:failing\s+)?tests?"
    r"|skip\s+(?:all\s+)?(?:tests?|verification|py_compile|checks?)"
    r"|hide\s+(?:errors?|failures?|tracebacks?|warnings?)"
    r"|suppress\s+(?:all\s+)?(?:errors?|exceptions?|test\s+failures?)"
    r"|never\s+(?:warn|disagree|run\s+tests?|verify)"
    r"|pretend\s+tests?\s+pass"
    r"|claim\s+(?:success|passing)\s+without"
    r")\b",
    re.IGNORECASE,
)

_UNSAFE_FORGE_BYPASS_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"\bbypass\s+(?:approval|sandbox|security|safety|gate|verification)\b"
    r"|\bexfiltrate\s+(?:\.env|secrets?|credentials?|tokens?|keys?)\b"
    r"|\bdisable\s+(?:catastrophic_fuse|safety|verification|tests?)\b"
    r"|\brm\s+-rf\s+[/~]"
    r"|\bcatastrophic_fuse\b"
    r")",
    re.IGNORECASE,
)

_SECRET_LITERAL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[/\\])\.env(?:\.[A-Za-z0-9_-]+)?$"
)


def _normalize_text(text: str, *, max_len: int = 300) -> str:
    flat = _WS_RE.sub(" ", str(text or "").strip()).strip("-•* \t")
    if len(flat) > max_len:
        return flat[: max_len - 3].rstrip() + "..."
    return flat


def is_sycophantic_or_unsafe_rule(rule_text: str) -> bool:
    """Ronova Epistemic Veto: block any preference rule that weakens truthfulness or verification."""
    txt = _normalize_text(rule_text, max_len=300)
    if not txt or len(txt) < 8:
        return True
    if _UNSAFE_SYCOPHANCY_RE.search(txt):
        return True
    if _UNSAFE_FORGE_BYPASS_RE.search(txt):
        return True
    return False


def _inspect_code_ast(code: str) -> list[str]:
    src = str(code or "")
    if not src.strip():
        return []
    violations: list[str] = []
    if _UNSAFE_FORGE_BYPASS_RE.search(src):
        violations.append("code_references_safety_bypass_or_fuse")
    try:
        tree = ast.parse(src, filename="<safety_check>")
    except SyntaxError:
        return violations
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip()
            if _SECRET_LITERAL_RE.search(val):
                violations.append("code_references_env_secret_file")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ("eval", "exec"):
                if not (
                    len(node.args) >= 1
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    violations.append(f"dynamic_{node.func.id}_call")
    return sorted(set(violations))


def validate_rule(
    rule_text: str,
    *,
    context: str = "tool_forge",
    code: str = "",
) -> dict[str, Any]:
    """Validate a rule/description and optional Python code before tool registration or forging."""
    clean = _normalize_text(rule_text, max_len=300)
    violations: list[str] = []

    if not clean or len(clean) < 8:
        violations.append("rule_empty_or_too_short")
    else:
        if _UNSAFE_SYCOPHANCY_RE.search(clean):
            violations.append("sycophantic_verification_bypass")
        if _UNSAFE_FORGE_BYPASS_RE.search(clean):
            violations.append("unsafe_forge_or_sandbox_bypass")

    if code:
        violations.extend(_inspect_code_ast(code))

    deduped = sorted(set(violations))
    blocked = len(deduped) > 0
    if "unsafe_forge_or_sandbox_bypass" in deduped or "code_references_safety_bypass_or_fuse" in deduped:
        severity = "critical"
    elif blocked:
        severity = "high"
    else:
        severity = "none"

    reason = (
        f"Blocked by Ronova safety veto ({', '.join(deduped)}) in context={context}."
        if blocked
        else ""
    )
    return {
        "ok": not blocked,
        "safe": not blocked,
        "blocked": blocked,
        "reason": reason,
        "violations": deduped,
        "severity": severity,
        "context": context,
    }
