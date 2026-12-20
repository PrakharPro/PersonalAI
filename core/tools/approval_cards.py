from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from core.tools.approval import DEFAULT_APPROVAL_TTL_S, PendingApproval

_VALID_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})


def _normalize_details(raw_details: Any) -> list[dict[str, str]]:
    if isinstance(raw_details, (str, bytes, Mapping)) or not isinstance(raw_details, Iterable):
        return []
    out: list[dict[str, str]] = []
    for item in raw_details:
        if not isinstance(item, Mapping):
            continue
        raw_lbl = item.get("label")
        raw_val = item.get("value")
        if raw_lbl is None or raw_val is None:
            continue
        lbl = str(raw_lbl).strip()
        val = str(raw_val).strip()
        if lbl and val:
            out.append({"label": lbl, "value": val})
    return out


def build_approval_card(
    pending: PendingApproval,
    *,
    global_config: Mapping[str, Any] | None = None,
    memory: Any = None,
) -> dict[str, Any]:
    """Build a structured approval card payload from a PendingApproval gate."""
    _ = (global_config, memory)
    approval_id = str(getattr(pending, "tool_call_id", "") or "").strip() or "approval"
    tool_name = str(getattr(pending, "tool_name", "") or "").strip() or "unknown_tool"
    preview = str(getattr(pending, "sanitized_preview", "") or "").strip()
    try:
        expires_in_s = max(1.0, float(pending.expires_at) - float(pending.created_ts))
    except (TypeError, ValueError):
        expires_in_s = DEFAULT_APPROVAL_TTL_S

    risk = "high" if tool_name in ("shell_exec", "shell_exec_elevated", "fs_delete", "fs_ops") else "medium"
    if risk not in _VALID_RISKS:
        risk = "medium"

    details = _normalize_details([
        {"label": "Tool", "value": tool_name},
        {"label": "Arguments", "value": preview or "{}"},
    ])
    return {
        "approval_id": approval_id,
        "tool_name": tool_name,
        "title": f"Approve {tool_name}",
        "summary": preview or f"Approve {tool_name}",
        "details": details,
        "risk": risk,
        "expires_in_s": expires_in_s,
    }
