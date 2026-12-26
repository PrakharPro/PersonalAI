"""Regex and AST-based secret redaction for persisted Simulation Arena traces.

Stdlib-only (no password-manager or third-party dependencies).
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any

PLACEHOLDER_PRIVATE_KEY = "[REDACTED:PRIVATE_KEY]"
PLACEHOLDER_JWT = "[REDACTED:JWT]"
PLACEHOLDER_BEARER = "[REDACTED:BEARER_TOKEN]"
PLACEHOLDER_API_KEY = "[REDACTED:API_KEY]"
PLACEHOLDER_ENV = "[REDACTED:ENV_SECRET]"
PLACEHOLDER_PASSWORD = "[REDACTED:PASSWORD]"
PLACEHOLDER_SECRET = "[REDACTED:SECRET]"

_REDACTED_PREFIX = "[REDACTED:"

_PASSWORD_NAMES = frozenset({"password", "passwd", "pwd", "passphrase", "db_password", "user_password"})
_API_KEY_NAMES = frozenset({
    "api_key", "apikey", "x-api-key", "x_api_key", "openai_api_key",
    "anthropic_api_key", "google_api_key", "gemini_api_key", "aws_access_key_id",
})
_SECRET_NAMES = frozenset({
    "access_token", "auth_token", "refresh_token", "client_secret", "secret_key",
    "private_key", "aws_secret_access_key", "authorization", "bearer", "token", "secret",
})
_SENSITIVE_FIELD_NAMES = _PASSWORD_NAMES | _API_KEY_NAMES | _SECRET_NAMES

_BENIGN_VALUE_RE = re.compile(
    r"^(?:None|True|False|null|undefined|os\.environ\b.*|os\.getenv\b.*|env\.\w+.*|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED:[^\]]+\])$",
    re.IGNORECASE,
)

_FENCED_PY_RE = re.compile(r"(```(?:python|py)[ \t]*\r?\n)(.*?)(\r?\n```)", re.DOTALL | re.IGNORECASE)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(
    r"(?i)\b((?:Authorization\s*[:=]\s*)?Bearer\s+)([A-Za-z0-9._~+/=-]{8,})"
)
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,}"
    r")\b"
)
_ENV_ASSIGN_RE = re.compile(
    r"(?m)^(\s*(?:export\s+)?(?=[A-Z])[A-Z0-9_]*"
    r"(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL|CONNECTION_STRING)"
    r"[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s#\r\n]+))"
    r"(\s*(?:#.*)?)$"
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"([\"']?(?:api[_-]?key|apikey|x-api-key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|secret[_-]?key|aws_secret_access_key|secret|token)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_KV_PASSWORD_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])"
    r"([\"']?(?:password|passwd|pwd|passphrase)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_CLI_SECRET_RE = re.compile(
    r"(?i)(--(?:password|passwd|api-key|apikey|token|secret)(?:\s+|=))"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s]+))"
)


@dataclass(frozen=True)
class RedactionReport:
    """Summary of secrets redacted during a trace pass."""

    total_redactions: int
    categories: dict[str, int]


def _bump(stats: dict[str, int] | None, category: str) -> None:
    if stats is not None:
        stats[category] = stats.get(category, 0) + 1


def _normalize_name(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def _category_for_name(name: str) -> tuple[str, str] | None:
    norm = _normalize_name(name)
    if norm in _PASSWORD_NAMES or "password" in norm or norm.endswith("_passwd") or norm.endswith("_pwd"):
        return "password", PLACEHOLDER_PASSWORD
    if norm in _API_KEY_NAMES or norm.endswith("_api_key") or norm.endswith("_apikey"):
        return "api_key", PLACEHOLDER_API_KEY
    if norm in _SECRET_NAMES or norm.endswith(("_secret", "_secret_key", "_private_key", "_token")):
        return "secret", PLACEHOLDER_SECRET
    return None


def _is_skippable_value(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    if stripped.startswith(_REDACTED_PREFIX):
        return True
    if _BENIGN_VALUE_RE.match(stripped):
        return True
    return False


def _target_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _redact_python_ast(source: str, stats: dict[str, int] | None = None) -> str:
    """Replace string literal secrets assigned to sensitive names using Python's AST."""
    if not source.strip():
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source

    raw_bytes = source.encode("utf-8")
    lines = raw_bytes.splitlines(keepends=True)
    line_starts: list[int] = []
    offset = 0
    for line in lines:
        line_starts.append(offset)
        offset += len(line)

    def _span(node: ast.AST) -> tuple[int, int] | None:
        lineno = getattr(node, "lineno", None)
        col = getattr(node, "col_offset", None)
        end_lineno = getattr(node, "end_lineno", None)
        end_col = getattr(node, "end_col_offset", None)
        if lineno is None or col is None or end_lineno is None or end_col is None:
            return None
        if lineno < 1 or end_lineno < 1 or lineno > len(line_starts) or end_lineno > len(line_starts):
            return None
        return line_starts[lineno - 1] + col, line_starts[end_lineno - 1] + end_col

    replacements: dict[tuple[int, int], tuple[str, str]] = {}

    def _record(name: str | None, value_node: ast.expr | None) -> None:
        if not name or not isinstance(value_node, ast.Constant) or not isinstance(value_node.value, str):
            return
        cat_info = _category_for_name(name)
        if cat_info is None:
            return
        if _is_skippable_value(value_node.value):
            return
        span = _span(value_node)
        if span is not None and span not in replacements:
            replacements[span] = cat_info

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                _record(_target_name(tgt), node.value)
        elif isinstance(node, ast.AnnAssign):
            _record(_target_name(node.target), node.value)
        elif isinstance(node, ast.keyword):
            _record(node.arg, node.value)
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    _record(k.value, v)

    if not replacements:
        return source

    buf = bytearray(raw_bytes)
    last_start = len(buf) + 1
    for (start, end), (category, placeholder) in sorted(replacements.items(), key=lambda item: item[0][0], reverse=True):
        if end > last_start or start < 0 or end > len(buf):
            continue
        orig_frag = bytes(buf[start:end]).decode("utf-8", errors="ignore")
        quote = "'" if orig_frag.startswith("'") else '"'
        replacement = f"{quote}{placeholder}{quote}".encode("utf-8")
        buf[start:end] = replacement
        last_start = start
        _bump(stats, category)

    return buf.decode("utf-8")


def _replace_kv(match: re.Match[str], category: str, placeholder: str, stats: dict[str, int] | None) -> str:
    prefix = match.group(1)
    dq, sq, bare = match.group(2), match.group(3), match.group(4)
    val = dq if dq is not None else (sq if sq is not None else (bare or ""))
    if _is_skippable_value(val):
        return match.group(0)
    _bump(stats, category)
    if dq is not None:
        return f'{prefix}"{placeholder}"'
    if sq is not None:
        return f"{prefix}'{placeholder}'"
    return f"{prefix}{placeholder}"


def redact_text(text: str, *, stats: dict[str, int] | None = None) -> str:
    """Redact secrets from free-form text, config snippets, or Python code."""
    if not text:
        return text

    result = _redact_python_ast(text, stats)
    if result == text and "```" in text:
        result = _FENCED_PY_RE.sub(
            lambda m: f"{m.group(1)}{_redact_python_ast(m.group(2), stats)}{m.group(3)}",
            result,
        )

    def _sub_pem(_: re.Match[str]) -> str:
        _bump(stats, "private_key")
        return PLACEHOLDER_PRIVATE_KEY

    def _sub_jwt(_: re.Match[str]) -> str:
        _bump(stats, "jwt")
        return PLACEHOLDER_JWT

    def _sub_bearer(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "bearer_token")
        return f"{m.group(1)}{PLACEHOLDER_BEARER}"

    def _sub_provider(_: re.Match[str]) -> str:
        _bump(stats, "api_key")
        return PLACEHOLDER_API_KEY

    def _sub_env(m: re.Match[str]) -> str:
        prefix, dq, sq, bare, suffix = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if _is_skippable_value(val):
            return m.group(0)
        _bump(stats, "env_secret")
        if dq is not None:
            return f'{prefix}"{PLACEHOLDER_ENV}"{suffix}'
        if sq is not None:
            return f"{prefix}'{PLACEHOLDER_ENV}'{suffix}"
        return f"{prefix}{PLACEHOLDER_ENV}{suffix}"

    def _sub_url_cred(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "password")
        return f"{m.group(1)}{PLACEHOLDER_PASSWORD}{m.group(3)}"

    def _sub_cli(m: re.Match[str]) -> str:
        flag = m.group(1)
        cat = "password" if "pass" in flag.lower() else "api_key" if "api" in flag.lower() else "secret"
        placeholder = PLACEHOLDER_PASSWORD if cat == "password" else (PLACEHOLDER_API_KEY if cat == "api_key" else PLACEHOLDER_SECRET)
        return _replace_kv(m, cat, placeholder, stats)

    result = _PEM_RE.sub(_sub_pem, result)
    result = _ENV_ASSIGN_RE.sub(_sub_env, result)
    result = _JWT_RE.sub(_sub_jwt, result)
    result = _BEARER_RE.sub(_sub_bearer, result)
    result = _PROVIDER_KEY_RE.sub(_sub_provider, result)
    result = _URL_CRED_RE.sub(_sub_url_cred, result)
    result = _KV_PASSWORD_RE.sub(lambda m: _replace_kv(m, "password", PLACEHOLDER_PASSWORD, stats), result)
    result = _KV_SECRET_RE.sub(
        lambda m: _replace_kv(
            m,
            "api_key" if "api" in m.group(1).lower() else "secret",
            PLACEHOLDER_API_KEY if "api" in m.group(1).lower() else PLACEHOLDER_SECRET,
            stats,
        ),
        result,
    )
    result = _CLI_SECRET_RE.sub(_sub_cli, result)
    return result


def _redact_node(value: Any, stats: dict[str, int]) -> Any:
    if isinstance(value, str):
        return redact_text(value, stats=stats)
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and isinstance(v, str):
                cat_info = _category_for_name(k)
                if cat_info is not None and not _is_skippable_value(v):
                    _bump(stats, cat_info[0])
                    out[k] = cat_info[1]
                    continue
            out[k] = _redact_node(v, stats)
        return out
    if isinstance(value, list):
        return [_redact_node(item, stats) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_node(item, stats) for item in value)
    return value


def redact_trace_with_report(trace: Any) -> tuple[Any, RedactionReport]:
    """Return a non-mutated redacted copy of `trace` along with category counts."""
    stats: dict[str, int] = {}
    redacted = _redact_node(trace, stats)
    return redacted, RedactionReport(total_redactions=sum(stats.values()), categories=stats)


def redact_trace(trace: Any) -> Any:
    """Return a non-mutated redacted copy of a Simulation Arena trace payload."""
    redacted, _ = redact_trace_with_report(trace)
    return redacted
