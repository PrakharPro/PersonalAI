"""Local diagnostic redaction sense for Simulation Arena inputs.

Stdlib-only module that strips API keys, Bearer/JWT tokens, .env assignments,
passwords, CLI flags, URL credentials, and PEM private keys from merged local
diagnostic channels (target, traceback, git context, clipboard) while skipping
password manager sources completely.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

REDACTED_API_KEY = "[REDACTED:API_KEY]"
REDACTED_BEARER = "[REDACTED:BEARER_TOKEN]"
REDACTED_JWT = "[REDACTED:JWT]"
REDACTED_ENV = "[REDACTED:ENV_SECRET]"
REDACTED_PASSWORD = "[REDACTED:PASSWORD]"
REDACTED_PRIVATE_KEY = "[REDACTED:PRIVATE_KEY]"
REDACTED_SECRET = "[REDACTED:SECRET]"
_REDACTED_PREFIX = "[REDACTED:"

PASSWORD_MANAGER_MARKERS: frozenset[str] = frozenset({
    "1password", "1password.exe", "bitwarden", "bitwarden.exe", "keepass",
    "keepassxc", "keepass.exe", "keepassxc.exe", "lastpass", "dashlane",
    "protonpass", "proton pass", "enpass", "nordpass", "roboform", "keeper",
    "keychain access", "passbolt", "vaultwarden", "credential manager",
})

_BENIGN_VALUE_RE = re.compile(
    r"^(?:None|True|False|null|undefined|os\.environ\b.*|os\.getenv\b.*|env\.\w+.*"
    r"|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^<>]+>|\[REDACTED:[^\]]+\])$",
    re.IGNORECASE,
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
_BEARER_RE = re.compile(r"(?i)\b((?:Authorization\s*[:=]\s*)?Bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,}|(?:rk|sk)_(?:live|test)_[A-Za-z0-9]{16,}|hf_[A-Za-z0-9]{20,})\b"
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


@dataclass(frozen=True)
class RedactedDiagnosticBrief:
    """Merged, secret-redacted diagnostic brief ready for arena evaluation."""

    brief_text: str
    sections: dict[str, str]
    redaction_counts: dict[str, int]
    total_redactions: int
    skipped_sources: tuple[str, ...]


def _bump(stats: dict[str, int] | None, category: str) -> None:
    if stats is not None:
        stats[category] = stats.get(category, 0) + 1


def _is_benign_value(value: str) -> bool:
    stripped = value.strip()
    return not stripped or stripped.startswith(_REDACTED_PREFIX) or bool(_BENIGN_VALUE_RE.match(stripped))


def _replace_kv(match: re.Match[str], category: str, placeholder: str, stats: dict[str, int] | None) -> str:
    prefix, dq, sq, bare = match.group(1), match.group(2), match.group(3), match.group(4)
    val = dq if dq is not None else (sq if sq is not None else (bare or ""))
    if _is_benign_value(val):
        return match.group(0)
    _bump(stats, category)
    if dq is not None:
        return f'{prefix}"{placeholder}"'
    if sq is not None:
        return f"{prefix}'{placeholder}'"
    return f"{prefix}{placeholder}"


def is_password_manager_source(
    app_name: str = "", window_title: str = "", process_name: str = "", *, extra_pm_markers: tuple[str, ...] = ()
) -> bool:
    """Return True if any source metadata field identifies a password manager."""
    haystacks = [s for val in (app_name, window_title, process_name) if (s := str(val or "").strip().lower())]
    if not haystacks:
        return False
    markers = PASSWORD_MANAGER_MARKERS | frozenset(m.strip().lower() for m in extra_pm_markers if str(m).strip())
    return any(marker in hay for hay in haystacks for marker in markers)


def strip_secrets(
    text: str,
    *,
    source_app: str = "",
    window_title: str = "",
    process_name: str = "",
    stats: dict[str, int] | None = None,
    extra_pm_markers: tuple[str, ...] = (),
) -> str:
    """Strip secrets from diagnostic text; return empty string for password managers."""
    if is_password_manager_source(source_app, window_title, process_name, extra_pm_markers=extra_pm_markers):
        _bump(stats, "skipped_password_manager")
        return ""
    if not text:
        return "" if text is None else text

    def _sub_simple(category: str, placeholder: str):
        def _inner(_: re.Match[str]) -> str:
            _bump(stats, category)
            return placeholder
        return _inner

    def _sub_env(m: re.Match[str]) -> str:
        prefix, dq, sq, bare, suffix = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if _is_benign_value(val):
            return m.group(0)
        _bump(stats, "env_secret")
        wrapped = f'"{REDACTED_ENV}"' if dq is not None else (f"'{REDACTED_ENV}'" if sq is not None else REDACTED_ENV)
        return f"{prefix}{wrapped}{suffix}"

    def _sub_bearer(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "bearer_token")
        return f"{m.group(1)}{REDACTED_BEARER}"

    def _sub_url_cred(m: re.Match[str]) -> str:
        if m.group(2).startswith(_REDACTED_PREFIX):
            return m.group(0)
        _bump(stats, "password")
        return f"{m.group(1)}{REDACTED_PASSWORD}{m.group(3)}"

    def _sub_kv(m: re.Match[str]) -> str:
        key = m.group(1).lower()
        cat, ph = ("password", REDACTED_PASSWORD) if "pass" in key else (
            ("api_key", REDACTED_API_KEY) if "api" in key else ("secret", REDACTED_SECRET)
        )
        return _replace_kv(m, cat, ph, stats)

    result = _PEM_RE.sub(_sub_simple("private_key", REDACTED_PRIVATE_KEY), text)
    result = _ENV_ASSIGN_RE.sub(_sub_env, result)
    result = _JWT_RE.sub(_sub_simple("jwt", REDACTED_JWT), result)
    result = _BEARER_RE.sub(_sub_bearer, result)
    result = _PROVIDER_KEY_RE.sub(_sub_simple("api_key", REDACTED_API_KEY), result)
    result = _URL_CRED_RE.sub(_sub_url_cred, result)
    result = _KV_PASSWORD_RE.sub(lambda m: _replace_kv(m, "password", REDACTED_PASSWORD, stats), result)
    result = _KV_SECRET_RE.sub(_sub_kv, result)
    return _CLI_FLAG_RE.sub(_sub_kv, result)


def build_redacted_diagnostic_brief(
    *,
    target: str = "",
    traceback_text: str = "",
    git_context: str = "",
    clipboard_text: str = "",
    clipboard_app: str = "",
    clipboard_window_title: str = "",
    clipboard_process: str = "",
    source_app: str = "",
    window_title: str = "",
    process_name: str = "",
    extra_pm_markers: tuple[str, ...] = (),
) -> RedactedDiagnosticBrief:
    """Merge and redact target, traceback, git, and clipboard diagnostic channels."""
    counts: dict[str, int] = {}
    sections: dict[str, str] = {}
    skipped: list[str] = []

    channels = (
        ("target", target, source_app, window_title, process_name),
        ("traceback", traceback_text, "", "", ""),
        ("git_context", git_context, "", "", ""),
        ("clipboard", clipboard_text, clipboard_app, clipboard_window_title, clipboard_process),
    )
    for key, raw, app, title, proc in channels:
        if raw and is_password_manager_source(app, title, proc, extra_pm_markers=extra_pm_markers):
            _bump(counts, "skipped_password_manager")
            skipped.append(key)
            continue
        cleaned = strip_secrets(
            raw, source_app=app, window_title=title, process_name=proc, stats=counts, extra_pm_markers=extra_pm_markers
        ).strip()
        if cleaned:
            sections[key] = cleaned

    if set(sections) == {"target"}:
        brief_text = sections["target"]
    else:
        labels = (("target", "[TARGET]"), ("traceback", "[TRACEBACK]"), ("git_context", "[GIT CONTEXT]"), ("clipboard", "[CLIPBOARD]"))
        brief_text = "\n\n".join(f"{lbl}\n{sections[k]}" for k, lbl in labels if k in sections)

    total = sum(v for k, v in counts.items() if k != "skipped_password_manager")
    return RedactedDiagnosticBrief(brief_text, sections, counts, total, tuple(skipped))
