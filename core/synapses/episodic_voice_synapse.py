"""Event-driven synapse bridging episodic open-loop deadlines to voice reminders and macros."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import re
import time
from typing import Any, Final

from core.episodic import create_open_loop, is_novel_memory_candidate
from core.rem_recall_surface import (
    OPEN_LOOP_COOLDOWN_S,
    OPEN_LOOP_MAX_AGE_DAYS,
    OPEN_LOOP_MAX_SURFACES,
    OPEN_LOOP_TRUSTED_SOURCES,
    resolve_open_loop,
    surface_open_loop,
)
from core.voice import match_voice_macro, sanitize_for_speech, transcribe_local_whisper

DEFAULT_DEADLINE_WINDOW_S: Final[float] = 48.0 * 3600.0
DEFAULT_REMINDER_COOLDOWN_S: Final[float] = OPEN_LOOP_COOLDOWN_S
MAX_VOICE_REMINDER_CHARS: Final[int] = 180
OPEN_LOOP_VOICE_MACROS: Final[frozenset[str]] = frozenset(
    {"check_open_loops", "resolve_open_loop", "snooze_open_loop"}
)

_DEADLINE_INTENT_RE = re.compile(
    r"\b(?:remind\s+me|deadline|follow\s+up|finish\s+by|due\s+by|don'?t\s+forget)\b",
    flags=re.IGNORECASE,
)
_LEADING_INTENT_RE = re.compile(
    r"^(?:hey\s+kiri[,\s]+|kiri[,\s]+)?(?:please\s+)?(?:remind\s+me\s+to|don'?t\s+forget\s+to|follow\s+up\s+on)\s+",
    flags=re.IGNORECASE,
)


@dataclass(slots=True, frozen=True)
class DeadlineAssessment:
    """Urgency evaluation for a stalled episodic open loop approaching expiry or deadline."""

    loop_id: int
    topic: str
    context_summary: str
    remaining_s: float
    urgency: float
    priority: int
    surface_count: int
    unresolved_tension: float
    is_stalled: bool
    reason: str


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _format_remaining(remaining_s: float) -> str:
    if remaining_s < 3600.0:
        return "under an hour"
    hours = int(round(remaining_s / 3600.0))
    if hours <= 1:
        return "about an hour"
    if hours < 24:
        return f"about {hours} hours"
    days = int(round(hours / 24.0))
    return "about a day" if days <= 1 else f"about {days} days"


def _dispatch_voice(
    text: str,
    assessment: DeadlineAssessment | None,
    *,
    voice_engine: Any = None,
    voice_callback: Callable[[str, DeadlineAssessment], Any] | None = None,
    grounded_locked: bool = False,
) -> bool:
    dispatched = False
    if callable(voice_callback) and assessment is not None:
        voice_callback(text, assessment)
        dispatched = True
    if voice_engine is not None:
        personality = "warm" if grounded_locked else "normal"
        if hasattr(voice_engine, "speak_deadline_nudge"):
            dispatched = bool(voice_engine.speak_deadline_nudge(text, personality=personality)) or dispatched
        elif hasattr(voice_engine, "speak_async"):
            voice_engine.speak_async(text, personality=personality)
            dispatched = True
    return dispatched


def assess_open_loop_deadline(
    loop: Mapping[str, Any],
    *,
    now_wall: float | None = None,
    max_age_days: int = OPEN_LOOP_MAX_AGE_DAYS,
    deadline_window_s: float = DEFAULT_DEADLINE_WINDOW_S,
) -> DeadlineAssessment | None:
    """Evaluate whether an active trusted open loop is stalled near its expiry/deadline."""
    if not isinstance(loop, Mapping):
        return None
    trust = str(loop.get("source_trust", "") or "").strip().lower()
    if trust not in OPEN_LOOP_TRUSTED_SOURCES:
        return None
    status = str(loop.get("status", "open") or "open").strip().lower()
    if status not in ("open", "surfaced"):
        return None
    surface_count = int(loop.get("surface_count", 0) or 0)
    if surface_count >= OPEN_LOOP_MAX_SURFACES:
        return None

    eff_now = float(time.time() if now_wall is None else now_wall)
    cd_until = loop.get("cooldown_until")
    if cd_until is not None and eff_now < _finite_float(cd_until, 0.0):
        return None

    topic = " ".join(str(loop.get("topic", "") or "").split()).strip()
    if not topic:
        return None
    ctx_summary = " ".join(str(loop.get("context_summary", "") or "").split()).strip() or topic

    raw_deadline = loop.get("deadline_at")
    if raw_deadline is not None:
        expiry_ts = _finite_float(raw_deadline, -1.0)
        if expiry_ts <= 0.0:
            return None
    else:
        created_at = _finite_float(loop.get("created_at"), -1.0)
        if created_at < 0.0:
            return None
        expiry_ts = created_at + max(1, int(max_age_days)) * 86400.0

    remaining_s = expiry_ts - eff_now
    if remaining_s < 0.0:
        return None

    window = max(1.0, float(deadline_window_s))
    tension = max(0.0, min(1.0, _finite_float(loop.get("unresolved_tension", 0.0), 0.0)))
    priority = max(1, min(10, int(loop.get("priority", 5) or 5)))

    near_deadline = remaining_s <= window
    final_surface = surface_count >= OPEN_LOOP_MAX_SURFACES - 1 and remaining_s <= window * 1.5
    high_tension = tension >= 0.70 and remaining_s <= window * 1.5
    if not (near_deadline or final_surface or high_tension):
        return None
    reason = "deadline_imminent" if near_deadline else ("final_surface_window" if final_surface else "high_tension_stalled")
    time_pressure = max(0.0, min(1.0, 1.0 - (remaining_s / window)))
    scarcity_bonus = 0.10 if surface_count >= OPEN_LOOP_MAX_SURFACES - 1 else 0.0
    urgency = min(1.0, round(0.50 * time_pressure + 0.25 * (priority / 10.0) + 0.15 * tension + scarcity_bonus, 4))
    return DeadlineAssessment(
        loop_id=int(loop.get("id", 0) or 0), topic=topic, context_summary=ctx_summary,
        remaining_s=remaining_s, urgency=urgency, priority=priority,
        surface_count=surface_count, unresolved_tension=tension, is_stalled=True, reason=reason,
    )


def find_stalled_deadline_loops(
    memory: Any,
    *,
    now_wall: float | None = None,
    deadline_window_s: float = DEFAULT_DEADLINE_WINDOW_S,
    limit: int = 5,
) -> list[DeadlineAssessment]:
    """Return active open loops stalled near deadline, ordered by urgency descending."""
    if memory is None or not hasattr(memory, "list_open_loops") or int(limit) <= 0:
        return []
    eff_now = float(time.time() if now_wall is None else now_wall)
    assessments: list[DeadlineAssessment] = []
    for loop in memory.list_open_loops(statuses=("open", "surfaced"), limit=25):
        item = assess_open_loop_deadline(
            loop,
            now_wall=eff_now,
            deadline_window_s=deadline_window_s,
        )
        if item is not None:
            assessments.append(item)
    assessments.sort(key=lambda a: (-a.urgency, a.remaining_s, -a.priority, a.loop_id))
    return assessments[: int(limit)]


def build_voice_deadline_nudge(
    assessment: DeadlineAssessment,
    *,
    grounded_locked: bool = False,
) -> str:
    """Render a concise speech-safe reminder string for an approaching open-loop deadline."""
    topic = sanitize_for_speech(assessment.topic).rstrip(".!?")
    if len(topic) > 72:
        topic = topic[:69].rstrip() + "..."
    eta = _format_remaining(assessment.remaining_s)
    if grounded_locked:
        raw = f"Gentle check-in: {topic} expires in {eta}. No pressure—pick it up or shelve it anytime."
    else:
        raw = f"Quick reminder: {topic} hits its deadline in {eta}. Want to wrap it up or snooze it?"
    cleaned = sanitize_for_speech(raw)
    if len(cleaned) > MAX_VOICE_REMINDER_CHARS:
        cleaned = cleaned[: MAX_VOICE_REMINDER_CHARS - 3].rstrip() + "..."
    return cleaned


def trigger_deadline_voice_callback(
    memory: Any,
    *,
    voice_engine: Any = None,
    voice_callback: Callable[[str, DeadlineAssessment], Any] | None = None,
    now_wall: float | None = None,
    deadline_window_s: float = DEFAULT_DEADLINE_WINDOW_S,
    cooldown_s: float = DEFAULT_REMINDER_COOLDOWN_S,
    grounded_locked: bool = False,
    macro_transcript: str = "check open loops",
    mark_surfaced: bool = True,
) -> dict[str, Any]:
    """Check stalled open loops near deadline, trigger voice nudge callback, and apply cooldown."""
    matched = match_voice_macro(macro_transcript)
    macro_name = str(matched["macro"]) if matched else ""
    eff_now = float(time.time() if now_wall is None else now_wall)

    stalled = find_stalled_deadline_loops(memory, now_wall=eff_now, deadline_window_s=deadline_window_s, limit=1)
    if not stalled:
        return {
            "triggered": False, "macro": macro_name, "reason": "no_stalled_deadline_loops",
            "loop_id": None, "spoken_text": "", "dispatched": False, "surfaced": False,
        }
    top = stalled[0]
    spoken = build_voice_deadline_nudge(top, grounded_locked=grounded_locked)
    dispatched = _dispatch_voice(
        spoken, top, voice_engine=voice_engine, voice_callback=voice_callback, grounded_locked=grounded_locked,
    )
    surfaced = False
    if mark_surfaced and top.loop_id > 0:
        surfaced = surface_open_loop(memory, top.loop_id, cooldown_s=cooldown_s, now=eff_now) is not None
    return {
        "triggered": True, "macro": macro_name, "loop_id": top.loop_id, "topic": top.topic,
        "remaining_s": top.remaining_s, "urgency": top.urgency, "reason": top.reason,
        "spoken_text": spoken, "dispatched": dispatched, "surfaced": surfaced,
    }


def _pick_target_loop(memory: Any, *, now_wall: float, deadline_window_s: float) -> dict[str, Any] | None:
    stalled = find_stalled_deadline_loops(
        memory,
        now_wall=now_wall,
        deadline_window_s=deadline_window_s,
        limit=1,
    )
    if stalled and hasattr(memory, "list_open_loops"):
        target_id = stalled[0].loop_id
        for row in memory.list_open_loops(statuses=("open", "surfaced"), limit=25):
            if int(row.get("id", 0) or 0) == target_id:
                return dict(row)
    if hasattr(memory, "list_open_loops"):
        rows = memory.list_open_loops(statuses=("open", "surfaced"), limit=1)
        if rows:
            return dict(rows[0])
    return None


def handle_voice_deadline_transcript(
    memory: Any,
    *,
    transcript: str = "",
    wav_bytes: bytes | None = None,
    model_size: str = "base",
    voice_engine: Any = None,
    voice_callback: Callable[[str, DeadlineAssessment], Any] | None = None,
    now_wall: float | None = None,
    deadline_window_s: float = DEFAULT_DEADLINE_WINDOW_S,
    grounded_locked: bool = False,
) -> dict[str, Any]:
    """Handle spoken deadline macros or create novel deadline open loops from transcript/WAV audio."""
    eff_now = float(time.time() if now_wall is None else now_wall)
    eff_text = " ".join(str(transcript or "").strip().split())
    if not eff_text and wav_bytes:
        eff_text = " ".join(str(transcribe_local_whisper(wav_bytes, model_size=model_size) or "").strip().split())
    if not eff_text:
        return {"action": "noop", "transcript": "", "created": False, "triggered": False}

    matched = match_voice_macro(eff_text)
    if matched and matched.get("macro") in OPEN_LOOP_VOICE_MACROS:
        macro_name = str(matched["macro"])
        if macro_name == "check_open_loops":
            res = trigger_deadline_voice_callback(
                memory,
                voice_engine=voice_engine,
                voice_callback=voice_callback,
                now_wall=eff_now,
                deadline_window_s=deadline_window_s,
                grounded_locked=grounded_locked,
                macro_transcript=eff_text,
            )
            return {"action": macro_name, "transcript": eff_text, **res}

        target = _pick_target_loop(memory, now_wall=eff_now, deadline_window_s=deadline_window_s)
        if target is None:
            return {"action": macro_name, "transcript": eff_text, "triggered": False, "loop_id": None}
        lid = int(target["id"])
        topic = sanitize_for_speech(str(target.get("topic", "")))
        if macro_name == "resolve_open_loop":
            ok = resolve_open_loop(memory, lid, status="resolved", now=eff_now)
            msg = sanitize_for_speech(f"Marked {topic} as resolved.") if ok else ""
            if msg:
                _dispatch_voice(msg, None, voice_engine=voice_engine, grounded_locked=grounded_locked)
            return {"action": macro_name, "transcript": eff_text, "resolved": ok, "loop_id": lid, "spoken_text": msg}

        updated = surface_open_loop(memory, lid, cooldown_s=DEFAULT_REMINDER_COOLDOWN_S, now=eff_now)
        msg = sanitize_for_speech(f"Snoozed {topic} for later.") if updated is not None else ""
        if msg:
            _dispatch_voice(msg, None, voice_engine=voice_engine, grounded_locked=grounded_locked)
        return {"action": macro_name, "transcript": eff_text, "snoozed": updated is not None, "loop_id": lid, "spoken_text": msg}

    if _DEADLINE_INTENT_RE.search(eff_text) and is_novel_memory_candidate(memory, eff_text):
        existing_ids = {
            int(row.get("id", 0) or 0)
            for row in (memory.list_open_loops(statuses=("open", "surfaced"), limit=25) if hasattr(memory, "list_open_loops") else ())
        }
        topic = _LEADING_INTENT_RE.sub("", eff_text).strip(" .!?")[:100] or eff_text[:100]
        loop = create_open_loop(
            memory,
            topic=topic,
            context_summary=eff_text[:240],
            source_type="user_chat",
            source_trust="user_explicit",
            priority=7,
            now=eff_now,
        )
        was_created = int(loop.get("id", 0) or 0) not in existing_ids
        return {
            "action": "created_open_loop" if was_created else "duplicate_open_loop",
            "transcript": eff_text,
            "created": was_created,
            "loop": loop,
        }

    return {"action": "noop", "transcript": eff_text, "created": False, "triggered": False}
