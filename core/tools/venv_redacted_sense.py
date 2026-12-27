"""Stdlib-only secret-redaction sense for venv introspection and lab bench outputs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Final

REDACTED_TOKEN: Final[str] = "[REDACTED]"

_PASSWORD_KEYS: Final[frozenset[str]] = frozenset({
    "password", "passwd", "pwd", "passphrase", "db_password", "user_password",
})
_API_KEY_KEYS: Final[frozenset[str]] = frozenset({
    "api_key", "apikey", "x-api-key", "x_api_key", "openai_api_key",
    "anthropic_api_key", "google_api_key", "gemini_api_key", "aws_access_key_id",
})
_SECRET_KEYS: Final[frozenset[str]] = frozenset({
    "access_token", "auth_token", "refresh_token", "client_secret", "secret_key",
    "private_key", "aws_secret_access_key", "authorization", "bearer", "token", "secret",
})

_BENIGN_VALUE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:None|True|False|null|undefined|os\.environ\b.*|os\.getenv\b.*|env\.\w+.*"
    r"|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED(?::[^\]]+)?\])$",
    re.IGNORECASE,
)
_PEM_RE: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_ENV_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^(\s*(?:export\s+)?(?=[A-Z])[A-Z0-9_]*"
    r"(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL|CONNECTION_STRING)"
    r"[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s#\r\n]+))"
    r"(\s*(?:#.*)?)$"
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
    r"|(?:rk|sk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r")\b"
)
_URL_CRED_RE: Final[re.Pattern[str]] = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)"
)
_KV_PASSWORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([\"']?(?:db_password|user_password|password|passwd|pwd|passphrase)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([\"']?(?:api[_-]?key|apikey|x-api-key|x_api_key|access[_-]?token|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|secret[_-]?key|aws_secret_access_key|secret|token)[\"']?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s,;}\r\n]+))"
)
_CLI_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)(--(?:password|passwd|api-key|apikey|token|secret)(?:\s+|=))"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s]+))"
)


@dataclass(frozen=True)
class RedactionSummary:
    """Summary counts produced by a secret-redaction scan."""

    redacted_count: int
    categories: dict[str, int]
    clean: bool


def _bump(stats: dict[str, int] | None, category: str) -> None:
    if stats is not None:
        stats[category] = stats.get(category, 0) + 1


def _is_benign_value(value: str) -> bool:
    stripped = value.strip()
    return not stripped or bool(_BENIGN_VALUE_RE.match(stripped))


def _category_for_key(key: str) -> str | None:
    norm = key.strip().lower().replace("-", "_")
    if norm in _PASSWORD_KEYS or "password" in norm or norm.endswith(("_passwd", "_pwd")):
        return "password"
    if norm in _API_KEY_KEYS or norm.endswith(("_api_key", "_apikey")):
        return "api_key"
    if norm in _SECRET_KEYS or norm.endswith(("_secret", "_secret_key", "_private_key", "_token")):
        return "secret"
    return None


def _replace_kv(match: re.Match[str], category: str, stats: dict[str, int] | None) -> str:
    prefix, dq, sq, bare = match.group(1), match.group(2), match.group(3), match.group(4)
    val = dq if dq is not None else (sq if sq is not None else (bare or ""))
    if _is_benign_value(val):
        return match.group(0)
    _bump(stats, category)
    if dq is not None:
        return f'{prefix}"{REDACTED_TOKEN}"'
    if sq is not None:
        return f"{prefix}'{REDACTED_TOKEN}'"
    return f"{prefix}{REDACTED_TOKEN}"


def redact_text_secrets(text: str, *, stats: dict[str, int] | None = None) -> str:
    """Strip PEM keys, .env assignments, JWTs, Bearer tokens, API keys, URL creds, passwords, and CLI secrets."""
    if not text:
        return text

    def _sub_simple(category: str):
        def _inner(_: re.Match[str]) -> str:
            _bump(stats, category)
            return REDACTED_TOKEN
        return _inner

    def _sub_env(m: re.Match[str]) -> str:
        prefix, dq, sq, bare, suffix = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if _is_benign_value(val):
            return m.group(0)
        _bump(stats, "env_secret")
        wrapped = f'"{REDACTED_TOKEN}"' if dq is not None else (f"'{REDACTED_TOKEN}'" if sq is not None else REDACTED_TOKEN)
        return f"{prefix}{wrapped}{suffix}"

    def _sub_bearer(m: re.Match[str]) -> str:
        if _is_benign_value(m.group(2)):
            return m.group(0)
        _bump(stats, "bearer_token")
        return f"{m.group(1)}{REDACTED_TOKEN}"

    def _sub_url_cred(m: re.Match[str]) -> str:
        if _is_benign_value(m.group(2)):
            return m.group(0)
        _bump(stats, "password")
        return f"{m.group(1)}{REDACTED_TOKEN}{m.group(3)}"

    def _sub_kv_secret(m: re.Match[str]) -> str:
        key_low = m.group(1).lower()
        cat = "password" if "pass" in key_low else ("api_key" if "api" in key_low else "secret")
        return _replace_kv(m, cat, stats)

    result = _PEM_RE.sub(_sub_simple("private_key"), text)
    result = _ENV_ASSIGN_RE.sub(_sub_env, result)
    result = _JWT_RE.sub(_sub_simple("jwt"), result)
    result = _BEARER_RE.sub(_sub_bearer, result)
    result = _PROVIDER_KEY_RE.sub(_sub_simple("api_key"), result)
    result = _URL_CRED_RE.sub(_sub_url_cred, result)
    result = _KV_PASSWORD_RE.sub(lambda m: _replace_kv(m, "password", stats), result)
    result = _KV_SECRET_RE.sub(_sub_kv_secret, result)
    return _CLI_FLAG_RE.sub(_sub_kv_secret, result)


def _redact_node(value: Any, stats: dict[str, int], *, sensitive_ctx: bool = False) -> Any:
    if isinstance(value, str):
        return redact_text_secrets(value, stats=stats)
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            key_cat = _category_for_key(k) if isinstance(k, str) else None
            if isinstance(k, str) and isinstance(v, str):
                eff_cat = key_cat or ("secret" if (sensitive_ctx and k == "value") else None)
                if eff_cat is not None and not _is_benign_value(v):
                    _bump(stats, eff_cat)
                    out[k] = REDACTED_TOKEN
                    continue
            child_sensitive = (key_cat is not None) or (sensitive_ctx and k in ("top_values", "sample_values"))
            out[k] = _redact_node(v, stats, sensitive_ctx=child_sensitive)
        return out
    if isinstance(value, list):
        return [_redact_node(item, stats, sensitive_ctx=sensitive_ctx) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_node(item, stats, sensitive_ctx=sensitive_ctx) for item in value)
    if isinstance(value, set):
        return {_redact_node(item, stats, sensitive_ctx=sensitive_ctx) for item in value}
    return value


def scan_and_redact_with_report(payload: Any) -> tuple[Any, RedactionSummary]:
    """Return a non-mutated redacted copy of `payload` and its redaction summary."""
    stats: dict[str, int] = {}
    redacted = _redact_node(payload, stats)
    total = sum(stats.values())
    return redacted, RedactionSummary(redacted_count=total, categories=stats, clean=(total == 0))


def scan_and_redact(payload: Any) -> Any:
    """Recursively scan and redact secrets across any lab bench result payload."""
    redacted, _ = scan_and_redact_with_report(payload)
    return redacted
