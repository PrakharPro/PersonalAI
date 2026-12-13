from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from core.tools.approval import PendingApproval

logger = logging.getLogger(__name__)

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
    approval_id = str(getattr(pending, "tool_call_id", "") or "").strip() or "approval"
    tool_name = str(getattr(pending, "tool_name", "") or "").strip() or "unknown_tool"
    preview = str(getattr(pending, "sanitized_preview", "") or "").strip()
    try:
        expires_in_s = max(1.0, float(pending.expires_at) - float(pending.created_ts))
    except (TypeError, ValueError):
        expires_in_s = 90.0

    if tool_name.startswith("project_"):
        try:
            from core.projects.config import ProjectsConfig
            from core.tools.project_tools import describe_for_approval

            cfg = (
                ProjectsConfig.from_global_config(global_config)
                if global_config is not None
                else ProjectsConfig.from_global_config(None)
            )
            args = pending.arguments if isinstance(pending.arguments, Mapping) else {}
            described = describe_for_approval(tool_name, args, cfg, memory)
            if isinstance(described, Mapping):
                title = str(described.get("title", "") or "").strip() or f"Approve {tool_name}"
                summary = str(described.get("summary", "") or "").strip() or preview or f"Approve {tool_name}"
                details = _normalize_details(described.get("details"))
                risk = str(described.get("risk", "medium") or "medium").strip().lower()
                if risk not in _VALID_RISKS:
                    risk = "medium"
                if not details:
                    details = [
                        {"label": "Tool", "value": tool_name},
                        {"label": "Arguments", "value": preview or "{}"},
                    ]
                return {
                    "approval_id": approval_id,
                    "tool_name": tool_name,
                    "title": title,
                    "summary": summary,
                    "details": details,
                    "risk": risk,
                    "expires_in_s": expires_in_s,
                }
        except Exception:
            logger.debug("Falling back to generic approval card for %s", tool_name, exc_info=True)

    return {
        "approval_id": approval_id,
        "tool_name": tool_name,
        "title": f"Approve {tool_name}",
        "summary": preview or f"Approve {tool_name}",
        "details": [
            {"label": "Tool", "value": tool_name},
            {"label": "Arguments", "value": preview or "{}"},
        ],
        "risk": "medium",
        "expires_in_s": expires_in_s,
    }
