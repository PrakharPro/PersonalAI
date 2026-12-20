from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

APPROVE_REPLIES: Final[frozenset[str]] = frozenset(
    {
        "approve",
        "approved",
        "yes",
        "yep",
        "yeah",
        "sure",
        "ok",
        "okay",
        "proceed",
        "do it",
        "run it",
        "go ahead",
        "merge it",
        "ship it",
    }
)
DENY_REPLIES: Final[frozenset[str]] = frozenset(
    {"deny", "denied", "no", "nope", "nah", "cancel", "reject", "stop", "abort"}
)
DEFAULT_APPROVAL_TTL_S: Final[float] = 600.0

_APPROVAL_DENY_PREFIX_RE = re.compile(
    r"^(?:no|nope|nah|deny|denied|cancel|reject|stop|abort|"
    r"(?:please\s+)?(?:don't|dont|do\s+not)\s*(?:run|do|approve|proceed|execute|merge|ship|continue)?)\b",
    flags=re.IGNORECASE,
)
_DIRECT_NEGATED_AFFIRM_RE = re.compile(
    r"\b(?:no|not|never|don't|dont|do\s+not|cannot|can't|cant|won't|wont|shouldn't)\s+"
    r"(?:approve|approved|proceed|run\s+it|do\s+it|go\s+ahead|merge\s+it|ship\s+it)\b",
    flags=re.IGNORECASE,
)
_APPROVAL_AFFIRM_RE = re.compile(
    r"\b(?:approve|approved|yes|yep|yeah|sure|go\s+ahead|run\s+it|do\s+it|proceed|merge\s+it|ship\s+it)\b",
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
    """Classify an interactive reply for explicit approval or denial without tripping on incidental clauses."""
    raw = str(text or "").strip()
    if not raw or "?" in raw:
        return "unrelated"
    norm = " ".join(raw.lower().rstrip(".!").split())
    if norm in DENY_REPLIES:
        return "deny"
    if norm in APPROVE_REPLIES:
        return "approve"
    if len(norm) <= 120 and _APPROVAL_DENY_PREFIX_RE.match(norm):
        return "deny"
    if _DIRECT_NEGATED_AFFIRM_RE.search(norm):
        return "deny" if len(norm) <= 80 else "unrelated"
    if len(norm) <= 240 and _APPROVAL_AFFIRM_RE.search(norm):
        return "approve"
    return "unrelated"


@dataclass(slots=True)
class PendingApproval:
    """Human-in-the-loop approval gate for a paused high-risk tool call."""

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
    active_shade_id: str = ""
    system_prompt_override: str = ""
    isolate_from_kiri_persona: bool = False
    speaker_label: str = ""

    def is_expired(self, now: float | None = None) -> bool:
        cur = time.monotonic() if now is None else float(now)
        return cur >= self.expires_at
