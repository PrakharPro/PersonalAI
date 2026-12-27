"""Mandatory secret-redaction gate for Simulation Arena admission and immune autopsy logs.

Stdlib-only module performing AST string-literal analysis, sensitive field-name
classification, compiled pattern redaction (API keys, Bearer/JWT tokens, .env
assignments, passwords, URL credentials, CLI flags, PEM private keys), recursive
non-mutating payload traversal, and bounded thread-safe audit accounting.
"""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
import re
import threading
import time
from typing import Any

REDACTED_PRIVATE_KEY = "[REDACTED:PRIVATE_KEY]"
REDACTED_JWT = "[REDACTED:JWT]"
REDACTED_BEARER = "[REDACTED:BEARER_TOKEN]"
REDACTED_API_KEY = "[REDACTED:API_KEY]"
REDACTED_ENV = "[REDACTED:ENV_SECRET]"
REDACTED_PASSWORD = "[REDACTED:PASSWORD]"
REDACTED_SECRET = "[REDACTED:SECRET]"

_REDACTED_PREFIX = "[REDACTED:"
_MAX_AUDIT_EVENTS = 100

_PASSWORD_NAMES = frozenset({"password", "passwd", "pwd", "passphrase", "db_password", "user_password"})
_API_KEY_NAMES = frozenset({
    "api_key", "apikey", "x_api_key", "openai_api_key",
    "anthropic_api_key", "google_api_key", "gemini_api_key", "aws_access_key_id",
})
_SECRET_NAMES = frozenset({
    "access_token", "auth_token", "refresh_token", "client_secret", "secret_key",
    "private_key", "aws_secret_access_key", "authorization", "bearer", "token", "secret",
})

_BENIGN_VALUE_RE = re.compile(
    r"^(?:None|True|False|null|undefined|os\.environ\b.*|os\.getenv\b.*|env\.\w+.*"
    r"|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED:[^\]]+\])$",
    re.IGNORECASE,
)
_FENCED_PY_RE = re.compile(
    r"(```(?:python|py)[ \t]*\r?\n)(.*?)(\r?\n```)", re.DOTALL | re.IGNORECASE
)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_ENV_ASSIGN_RE = re.compile(
    r"(?m)^(\s*(?:export\s+)?(?=[A-Z])[A-Z0-9_]*"
    r"(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL|CONNECTION_STRING)"
    r"[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s#\r\n]+))"
    r"(\s*(?:#.*)?)$"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(
    r"(?i)\b((?:Authorization\s*[:=]\s*)?Bearer\s+)([A-Za-z0-9._~+/=-]{8,})"
)
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,}"
    r"|(?:rk|sk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|hf_[A-Za-z0-9]{20,})\b"
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
_KV_PASSWORD_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([\"']?(?:db_password|user_password|password|passwd|pwd|passphrase)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([\"']?(?:api[_-]?key|apikey|x-api-key|x_api_key|access[_-]?token|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|secret[_-]?key|aws_secret_access_key|secret|token)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_CLI_FLAG_RE = re.compile(
    r"(?i)(--(?:password|passwd|api-key|apikey|token|secret)(?:\s+|=))"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s]+))"
)

_STATS_LOCK = threading.RLock()
_TOTAL_CALLS = 0
_TOTAL_REDACTIONS = 0
_STAGE_COUNTS: dict[str, int] = {}
_CATEGORY_COUNTS: dict[str, int] = {}
_RECENT_EVENTS: deque[dict[str, Any]] = deque(maxlen=_MAX_AUDIT_EVENTS)


@dataclass(frozen=True)
class AdmissionRedactionReport:
    """Immutable audit summary for one arena admission or autopsy redaction pass."""

    stage: str
    total_redactions: int
    categories: dict[str, int]
    redacted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "total_redactions": self.total_redactions,
            "categories": dict(self.categories),
            "redacted": self.redacted,
        }


def _bump(stats: dict[str, int] | None, category: str) -> None:
    if stats is not None:
        stats[category] = stats.get(category, 0) + 1


def _is_skippable_value(value: str) -> bool:
    stripped = value.strip()
    return (
        not stripped
        or stripped.startswith(_REDACTED_PREFIX)
        or bool(_BENIGN_VALUE_RE.match(stripped))
    )


def _classify_field_name(name: str) -> tuple[str, str] | None:
    norm = name.strip().lower().replace("-", "_")
    if norm in _PASSWORD_NAMES or norm.endswith(("_password", "_passwd", "_pwd")):
        return "password", REDACTED_PASSWORD
    if norm in _API_KEY_NAMES or norm.endswith(("_api_key", "_apikey")):
        return "api_key", REDACTED_API_KEY
    if norm in _SECRET_NAMES or norm.endswith(("_secret", "_secret_key", "_private_key", "_token")):
        return "secret", REDACTED_SECRET
    return None


def _target_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _redact_python_ast(source: str, stats: dict[str, int] | None = None) -> str:
    """Replace string literal secrets assigned to sensitive names via Python AST."""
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
        ln, col = getattr(node, "lineno", None), getattr(node, "col_offset", None)
        end_ln, end_col = getattr(node, "end_lineno", None), getattr(node, "end_col_offset", None)
        if None in (ln, col, end_ln, end_col) or ln < 1 or end_ln < 1 or end_ln > len(line_starts):
            return None
        return line_starts[ln - 1] + col, line_starts[end_ln - 1] + end_col

    replacements: dict[tuple[int, int], tuple[str, str]] = {}

    def _record(name: str | None, value_node: ast.expr | None) -> None:
        if not name or not isinstance(value_node, ast.Constant) or not isinstance(value_node.value, str):
            return
        cat_info = _classify_field_name(name)
        if cat_info is None or _is_skippable_value(value_node.value):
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
    for (start, end), (category, placeholder) in sorted(replacements.items(), key=lambda i: i[0][0], reverse=True):
        if end > last_start or start < 0 or end > len(buf):
            continue
        orig = bytes(buf[start:end]).decode("utf-8", errors="ignore")
        quote = "'" if orig.startswith("'") else '"'
        buf[start:end] = f"{quote}{placeholder}{quote}".encode("utf-8")
        last_start = start
        _bump(stats, category)
    return buf.decode("utf-8")


def _replace_kv(match: re.Match[str], category: str, placeholder: str, stats: dict[str, int] | None) -> str:
    prefix, dq, sq, bare = match.group(1), match.group(2), match.group(3), match.group(4)
    val = dq if dq is not None else (sq if sq is not None else (bare or ""))
    if _is_skippable_value(val):
        return match.group(0)
    _bump(stats, category)
    if dq is not None:
        return f'{prefix}"{placeholder}"'
    if sq is not None:
        return f"{prefix}'{placeholder}'"
    return f"{prefix}{placeholder}"


def _redact_string(text: str, stats: dict[str, int] | None = None) -> str:
    if not text:
        return text
    result = _redact_python_ast(text, stats)
    if result == text and "```" in text:
        result = _FENCED_PY_RE.sub(
            lambda m: f"{m.group(1)}{_redact_python_ast(m.group(2), stats)}{m.group(3)}",
            result,
        )

    def _simple(cat: str, ph: str):
        def _sub(_: re.Match[str]) -> str:
            _bump(stats, cat)
            return ph
        return _sub

    def _sub_env(m: re.Match[str]) -> str:
        prefix, dq, sq, bare, suffix = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if _is_skippable_value(val):
            return m.group(0)
        _bump(stats, "env_secret")
        wrapped = f'"{REDACTED_ENV}"' if dq is not None else (f"'{REDACTED_ENV}'" if sq is not None else REDACTED_ENV)
        return f"{prefix}{wrapped}{suffix}"

    def _sub_bearer(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "bearer_token")
        return f"{m.group(1)}{REDACTED_BEARER}"

    def _sub_url(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "password")
        return f"{m.group(1)}{REDACTED_PASSWORD}{m.group(3)}"

    def _sub_kv(m: re.Match[str]) -> str:
        key = m.group(1).lower()
        if "pass" in key:
            return _replace_kv(m, "password", REDACTED_PASSWORD, stats)
        if "api" in key:
            return _replace_kv(m, "api_key", REDACTED_API_KEY, stats)
        return _replace_kv(m, "secret", REDACTED_SECRET, stats)

    result = _PEM_RE.sub(_simple("private_key", REDACTED_PRIVATE_KEY), result)
    result = _ENV_ASSIGN_RE.sub(_sub_env, result)
    result = _JWT_RE.sub(_simple("jwt", REDACTED_JWT), result)
    result = _BEARER_RE.sub(_sub_bearer, result)
    result = _PROVIDER_KEY_RE.sub(_simple("api_key", REDACTED_API_KEY), result)
    result = _URL_CRED_RE.sub(_sub_url, result)
    result = _KV_PASSWORD_RE.sub(lambda m: _replace_kv(m, "password", REDACTED_PASSWORD, stats), result)
    result = _KV_SECRET_RE.sub(_sub_kv, result)
    return _CLI_FLAG_RE.sub(_sub_kv, result)


def _redact_node(value: Any, stats: dict[str, int]) -> Any:
    if isinstance(value, str):
        return _redact_string(value, stats)
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and isinstance(v, str):
                cat_info = _classify_field_name(k)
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


def _record_audit(report: AdmissionRedactionReport) -> None:
    global _TOTAL_CALLS, _TOTAL_REDACTIONS
    with _STATS_LOCK:
        _TOTAL_CALLS += 1
        _TOTAL_REDACTIONS += report.total_redactions
        _STAGE_COUNTS[report.stage] = _STAGE_COUNTS.get(report.stage, 0) + 1
        for cat, cnt in report.categories.items():
            _CATEGORY_COUNTS[cat] = _CATEGORY_COUNTS.get(cat, 0) + cnt
        if report.redacted:
            _RECENT_EVENTS.append({**report.to_dict(), "ts": time.time()})


def redact_arena_admission_with_report(
    payload: Any, *, stage: str = "admission"
) -> tuple[Any, AdmissionRedactionReport]:
    """Return a non-mutated redacted copy of `payload` and its audit report."""
    eff_stage = str(stage or "admission").strip() or "admission"
    stats: dict[str, int] = {}
    cleaned = _redact_node(payload, stats)
    total = sum(stats.values())
    report = AdmissionRedactionReport(
        stage=eff_stage, total_redactions=total, categories=stats, redacted=total > 0
    )
    _record_audit(report)
    return cleaned, report


def redact_arena_admission(
    payload: Any, *, stage: str = "admission", include_audit: bool = False
) -> Any:
    """Redact secrets from an arena admission or immune autopsy payload."""
    cleaned, report = redact_arena_admission_with_report(payload, stage=stage)
    if include_audit and isinstance(cleaned, dict):
        cleaned["redaction_audit"] = report.to_dict()
    return cleaned
