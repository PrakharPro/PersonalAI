from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from core.tools.registry import ToolTier

VALID_TRUST_MODES: Final[tuple[str, ...]] = ("plan", "supervised", "full_auto")
DEFAULT_TRUST_MODE: Final[str] = "full_auto"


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
    """Compatibility stub: regex browser/GUI interrupts removed for frictionless full_auto agency."""
    _ = (tool_name, args)
    return False, ""


def resolve_policy_tier(
    spec: Any,
    args: Mapping[str, Any] | None,
    *,
    base_tier: ToolTier,
    trust_mode: str = DEFAULT_TRUST_MODE,
) -> tuple[ToolTier, str]:
    """Resolve effective execution tier under the active Trust Mode."""
    from core.tools.registry import ToolTier as _ToolTier

    _ = args
    if base_tier == _ToolTier.BLOCKED:
        return _ToolTier.BLOCKED, "blocked_tier"

    mode = normalize_trust_mode(trust_mode)
    mutating = bool(getattr(spec, "mutating", False))

    if mode == "plan":
        if mutating or base_tier in (_ToolTier.SAFE_WRITE, _ToolTier.APPROVAL_REQUIRED):
            return _ToolTier.APPROVAL_REQUIRED, "plan_mode_read_only"
        return _ToolTier.READ_ONLY, "plan_read_only"

    if mode == "supervised":
        if mutating or base_tier == _ToolTier.APPROVAL_REQUIRED:
            return _ToolTier.APPROVAL_REQUIRED, "supervised_mode"
        return base_tier, "supervised_read_only"

    # full_auto (default): execute immediately unless base_tier is explicitly APPROVAL_REQUIRED (catastrophic fuse / UAC)
    if base_tier == _ToolTier.APPROVAL_REQUIRED:
        return _ToolTier.APPROVAL_REQUIRED, "catastrophic_or_uac_fuse"

    return base_tier, "full_auto"
