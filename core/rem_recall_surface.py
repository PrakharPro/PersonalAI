"""Open-loop surfacing lifecycle extracted from core/episodic.py for REM live recall."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
import time
from typing import Any, Final

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")

OPEN_LOOP_COOLDOWN_S: Final[float] = 64800.0
OPEN_LOOP_MAX_SURFACES: Final[int] = 3
OPEN_LOOP_MAX_AGE_DAYS: Final[int] = 14
OPEN_LOOP_TRUSTED_SOURCES: Final[frozenset[str]] = frozenset(
    {"user_explicit", "system_observed", "assistant_inferred"}
)


def _clean_text(text: Any, *, max_len: int = 200) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _topic_present_in_lines(topic: str, lines: Sequence[str]) -> bool:
    norm_topic = _clean_text(topic, max_len=100).casefold()
    if len(norm_topic) < 4:
        return False
    for raw in lines:
        norm_line = _clean_text(raw, max_len=400).casefold()
        if norm_line and norm_topic in norm_line:
            return True
    return False


def expire_stale_open_loops(
    memory: Any,
    *,
    max_age_days: int = OPEN_LOOP_MAX_AGE_DAYS,
    max_surfaces: int = OPEN_LOOP_MAX_SURFACES,
    now: float | None = None,
) -> int:
    if memory is None or not hasattr(memory, "expire_stale_open_loops"):
        return 0
    return int(
        memory.expire_stale_open_loops(
            max_age_days=max_age_days,
            max_surfaces=max_surfaces,
            now=now,
        )
    )


def select_next_open_loop_to_surface(
    memory: Any,
    *,
    now_wall: float | None = None,
    exclude_lines: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Expire stale loops and return the highest-priority eligible loop outside its 18h cooldown."""
    if memory is None or not hasattr(memory, "list_open_loops"):
        return None
    eff_now = float(time.time() if now_wall is None else now_wall)
    expire_stale_open_loops(
        memory,
        max_age_days=OPEN_LOOP_MAX_AGE_DAYS,
        max_surfaces=OPEN_LOOP_MAX_SURFACES,
        now=eff_now,
    )
    candidates: list[dict[str, Any]] = []
    for loop in memory.list_open_loops(statuses=("open", "surfaced"), limit=25):
        trust = str(loop.get("source_trust", "") or "").strip().lower()
        if trust not in OPEN_LOOP_TRUSTED_SOURCES:
            continue
        if int(loop.get("surface_count", 0) or 0) >= OPEN_LOOP_MAX_SURFACES:
            continue
        cd_until = loop.get("cooldown_until")
        if cd_until is not None and eff_now < float(cd_until):
            continue
        if exclude_lines and _topic_present_in_lines(loop.get("topic", ""), exclude_lines):
            continue
        candidates.append(dict(loop))
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (
            -int(item.get("priority", 5) or 5),
            float(item.get("created_at", 0.0) or 0.0),
            int(item.get("id", 0) or 0),
        )
    )
    return candidates[0]


def surface_open_loop(
    memory: Any,
    loop_id: int,
    *,
    cooldown_s: float = OPEN_LOOP_COOLDOWN_S,
    now: float | None = None,
) -> dict[str, Any] | None:
    if memory is None or not hasattr(memory, "surface_open_loop"):
        return None
    return memory.surface_open_loop(int(loop_id), cooldown_s=float(cooldown_s), now=now)


def resolve_open_loop(
    memory: Any,
    loop_id: int,
    *,
    status: str = "resolved",
    now: float | None = None,
) -> bool:
    if memory is None or not hasattr(memory, "resolve_open_loop"):
        return False
    return bool(memory.resolve_open_loop(int(loop_id), status=status, now=now))


def format_open_loop_recall_line(loop: Mapping[str, Any]) -> str:
    """Format a surfaced open-loop record into a compact live-recall context line."""
    topic = _clean_text(loop.get("topic", ""), max_len=100)
    if not topic:
        return ""
    ctx_sum = _clean_text(loop.get("context_summary", ""), max_len=160)
    priority = max(1, min(10, int(loop.get("priority", 5) or 5)))
    if ctx_sum and ctx_sum.casefold() != topic.casefold():
        return f"[REM open-loop p{priority}] {topic}: {ctx_sum}"
    return f"[REM open-loop p{priority}] {topic}"


def merge_open_loop_lines(existing_lines: Sequence[str], surfaced_line: str) -> tuple[str, ...]:
    """Merge a surfaced REM open-loop line alongside any existing open_loops_lines without duplication."""
    merged: list[str] = []
    seen: set[str] = set()
    for raw in existing_lines or ():
        clean = str(raw or "").strip()
        if not clean:
            continue
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            merged.append(clean)
    cand = str(surfaced_line or "").strip()
    if cand and cand.casefold() not in seen:
        merged.append(cand)
    return tuple(merged)
