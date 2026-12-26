"""Stdlib-only secret redaction for MCP tool descriptions and schema metadata.

No third-party imports are used so this module remains importable even when
optional MCP packages are missing or running under restricted environments.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any, Final

PLACEHOLDER_PRIVATE_KEY: Final[str] = "[REDACTED:PRIVATE_KEY]"
PLACEHOLDER_JWT: Final[str] = "[REDACTED:JWT]"
PLACEHOLDER_BEARER: Final[str] = "[REDACTED:BEARER_TOKEN]"
PLACEHOLDER_API_KEY: Final[str] = "[REDACTED:API_KEY]"
PLACEHOLDER_ENV: Final[str] = "[REDACTED:ENV_SECRET]"
PLACEHOLDER_PASSWORD: Final[str] = "[REDACTED:PASSWORD]"
PLACEHOLDER_SECRET: Final[str] = "[REDACTED:SECRET]"

_REDACTED_PREFIX: Final[str] = "[REDACTED:"
_SCHEMA_TEXT_KEYS: Final[frozenset[str]] = frozenset({"description", "title", "default"})

_BENIGN_VALUE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:None|True|False|null|undefined|os\.environ\b.*|os\.getenv\b.*|env\.\w+.*|"
    r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED:[^\]]+\])$",
    re.IGNORECASE,
)
_WINDOWS_PATH_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:\\")

_PEM_RE: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_JWT_RE: Final[re.Pattern[str]] = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_BEARER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b((?:Authorization\s*[:=]\s*)?Bearer\s+)([A-Za-z0-9._~+/=-]{8,})"
)
_PROVIDER_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|gsk_[A-Za-z0-9]{20,}"
    r")\b"
)
_ENV_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^(\s*(?:export\s+)?(?=[A-Z])[A-Z0-9_]*"
    r"(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL|CONNECTION_STRING)"
    r"[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s#\r\n]+))"
    r"(\s*(?:#.*)?)$"
)
_URL_CRED_RE: Final[re.Pattern[str]] = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)"
)
_KV_PASSWORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?<![A-Za-z0-9_\\])"
    r"([\"']?(?:password|passwd|pwd|passphrase)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?<![A-Za-z0-9_\\])"
    r"([\"']?(?:api[_-]?key|apikey|x-api-key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|secret[_-]?key|aws_secret_access_key|secret|token)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_CLI_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(--(?:password|passwd|api-key|apikey|token|secret)(?:\s+|=))"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s]+))"
)


def _bump(stats: dict[str, int] | None, category: str) -> None:
    if stats is not None:
        stats[category] = stats.get(category, 0) + 1


def _is_skippable_value(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    if stripped.startswith(_REDACTED_PREFIX):
        return True
    if _BENIGN_VALUE_RE.match(stripped):
        return True
    if _WINDOWS_PATH_RE.match(stripped) or "\\site-packages\\" in stripped.lower():
        return True
    return False


def _replace_kv(
    match: re.Match[str],
    category: str,
    placeholder: str,
    stats: dict[str, int] | None,
) -> str:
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


def redact_sensitive_mcp_text(text: Any, *, stats: dict[str, int] | None = None) -> str:
    """Redact API keys, Bearer/JWT tokens, .env assignments, and passwords from MCP text."""
    if text is None:
        return ""
    result = text if isinstance(text, str) else str(text)
    if not result:
        return ""

    def _sub_pem(_: re.Match[str]) -> str:
        _bump(stats, "private_key")
        return PLACEHOLDER_PRIVATE_KEY

    def _sub_env(m: re.Match[str]) -> str:
        prefix, dq, sq, bare, suffix = (
            m.group(1),
            m.group(2),
            m.group(3),
            m.group(4),
            m.group(5),
        )
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if _is_skippable_value(val):
            return m.group(0)
        _bump(stats, "env_secret")
        if dq is not None:
            return f'{prefix}"{PLACEHOLDER_ENV}"{suffix}'
        if sq is not None:
            return f"{prefix}'{PLACEHOLDER_ENV}'{suffix}"
        return f"{prefix}{PLACEHOLDER_ENV}{suffix}"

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

    def _sub_url_cred(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "password")
        return f"{m.group(1)}{PLACEHOLDER_PASSWORD}{m.group(3)}"

    def _sub_cli(m: re.Match[str]) -> str:
        flag = m.group(1).lower()
        if "pass" in flag:
            return _replace_kv(m, "password", PLACEHOLDER_PASSWORD, stats)
        if "api" in flag:
            return _replace_kv(m, "api_key", PLACEHOLDER_API_KEY, stats)
        return _replace_kv(m, "secret", PLACEHOLDER_SECRET, stats)

    result = _PEM_RE.sub(_sub_pem, result)
    result = _ENV_ASSIGN_RE.sub(_sub_env, result)
    result = _JWT_RE.sub(_sub_jwt, result)
    result = _BEARER_RE.sub(_sub_bearer, result)
    result = _PROVIDER_KEY_RE.sub(_sub_provider, result)
    result = _URL_CRED_RE.sub(_sub_url_cred, result)
    result = _KV_PASSWORD_RE.sub(
        lambda m: _replace_kv(m, "password", PLACEHOLDER_PASSWORD, stats),
        result,
    )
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


def redact_mcp_schema_descriptions(schema: Any, *, stats: dict[str, int] | None = None) -> Any:
    """Return a copy of an MCP inputSchema with secret-bearing metadata strings redacted."""
    if isinstance(schema, Mapping):
        out: dict[Any, Any] = {}
        for k, v in schema.items():
            if k in _SCHEMA_TEXT_KEYS and isinstance(v, str):
                out[k] = redact_sensitive_mcp_text(v, stats=stats)
            elif k == "examples" and isinstance(v, (list, tuple)):
                out[k] = [
                    redact_sensitive_mcp_text(item, stats=stats)
                    if isinstance(item, str)
                    else redact_mcp_schema_descriptions(item, stats=stats)
                    for item in v
                ]
            else:
                out[k] = redact_mcp_schema_descriptions(v, stats=stats)
        return out
    if isinstance(schema, list):
        return [redact_mcp_schema_descriptions(item, stats=stats) for item in schema]
    if isinstance(schema, tuple):
        return [redact_mcp_schema_descriptions(item, stats=stats) for item in schema]
    return schema
