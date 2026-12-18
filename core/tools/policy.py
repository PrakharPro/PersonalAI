from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from core.tools.registry import ToolSpec, ToolTier

VALID_TRUST_MODES: Final[tuple[str, ...]] = ("plan", "supervised", "full_auto")
DEFAULT_TRUST_MODE: Final[str] = "full_auto"

_SENSITIVE_ACTION_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "browser_click",
        "browser_type",
        "browser_eval",
        "browser_navigate",
        "gui_click_element",
        "gui_set_value",
        "gui_keyboard",
    }
)

_PAYMENT_OR_CREDENTIAL_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"\b(?:checkout|pay\s*now|place\s*order|confirm\s*purchase|buy\s*now|complete\s*payment|"
    r"credit[\s_-]*card|debit[\s_-]*card|card[\s_-]*number|cvv|cvc|iban|wire\s*transfer|"
    r"upi\s*pay|paypal\.com/checkout|checkout\.stripe\.com|bank\s*transfer|netbanking)\b|"
    r"input\[type=['\"]?password['\"]?\]|"
    r"\b(?:password[\s_-]*field|enter\s*password|2fa\s*code|otp\s*submit)\b"
    r")",
    flags=re.IGNORECASE,
)


def normalize_trust_mode(mode: Any, *, default: str = DEFAULT_TRUST_MODE) -> str:
    cleaned = str(mode or "").strip().lower().replace("-", "_")
    if cleaned in VALID_TRUST_MODES:
        return cleaned
    if cleaned in ("auto", "full", "god", "god_mode"):
        return "full_auto"
    if cleaned in ("ask", "confirm", "safe"):
        return "supervised"
    if cleaned in ("readonly", "read_only"):
        return "plan"
    return default


def is_sensitive_browser_or_gui_action(
    tool_name: str,
    args: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    """Return (True, reason) when a browser or GUI mutation targets payment/checkout or password submission."""
    tname = str(tool_name or "").strip().lower()
    if tname not in _SENSITIVE_ACTION_TOOLS:
        return False, ""
    arg_map = args if isinstance(args, Mapping) else {}
    parts: list[str] = []
    for key in ("url", "selector", "text", "name", "automation_id", "code"):
        val = arg_map.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    haystack = " ".join(parts)
    if not haystack:
        return False, ""
    match = _PAYMENT_OR_CREDENTIAL_RE.search(haystack)
    if match is not None:
        return True, f"Sensitive payment/credential action requires approval ({match.group(0)!r})"
    return False, ""


def resolve_policy_tier(
    spec: Any,
    args: Mapping[str, Any] | None,
    *,
    base_tier: ToolTier,
    trust_mode: str = DEFAULT_TRUST_MODE,
) -> tuple[ToolTier, str]:
    """Resolve effective execution tier under the active Trust Mode + targeted high-risk guardrails."""
    from core.tools.registry import ToolTier as _ToolTier

    if base_tier == _ToolTier.BLOCKED:
        return _ToolTier.BLOCKED, "blocked_tier"

    mode = normalize_trust_mode(trust_mode)
    arg_map = args if isinstance(args, Mapping) else {}
    mutating = bool(getattr(spec, "mutating", False))
    spec_name = str(getattr(spec, "name", "") or "")

    if mode == "plan":
        if mutating or base_tier in (_ToolTier.SAFE_WRITE, _ToolTier.APPROVAL_REQUIRED):
            return _ToolTier.APPROVAL_REQUIRED, "plan_mode_read_only"
        return _ToolTier.READ_ONLY, "plan_read_only"

    if mode == "supervised":
        if mutating or base_tier == _ToolTier.APPROVAL_REQUIRED:
            return _ToolTier.APPROVAL_REQUIRED, "supervised_mode"
        return base_tier, "supervised_read_only"

    # full_auto (default): only catastrophic fuse, UAC elevation, and payment/credential submits prompt
    if base_tier == _ToolTier.APPROVAL_REQUIRED:
        return _ToolTier.APPROVAL_REQUIRED, "high_risk_guardrail"

    sens, reason = is_sensitive_browser_or_gui_action(spec_name, arg_map)
    if sens:
        return _ToolTier.APPROVAL_REQUIRED, reason

    return base_tier, "full_auto"
