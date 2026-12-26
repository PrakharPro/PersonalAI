"""Live chat recall hook that invalidates stale HybridBrain context cache entries."""

from __future__ import annotations

from collections.abc import MutableMapping
import logging
from pathlib import Path
import re
from typing import Any
from weakref import WeakKeyDictionary

logger = logging.getLogger(__name__)

_LAST_WORKSPACE_BY_BRAIN: WeakKeyDictionary[Any, str] = WeakKeyDictionary()
_REFRESH_CUE_RE = re.compile(
    r"\b(?:refresh|reload|re-?index|invalidate)\b.{0,40}\b(?:context|cache|codebase|docs?|memory)\b",
    re.IGNORECASE,
)


def _extract_ref_scopes(context_refs: Any) -> tuple[str, ...]:
    if not context_refs:
        return ()
    scopes: list[str] = []
    seen: set[str] = set()
    for raw_ref in context_refs:
        ref = str(raw_ref or "").strip().lower()
        if ref in ("@codebase", "codebase"):
            scope = "workspace"
        elif ref in ("@docs", "docs"):
            scope = "docs"
        else:
            continue
        if scope not in seen:
            seen.add(scope)
            scopes.append(scope)
    return tuple(scopes)


def _safe_invalidate(
    invalidate_fn: Any,
    *,
    scope: str | None = None,
    workspace_path: str | Path | None = None,
    index_version: int | None = None,
) -> int:
    try:
        removed = invalidate_fn(
            scope=scope,
            workspace_path=workspace_path,
            index_version=index_version,
        )
        return max(0, int(removed or 0))
    except Exception:
        logger.debug("invalidate_on_chat_recall failed while invalidating context cache", exc_info=True)
        return 0


def invalidate_on_chat_recall(
    brain: Any,
    *,
    context: Any = None,
    user_text: str = "",
    is_user_reply: bool = True,
    scope: str | None = None,
    workspace_path: str | Path | None = None,
    index_version: int | None = None,
    force: bool = False,
    invalidate_fn: Any = None,
) -> int:
    """Invalidate stale context cache entries on live chat recall.

    Never raises so live chat response paths remain resilient even if cache
    invalidation fails.
    """
    if brain is None and not callable(invalidate_fn):
        return 0
    target_invalidate = (
        invalidate_fn
        if callable(invalidate_fn)
        else getattr(brain, "invalidate_context_cache", None)
    )
    if not callable(target_invalidate):
        return 0
    if not is_user_reply and not force:
        return 0

    raw_ws = workspace_path if workspace_path is not None else getattr(context, "workspace_path", "")
    ws_str = str(raw_ws).strip() if raw_ws is not None else ""
    eff_workspace: str | Path | None = ws_str or None

    removed = 0
    if ws_str and brain is not None:
        try:
            prev_ws = _LAST_WORKSPACE_BY_BRAIN.get(brain)
            if prev_ws and prev_ws != ws_str:
                removed += _safe_invalidate(target_invalidate, workspace_path=prev_ws)
            _LAST_WORKSPACE_BY_BRAIN[brain] = ws_str
        except TypeError:
            # Non-weakrefable test doubles skip workspace-switch tracking.
            pass

    has_refresh_cue = bool(_REFRESH_CUE_RE.search(str(user_text or "")))
    if force or scope is not None or index_version is not None or has_refresh_cue:
        removed += _safe_invalidate(
            target_invalidate,
            scope=scope,
            workspace_path=eff_workspace,
            index_version=index_version,
        )
    else:
        if bool(getattr(context, "retrieved_memories", None)) or bool(
            getattr(context, "self_lookup_result", None)
        ):
            removed += _safe_invalidate(
                target_invalidate,
                scope="memory",
                workspace_path=eff_workspace,
            )
        for ref_scope in _extract_ref_scopes(getattr(context, "context_refs", ())):
            removed += _safe_invalidate(
                target_invalidate,
                scope=ref_scope,
                workspace_path=eff_workspace,
            )

    if removed > 0:
        stats = getattr(brain, "stats", None)
        if isinstance(stats, MutableMapping):
            stats["rag_cache_live_invalidations"] = (
                int(stats.get("rag_cache_live_invalidations", 0)) + removed
            )
    return removed
