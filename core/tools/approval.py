from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

APPROVE_REPLIES: Final[frozenset[str]] = frozenset(
    {"approve", "approved", "yes", "yep", "yeah", "run it", "go ahead", "merge it", "ship it"}
)
DENY_REPLIES: Final[frozenset[str]] = frozenset(
    {"deny", "denied", "no", "cancel", "reject", "stop", "abort"}
)
DEFAULT_APPROVAL_TTL_S: Final[float] = 90.0

_APPROVAL_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|don't|dont|do not|cannot|can't|cant|won't|wont|shouldn't|"
    r"deny|denied|cancel|reject|stop|abort|wait|hold|neither|nor)\b",
    flags=re.IGNORECASE,
)
_APPROVAL_DENY_PREFIX_RE = re.compile(
    r"^(?:no|deny|denied|cancel|reject|stop|abort|don't|dont|do not)\b",
    flags=re.IGNORECASE,
)
_APPROVAL_AFFIRM_RE = re.compile(
    r"\b(?:approve|approved|approval|yes|yep|yeah|go ahead|run it|merge it|ship it)\b",
    flags=re.IGNORECASE,
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", flags=re.IGNORECASE)
_SECRET_KEY_RE = re.compile(
    r"\b(?:(?:sk|rk|pk)-[A-Za-z0-9_\-]{8,}|(?:ghp|gho|AIza)[A-Za-z0-9_\-]{8,})\b",
    flags=re.IGNORECASE,
)
_LONG_B64_RE = re.compile(r"[A-Za-z0-9+/]{64,}={0,2}")
_SENSITIVE_KEY_WORDS: Final[tuple[str, ...]] = ("secret", "token", "password", "key", "credential")


def sanitize_arguments_preview(args: Mapping[str, Any] | None, *, max_len: int = 160) -> str:
    """Format tool arguments into a concise, secret-redacted single-line preview."""
    if not isinstance(args, Mapping) or not args:
        return "{}"
    sanitized: dict[str, Any] = {}
    for raw_k, raw_v in args.items():
        key = str(raw_k)
        key_low = key.lower()
        if any(word in key_low for word in _SENSITIVE_KEY_WORDS):
            sanitized[key] = "***"
            continue
        if isinstance(raw_v, str):
            cleaned = _BEARER_RE.sub(r"\1***", raw_v)
            cleaned = _SECRET_KEY_RE.sub("[redacted]", cleaned)
            cleaned = _LONG_B64_RE.sub("[omitted]", cleaned)
            cleaned = " ".join(_CTRL_RE.sub(" ", cleaned).split())
            if len(cleaned) > 80:
                cleaned = cleaned[:77].rstrip() + "..."
            sanitized[key] = cleaned
        else:
            sanitized[key] = raw_v
    rendered = json.dumps(sanitized, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    rendered = " ".join(_CTRL_RE.sub(" ", rendered).split())
    if len(rendered) > max_len:
        return rendered[: max(1, max_len - 3)].rstrip() + "..."
    return rendered


def classify_approval_reply(text: str) -> Literal["approve", "deny", "unrelated"]:
    """Classify an interactive reply strictly for explicit approval or denial."""
    raw = str(text or "").strip()
    if not raw or "?" in raw:
        return "unrelated"
    norm = " ".join(raw.lower().rstrip(".!").split())
    if norm in DENY_REPLIES:
        return "deny"
    if norm in APPROVE_REPLIES:
        return "approve"
    if _APPROVAL_NEGATION_RE.search(norm):
        if len(norm) <= 48 and _APPROVAL_DENY_PREFIX_RE.match(norm):
            return "deny"
        return "unrelated"
    if len(norm) <= 100 and _APPROVAL_AFFIRM_RE.search(norm):
        return "approve"
    return "unrelated"


@dataclass(slots=True)
class PendingApproval:
    """Short-lived human-in-the-loop approval gate for a paused tool call."""

    tool_name: str
    arguments: dict[str, Any]
    sanitized_preview: str
    tool_call_id: str
    created_ts: float
    expires_at: float
    continuation_messages: list[dict[str, Any]] = field(default_factory=list)
    prior_tool_results: list[dict[str, Any]] = field(default_factory=list)
    remaining_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    step_index: int = 0
    calls_used: int = 0
    user_text: str = ""
    mode: str = "banter"
    surface: str = "bubble"
    reasoning_effort: str = "none"
    used_vision: bool = False
    used_dev_tools: bool = False
    image_b64: str | None = None
    needs_vision: bool = False
    allow_actions: bool = True
    provenance: str = "user_explicit"
    thread_id: str = "default"
    workspace_path: str = ""
    provider_override: str | None = None
    model_override: str | None = None
    effort_override: str | None = None
    context_refs: tuple[str, ...] = ()
    attachments: tuple[dict[str, Any], ...] = ()
    stream_mode: bool = True

    def is_expired(self, now: float | None = None) -> bool:
        cur = time.monotonic() if now is None else float(now)
        return cur >= self.expires_at
