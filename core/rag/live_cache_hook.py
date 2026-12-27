"""Live chat recall hook that invalidates stale HybridBrain context cache entries."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import logging
from pathlib import Path
import re
import time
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


_WS_RE = re.compile(r"\s+")


def _bump_stat(brain: Any, key: str, delta: int = 1) -> None:
    stats = getattr(brain, "stats", None)
    if delta and isinstance(stats, MutableMapping):
        stats[key] = int(stats.get(key, 0)) + delta


def _format_rag_chunk_line(chunk: Mapping[str, Any], *, scope: str, max_len: int = 220) -> str:
    path = str(chunk.get("path") or chunk.get("file") or "").strip()
    snippet = _WS_RE.sub(" ", str(chunk.get("snippet") or chunk.get("text") or "").strip())
    if not path and not snippet:
        return ""
    body = f"{path} — {snippet}" if (path and snippet) else (snippet or path)
    line = f"[rag:{scope}] {body}"
    cap = max(24, int(max_len))
    return line if len(line) <= cap else line[: cap - 3].rstrip() + "..."


def merge_rag_context_lines(
    existing: Sequence[str],
    additions: Sequence[str],
    *,
    max_items: int = 8,
) -> tuple[str, ...]:
    """Append unique RAG context lines while preserving existing retrieved memories."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in existing or ():
        txt = str(raw or "").strip()
        if txt:
            out.append(txt)
            seen.add(_WS_RE.sub(" ", txt).casefold())
    cap = max(0, int(max_items))
    for raw in additions or ():
        if len(out) >= cap:
            break
        txt = str(raw or "").strip()
        norm = _WS_RE.sub(" ", txt).casefold()
        if txt and norm not in seen:
            seen.add(norm)
            out.append(txt)
    return tuple(out)


async def retrieve_live_chat_context(
    brain: Any,
    *,
    context: Any = None,
    user_text: str = "",
    is_user_reply: bool = True,
    privacy_mode: bool = False,
    isolated: bool = False,
    indexer: Any = None,
    top_k: int = 4,
) -> dict[str, Any]:
    """Retrieve live RAG context via ``brain.retrieve_context()`` during chat turns."""
    started = time.perf_counter()
    clean_query = str(user_text or "").strip()
    if brain is None or not is_user_reply or privacy_mode or isolated or not clean_query:
        return {"lines": (), "hit": False, "hit_type": "skipped", "scope": "", "chunks": [], "latency_ms": 0.0}

    eff_indexer = next(
        (
            cand
            for cand in (
                indexer,
                getattr(context, "rag_indexer", None),
                getattr(brain, "_rag_indexer", None),
                getattr(brain, "rag_indexer", None),
                getattr(brain, "indexer", None),
            )
            if cand is not None and callable(getattr(cand, "search", None))
        ),
        None,
    )
    retrieve_fn = getattr(brain, "retrieve_context", None)
    if eff_indexer is None or not callable(retrieve_fn):
        return {"lines": (), "hit": False, "hit_type": "unavailable", "scope": "", "chunks": [], "latency_ms": 0.0}

    ref_scopes = _extract_ref_scopes(getattr(context, "context_refs", ()))
    eff_scope = ref_scopes[0] if ref_scopes else "workspace"
    raw_ws = getattr(context, "workspace_path", "")
    eff_ws = (str(raw_ws).strip() if raw_ws is not None else "") or None

    try:
        chunks, lookup_res = await retrieve_fn(
            clean_query,
            indexer=eff_indexer,
            scope=eff_scope,
            workspace_path=eff_ws,
            top_k=max(1, int(top_k)),
        )
    except Exception:
        logger.debug("retrieve_live_chat_context failed during brain.retrieve_context()", exc_info=True)
        elapsed_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 4)
        return {"lines": (), "hit": False, "hit_type": "error", "scope": eff_scope, "chunks": [], "latency_ms": elapsed_ms}

    lines: list[str] = []
    seen_lines: set[str] = set()
    for chunk in chunks or ():
        if isinstance(chunk, Mapping):
            line = _format_rag_chunk_line(chunk, scope=eff_scope)
            if line and (key := line.casefold()) not in seen_lines:
                seen_lines.add(key)
                lines.append(line)

    hit = bool(getattr(lookup_res, "hit", False))
    hit_type = str(getattr(lookup_res, "hit_type", "miss") or "miss")
    _bump_stat(brain, "rag_cache_live_lookups", 1)
    _bump_stat(brain, "rag_cache_live_hits" if hit else "rag_cache_live_misses", 1)
    elapsed_ms = round(max(0.0, (time.perf_counter() - started) * 1000.0), 4)
    return {
        "lines": tuple(lines),
        "hit": hit,
        "hit_type": hit_type,
        "scope": eff_scope,
        "chunks": list(chunks or ()),
        "latency_ms": elapsed_ms,
    }
