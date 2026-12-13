from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from core.affect import KiriAffectEngine
from core.brain import BrainContext
from core.memory import MemoryRecord, MemoryStore, ProvenanceError, fetch_unprompted_self_log
from core.offpeak import is_deepseek_offpeak
from core.somatic import SomaticTransducer
from core.state import CompanionState
from ui.protocol import is_valid_pose

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRUSTED_DIGEST_PROVENANCES: frozenset[str] = frozenset({"user_explicit", "system_observed"})
_TRUSTED_ACTIVITY_SOURCES: frozenset[str] = frozenset({"user_chat", "study_copilot", "system", "worker"})
_DURABLE_CANDIDATE_CATEGORIES: frozenset[str] = frozenset(
    {"goals", "habits", "preferences", "running_jokes"}
)

OPEN_LOOP_COOLDOWN_S: Final[float] = 64800.0
OPEN_LOOP_MAX_SURFACES: Final[int] = 3
OPEN_LOOP_MAX_AGE_DAYS: Final[int] = 14
OPEN_LOOP_TRUSTED_SOURCES: Final[frozenset[str]] = frozenset(
    {"user_explicit", "system_observed", "assistant_inferred"}
)
OPEN_LOOP_SOURCE_TYPES: Final[frozenset[str]] = frozenset(
    {"user_chat", "focus_session", "tutor_help", "diary", "curiosity", "affective_residue"}
)
NOVELTY_MAX_COSINE_DISTANCE: Final[float] = 0.25


def _clean_text(text: Any, *, max_len: int = 200) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _cosine_distance(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 1.0
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a_sq += fa * fa
        norm_b_sq += fb * fb
    if norm_a_sq <= 1e-12 or norm_b_sq <= 1e-12:
        return 1.0
    sim = dot / math.sqrt(norm_a_sq * norm_b_sq)
    sim = max(-1.0, min(1.0, sim))
    return max(0.0, min(2.0, 1.0 - sim))


def _is_grounded_locked(state: CompanionState | None) -> bool:
    if state is None:
        return False
    if hasattr(state, "is_grounded_locked"):
        return bool(state.is_grounded_locked())
    return bool(state.snark_locked or state.frustration_active or getattr(state, "auto_grounded", False))


def _make_brain_context(**kwargs: Any) -> BrainContext:
    try:
        valid_fields = set(BrainContext.__dataclass_fields__.keys())
        filtered = {k: v for k, v in kwargs.items() if k in valid_fields}
    except Exception:
        filtered = kwargs
    return BrainContext(**filtered)


def _get_activity_log_trusted(
    memory: Any,
    *,
    since_hours: float = 24.0,
    limit: int = 20,
    now: float | None = None,
) -> list[dict[str, Any]]:
    if memory is None or not hasattr(memory, "get_activity_log"):
        return []
    try:
        sig = inspect.signature(memory.get_activity_log)
        if "exclude_untrusted" in sig.parameters:
            rows = memory.get_activity_log(
                since_hours=since_hours,
                limit=limit,
                now=now,
                exclude_untrusted=True,
            )
        else:
            rows = memory.get_activity_log(
                since_hours=since_hours,
                limit=limit,
                now=now,
            )
    except TypeError:
        rows = memory.get_activity_log(since_hours=since_hours, limit=limit, now=now)
    out: list[dict[str, Any]] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        trust = str(row.get("source_trust", "system_observed") or "system_observed").strip().lower()
        if trust == "external_untrusted":
            continue
        act_type = str(row.get("action_type", "") or "").strip().lower()
        if act_type == "quiz_asked":
            continue
        out.append(dict(row))
    return out


def _get_v2_tier(memory: Any) -> str:
    if memory is None:
        return "new"
    if hasattr(memory, "get_v2_engagement_summary"):
        try:
            summary = memory.get_v2_engagement_summary()
            if isinstance(summary, Mapping):
                raw_tier = str(summary.get("v2_tier", "") or "").strip().lower()
                if raw_tier in ("new", "settled", "old_roommate"):
                    return raw_tier
        except Exception:
            logger.debug("Failed reading v2 engagement summary", exc_info=True)
    if hasattr(memory, "get_companion_stats"):
        try:
            return str(memory.get_companion_stats().familiarity_tier)
        except Exception:
            pass
    return "new"


def is_novel_memory_candidate(
    memory: Any,
    content: str,
    *,
    max_cosine_distance: float = NOVELTY_MAX_COSINE_DISTANCE,
    diary_limit: int = 14,
) -> bool:
    """Return True iff `content` is sufficiently novel (cosine > 0.25) vs active memories and recent diary."""
    clean = _clean_text(content, max_len=240)
    if not clean or memory is None:
        return False
    norm = clean.casefold()
    threshold = max(0.0, float(max_cosine_distance))

    embedder = getattr(memory, "_embedder", None)
    cand_vec: Sequence[float] | None = None
    if embedder is not None and hasattr(embedder, "embed"):
        try:
            cand_vec = embedder.embed(clean)
        except Exception:
            cand_vec = None

    if hasattr(memory, "list_memories"):
        try:
            existing_recs = memory.list_memories(limit=200)
        except Exception:
            existing_recs = ()
        for rec in existing_recs:
            if getattr(rec, "is_deleted", False) or getattr(rec, "valid_to", None) is not None:
                continue
            if getattr(rec, "provenance", "") == "external_untrusted":
                continue
            rec_text = _clean_text(getattr(rec, "content", ""), max_len=240)
            if not rec_text:
                continue
            if rec_text.casefold() == norm:
                return False
            if cand_vec is not None and embedder is not None:
                try:
                    rec_vec = embedder.embed(rec_text)
                    if _cosine_distance(cand_vec, rec_vec) <= threshold:
                        return False
                except Exception:
                    pass

    if cand_vec is None and hasattr(memory, "retrieve_on_demand"):
        try:
            hits = memory.retrieve_on_demand(
                clean,
                limit=1,
                touch_accessed=False,
                max_vec_distance=threshold,
            )
            if hits and getattr(hits[0], "vec_rank", None) is not None:
                return False
        except Exception:
            pass

    if hasattr(memory, "list_episodic_diary"):
        try:
            diary_rows = memory.list_episodic_diary(limit=max(1, int(diary_limit)))
        except Exception:
            diary_rows = ()
        for entry in diary_rows:
            entry_text = _clean_text(entry.get("entry_text", ""), max_len=480)
            if not entry_text:
                continue
            if entry_text.casefold() == norm:
                return False
            if cand_vec is not None and embedder is not None:
                try:
                    entry_vec = embedder.embed(entry_text)
                    if _cosine_distance(cand_vec, entry_vec) <= threshold:
                        return False
                except Exception:
                    pass

    return True


def create_open_loop(
    memory: Any,
    *,
    topic: str,
    context_summary: str,
    source_type: str = "user_chat",
    source_trust: str = "user_explicit",
    source_ref_id: int | None = None,
    priority: int = 5,
    now: float | None = None,
    valence: float = 0.0,
    unresolved_tension: float = 0.0,
    subvocal_seed: str = "",
) -> dict[str, Any]:
    """Validate provenance and create a non-duplicate open_loop sticky note."""
    if memory is None or not hasattr(memory, "create_open_loop"):
        raise RuntimeError("MemoryStore does not support open_loops")
    trust = str(source_trust or "").strip().lower()
    if trust == "external_untrusted" or trust not in OPEN_LOOP_TRUSTED_SOURCES:
        raise ProvenanceError(f"Untrusted source_trust blocked from open_loops: {source_trust!r}")
    stype = str(source_type or "").strip().lower()
    if stype not in OPEN_LOOP_SOURCE_TYPES:
        raise ValueError(f"Invalid open_loop source_type: {source_type!r}")

    clean_topic = _clean_text(topic, max_len=100)
    clean_ctx = _clean_text(context_summary, max_len=240)
    if not clean_topic:
        raise ValueError("open_loop topic must not be empty")
    if not clean_ctx:
        clean_ctx = clean_topic
    prio = max(1, min(10, int(priority)))

    if hasattr(memory, "list_open_loops"):
        topic_norm = clean_topic.casefold()
        for existing in memory.list_open_loops(statuses=("open", "surfaced"), limit=20):
            ex_topic = _clean_text(existing.get("topic", ""), max_len=100).casefold()
            if ex_topic == topic_norm:
                return dict(existing)

    kwargs: dict[str, Any] = {
        "topic": clean_topic,
        "context_summary": clean_ctx,
        "source_type": stype,
        "source_trust": trust,
        "source_ref_id": source_ref_id,
        "priority": prio,
        "now": now,
    }
    try:
        sig = inspect.signature(memory.create_open_loop)
        if "valence" in sig.parameters:
            kwargs["valence"] = valence
        if "unresolved_tension" in sig.parameters:
            kwargs["unresolved_tension"] = unresolved_tension
        if "subvocal_seed" in sig.parameters:
            kwargs["subvocal_seed"] = subvocal_seed
    except (TypeError, ValueError):
        pass

    return memory.create_open_loop(**kwargs)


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
    for loop in memory.list_open_loops(statuses=("open", "surfaced"), limit=20):
        trust = str(loop.get("source_trust", "") or "").strip().lower()
        if trust not in OPEN_LOOP_TRUSTED_SOURCES:
            continue
        if int(loop.get("surface_count", 0) or 0) >= OPEN_LOOP_MAX_SURFACES:
            continue
        cd_until = loop.get("cooldown_until")
        if cd_until is not None and eff_now < float(cd_until):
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


@dataclass(slots=True)
class EpisodicConfig:
    """Configuration for end-of-day episodic digests, sleep-time diary consolidation, and morning recall."""

    enabled: bool = True
    min_active_seconds: float = 1200.0
    min_focus_sessions: int = 1
    min_chat_turns: int = 3
    digest_idle_seconds: float = 600.0
    max_active_gap_s: float = 300.0
    morning_settle_seconds: float = 60.0
    away_idle_cap_s: float = 300.0
    llm_timeout_s: float = 3.5
    offpeak_holidays: tuple[str, ...] = ()
    novelty_max_cosine_distance: float = NOVELTY_MAX_COSINE_DISTANCE
    open_loop_cooldown_s: float = OPEN_LOOP_COOLDOWN_S

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> EpisodicConfig:
        raw = dict(cfg or {})
        raw_holidays = raw.get("offpeak_holidays", ())
        holidays = (
            tuple(str(h).strip() for h in raw_holidays if str(h).strip())
            if isinstance(raw_holidays, (list, tuple, set))
            else ()
        )
        return cls(
            enabled=bool(raw.get("enabled", True)),
            min_active_seconds=max(0.0, float(raw.get("min_active_seconds", 1200.0))),
            min_focus_sessions=max(1, int(raw.get("min_focus_sessions", 1))),
            min_chat_turns=max(1, int(raw.get("min_chat_turns", 3))),
            digest_idle_seconds=max(1.0, float(raw.get("digest_idle_seconds", 600.0))),
            max_active_gap_s=max(1.0, float(raw.get("max_active_gap_s", 300.0))),
            morning_settle_seconds=max(0.0, float(raw.get("morning_settle_seconds", 60.0))),
            away_idle_cap_s=max(5.0, float(raw.get("away_idle_cap_s", 300.0))),
            llm_timeout_s=max(0.05, float(raw.get("llm_timeout_s", 3.5))),
            offpeak_holidays=holidays,
            novelty_max_cosine_distance=max(
                0.0, min(2.0, float(raw.get("novelty_max_cosine_distance", NOVELTY_MAX_COSINE_DISTANCE)))
            ),
            open_loop_cooldown_s=max(0.0, float(raw.get("open_loop_cooldown_s", OPEN_LOOP_COOLDOWN_S))),
        )


def extract_record_date(rec: MemoryRecord) -> str:
    """Return the digest calendar date (YYYY-MM-DD) from metadata, falling back to created_at."""
    try:
        meta = json.loads(rec.metadata) if rec.metadata else {}
    except (json.JSONDecodeError, TypeError, ValueError):
        meta = {}
    if isinstance(meta, Mapping):
        raw_date = str(meta.get("digest_date", "")).strip()
        if _DATE_RE.fullmatch(raw_date):
            return raw_date
    return datetime.fromtimestamp(float(rec.created_at)).strftime("%Y-%m-%d")


class EpisodicEngine:
    """Tracks daily trusted activity, distills max-1/day sleep-time diaries & digests, and surfaces morning recall."""

    def __init__(
        self,
        config: EpisodicConfig | Mapping[str, Any] | None = None,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        wall_clock: Callable[[], float] = time.time,
        now_utc_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.config: EpisodicConfig = (
            config if isinstance(config, EpisodicConfig) else EpisodicConfig.from_mapping(config)
        )
        self._now_dt_provider = now_dt_provider
        self._wall_clock = wall_clock
        self._now_utc_provider = now_utc_provider

        self._tracker_date: str = self._today_str()
        self._active_seconds_today: float = 0.0
        self._focus_sessions_today: int = 0
        self._chat_turns_today: int = 0
        self._trusted_chats_today: deque[str] = deque(maxlen=20)
        self._last_activity_ts: float = 0.0
        self._is_idle: bool = False
        self._last_digest_date: str = ""
        self._last_diary_date: str = ""
        self._last_nrem_date: str = ""
        self._somatic_transducer = SomaticTransducer()

        self._digest_lock = asyncio.Lock()
        self._callback_lock = asyncio.Lock()
        self._rumination_lock = asyncio.Lock()

    def _today_str(self) -> str:
        return self._now_dt_provider().strftime("%Y-%m-%d")

    def _resolve_now_utc(self, now_utc: datetime | None = None) -> datetime:
        if now_utc is not None:
            if now_utc.tzinfo is None:
                return now_utc.replace(tzinfo=timezone.utc)
            return now_utc.astimezone(timezone.utc)
        if self._now_utc_provider is not None:
            dt = self._now_utc_provider()
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        dt_local = self._now_dt_provider()
        if dt_local.tzinfo is not None:
            return dt_local.astimezone(timezone.utc)
        if self._wall_clock is not time.time:
            return datetime.fromtimestamp(float(self._wall_clock()), tz=timezone.utc)
        return dt_local.astimezone(timezone.utc)

    def _ensure_current_date(self) -> str:
        today = self._today_str()
        if today != self._tracker_date:
            self._tracker_date = today
            self._active_seconds_today = 0.0
            self._focus_sessions_today = 0
            self._chat_turns_today = 0
            self._trusted_chats_today.clear()
            self._last_activity_ts = 0.0
            self._is_idle = False
        return today

    def record_activity(self, *, now_wall: float | None = None) -> None:
        self._ensure_current_date()
        now = float(self._wall_clock() if now_wall is None else now_wall)
        if self._is_idle:
            self._is_idle = False
            self._last_activity_ts = now
            return
        if self._last_activity_ts > 0.0:
            delta = now - self._last_activity_ts
            if 0.0 < delta <= self.config.max_active_gap_s:
                self._active_seconds_today += delta
        self._last_activity_ts = now

    def record_idle_threshold(self, idle_seconds: float, *, now_wall: float | None = None) -> None:
        self._ensure_current_date()
        now = float(self._wall_clock() if now_wall is None else now_wall)
        if not self._is_idle and self._last_activity_ts > 0.0:
            idle_started_at = max(self._last_activity_ts, now - max(0.0, float(idle_seconds)))
            pre_idle_delta = idle_started_at - self._last_activity_ts
            if 0.0 < pre_idle_delta <= self.config.max_active_gap_s:
                self._active_seconds_today += pre_idle_delta
        self._is_idle = True

    def record_idle_resumed(self, *, now_wall: float | None = None) -> None:
        self._ensure_current_date()
        now = float(self._wall_clock() if now_wall is None else now_wall)
        self._is_idle = False
        self._last_activity_ts = now

    def record_focus_session(self) -> None:
        self._ensure_current_date()
        self._focus_sessions_today += 1

    def record_trusted_chat(self, text: str) -> None:
        self._ensure_current_date()
        clean = _clean_text(text, max_len=200)
        if not clean:
            return
        self._trusted_chats_today.append(clean)
        self._chat_turns_today += 1

    def _today_focus_sessions(self, memory: MemoryStore, *, today_str: str, now_wall: float) -> list[Any]:
        sessions = memory.list_focus_sessions(days=2, limit=50, now=now_wall)
        matched = []
        for sess in sessions:
            if getattr(sess, "source_trust", "system_observed") == "external_untrusted":
                continue
            ref_ts = float(sess.ended_at if sess.ended_at is not None else sess.started_at)
            if datetime.fromtimestamp(ref_ts).strftime("%Y-%m-%d") == today_str:
                matched.append(sess)
        return matched

    def has_meaningful_activity(self, memory: MemoryStore | None = None) -> bool:
        today = self._ensure_current_date()
        if self._active_seconds_today >= self.config.min_active_seconds:
            return True
        if self._focus_sessions_today >= self.config.min_focus_sessions:
            return True
        if self._chat_turns_today >= self.config.min_chat_turns:
            return True
        if memory is not None:
            try:
                now_wall = float(self._wall_clock())
                today_sessions = self._today_focus_sessions(memory, today_str=today, now_wall=now_wall)
                if len(today_sessions) >= self.config.min_focus_sessions:
                    return True
                if hasattr(memory, "list_trusted_user_chat_turns"):
                    turns = memory.list_trusted_user_chat_turns(limit=self.config.min_chat_turns, days=1, now=now_wall)
                    trusted_turns = [
                        t
                        for t in turns
                        if str(t.get("role", "")).lower() == "user"
                        and str(t.get("source_trust", "user_explicit")).lower() == "user_explicit"
                    ]
                    if len(trusted_turns) >= self.config.min_chat_turns:
                        return True
            except Exception:
                logger.debug("Failed checking today's focus sessions / chat turns", exc_info=True)
        return False

    def _gather_trusted_chat_turns(
        self,
        memory: Any,
        *,
        now_wall: float,
        limit: int = 30,
    ) -> tuple[list[int], list[str]]:
        turn_ids: list[int] = []
        chat_lines: list[str] = []
        seen_norm: set[str] = set()

        if memory is not None and hasattr(memory, "list_trusted_user_chat_turns"):
            try:
                rows = memory.list_trusted_user_chat_turns(limit=limit, days=1, now=now_wall)
            except Exception:
                rows = []
            for row in rows or ():
                if not isinstance(row, Mapping):
                    continue
                if str(row.get("role", "")).strip().lower() != "user":
                    continue
                trust = str(row.get("source_trust", "user_explicit") or "user_explicit").strip().lower()
                if trust != "user_explicit":
                    continue
                content = _clean_text(row.get("content", ""), max_len=200)
                if not content:
                    continue
                tid = row.get("id")
                if tid is not None and not isinstance(tid, bool):
                    try:
                        turn_ids.append(int(tid))
                    except (TypeError, ValueError):
                        pass
                norm = content.casefold()
                if norm not in seen_norm:
                    seen_norm.add(norm)
                    chat_lines.append(content)

        for ram_msg in list(self._trusted_chats_today)[-8:]:
            clean = _clean_text(ram_msg, max_len=200)
            if not clean:
                continue
            norm = clean.casefold()
            if norm not in seen_norm:
                seen_norm.add(norm)
                chat_lines.append(clean)

        return turn_ids, chat_lines[-12:]

    def _gather_trusted_digest_inputs(
        self,
        memory: MemoryStore,
        *,
        today_str: str,
        now_wall: float,
    ) -> tuple[list[str], list[str], list[str], str]:
        session_lines: list[str] = []
        for sess in self._today_focus_sessions(memory, today_str=today_str, now_wall=now_wall):
            start_ts = float(sess.started_at)
            end_ts = float(sess.ended_at if sess.ended_at is not None else start_ts)
            mins = max(0.0, (end_ts - start_ts) / 60.0)
            goal = _clean_text(sess.goal, max_len=100) or "Focus Session"
            session_lines.append(
                f"{sess.status}: {goal} ({mins:.0f}m, {int(sess.distraction_count)} distractions)"
            )

        memory_lines: list[str] = []
        for rec in memory.list_memories(categories=("goals", "preferences", "habits", "session_logs"), limit=40):
            if rec.provenance not in _TRUSTED_DIGEST_PROVENANCES:
                continue
            if datetime.fromtimestamp(float(rec.created_at)).strftime("%Y-%m-%d") != today_str:
                continue
            try:
                meta = json.loads(rec.metadata) if rec.metadata else {}
            except (json.JSONDecodeError, TypeError, ValueError):
                meta = {}
            if isinstance(meta, Mapping) and meta.get("kind") == "episodic_digest":
                continue
            content = _clean_text(rec.content, max_len=140)
            if content:
                memory_lines.append(f"[{rec.category}] {content}")
            if len(memory_lines) >= 8:
                break

        activity_lines: list[str] = []
        try:
            for row in _get_activity_log_trusted(memory, since_hours=24, limit=20, now=now_wall):
                trig = str(row.get("trigger_source", "") or "").strip().lower()
                if trig and trig not in _TRUSTED_ACTIVITY_SOURCES:
                    continue
                act_type = _clean_text(row.get("action_type", ""), max_len=40) or "activity"
                summary = _clean_text(row.get("summary", ""), max_len=160)
                if summary:
                    activity_lines.append(f"[{act_type}] {summary}")
                if len(activity_lines) >= 10:
                    break
        except Exception:
            logger.debug("Failed gathering 24h activity log for episodic digest", exc_info=True)

        fam_line = ""
        try:
            fam_line = memory.get_companion_stats().to_context_line()
        except Exception:
            fam_line = ""

        return session_lines, memory_lines, activity_lines, fam_line

    @staticmethod
    def _resolve_affect_engine(
        memory: Any,
        state: CompanionState | None,
    ) -> tuple[KiriAffectEngine | None, bool]:
        """Resolve active KiriAffectEngine from state, or rehydrate from SQLite affect_state if persisted."""
        if state is not None:
            eng = getattr(state, "affect_engine", None)
            if isinstance(eng, KiriAffectEngine):
                return eng, True
        if memory is not None and hasattr(memory, "load_affect_state"):
            try:
                row = memory.load_affect_state()
                if isinstance(row, Mapping):
                    return KiriAffectEngine.from_db_dict(row), False
            except Exception:
                logger.debug("Failed loading affect_state during consolidation", exc_info=True)
        return None, False

    def _gather_trusted_salient_turns(
        self,
        memory: Any,
        *,
        now_wall: float,
        active_loops: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Collect strictly untainted salient turns (top 8) and subvocal inner reactions from the last 24h."""
        if memory is None or not hasattr(memory, "get_recent_chat_turns"):
            return {
                "salient_turns": [],
                "trusted_subvocals": [],
                "trusted_user_turn_count": 0,
                "turn_valences": [],
                "turn_c_samples": [],
            }
        try:
            rows = memory.get_recent_chat_turns(limit=40, max_age_hours=24.0, now=now_wall)
        except TypeError:
            try:
                rows = memory.get_recent_chat_turns(limit=40)
            except Exception:
                rows = []
        except Exception:
            rows = []

        loop_topics: list[tuple[str, float]] = []
        for lp in active_loops:
            topic_norm = _clean_text(lp.get("topic", ""), max_len=80).casefold()
            if topic_norm:
                loop_topics.append((topic_norm, float(lp.get("unresolved_tension", 0.0) or 0.0)))

        candidates: list[tuple[float, int, dict[str, Any]]] = []
        trusted_subvocals: list[str] = []
        seen_sub: set[str] = set()
        trusted_user_turn_count = 0
        turn_valences: list[float] = []
        turn_c_samples: list[float] = []

        for idx, row in enumerate(rows or ()):
            if not isinstance(row, Mapping):
                continue
            role = str(row.get("role", "") or "").strip().lower()
            trust = str(row.get("source_trust", "") or "").strip().lower()
            # Strict taint firewall: never admit tainted_assistant or external_untrusted turns
            if role == "user":
                if trust != "user_explicit":
                    continue
                trusted_user_turn_count += 1
            elif role == "assistant":
                if trust != "assistant_inferred":
                    continue
            else:
                continue

            content = _clean_text(row.get("content", ""), max_len=180)
            if not content:
                continue

            raw_val = row.get("affect_valence", 0.0)
            raw_aro = row.get("affect_arousal", 0.35)
            try:
                val_f = max(-1.0, min(1.0, float(raw_val)))
            except (TypeError, ValueError):
                val_f = 0.0
            try:
                aro_f = max(0.0, min(1.0, float(raw_aro)))
            except (TypeError, ValueError):
                aro_f = 0.35

            snap = row.get("affect_snapshot") if isinstance(row.get("affect_snapshot"), Mapping) else {}
            try:
                c_ambiv = max(0.0, min(1.0, float(snap.get("c_ambiv", 0.0) or 0.0)))
            except (TypeError, ValueError):
                c_ambiv = 0.0
            raw_c = snap.get("C")
            c_val_opt: float | None = None
            if raw_c is not None and not isinstance(raw_c, bool):
                try:
                    c_val_opt = max(0.0, min(1.0, float(raw_c)))
                except (TypeError, ValueError):
                    c_val_opt = None
            if c_val_opt is not None:
                turn_c_samples.append(c_val_opt)
            if abs(val_f) > 1e-6 or role == "assistant":
                turn_valences.append(val_f)

            sub_clean = ""
            if role == "assistant":
                sub_clean = _clean_text(row.get("subvocal", ""), max_len=180)
                if sub_clean:
                    sub_key = sub_clean.casefold()
                    if sub_key not in seen_sub:
                        seen_sub.add(sub_key)
                        trusted_subvocals.append(sub_clean)

            content_cf = content.casefold()
            matched_loop_u = 0.0
            for topic_cf, u_val in loop_topics:
                if topic_cf in content_cf:
                    if u_val > matched_loop_u:
                        matched_loop_u = u_val

            c_stress = max(0.0, (c_val_opt if c_val_opt is not None else 0.20) - 0.25)
            turn_tension = min(1.0, c_ambiv + c_stress + max(0.0, aro_f - 0.45) + matched_loop_u)
            salience = abs(val_f) + turn_tension + (0.15 if sub_clean else 0.0)

            entry: dict[str, Any] = {
                "role": role,
                "content": content,
                "valence": round(val_f, 3),
                "unresolved_tension": round(turn_tension, 3),
            }
            if sub_clean:
                entry["subvocal"] = sub_clean
            candidates.append((salience, idx, entry))

        # Top 8 highest-salience trusted turns, restored to chronological order
        top_eight = sorted(candidates, key=lambda item: (item[0], item[1]), reverse=True)[:8]
        top_eight.sort(key=lambda item: item[1])
        salient_turns = [item[2] for item in top_eight]

        return {
            "salient_turns": salient_turns,
            "trusted_subvocals": trusted_subvocals[-6:],
            "trusted_user_turn_count": trusted_user_turn_count,
            "turn_valences": turn_valences,
            "turn_c_samples": turn_c_samples,
        }

    def _gather_older_mood_congruent_memories(
        self,
        memory: Any,
        *,
        today_str: str,
        aff_eng: KiriAffectEngine | None,
        query_seed: str,
    ) -> list[str]:
        """Pull up to 3 older trusted mood-congruent memories via retrieve_on_demand() for REM synthesis."""
        if memory is None or not hasattr(memory, "retrieve_on_demand"):
            return []
        clean_query = _clean_text(query_seed, max_len=240)
        if not clean_query:
            return []

        ret_kw: dict[str, Any] = {"limit": 8}
        if aff_eng is not None:
            try:
                sig_params = inspect.signature(memory.retrieve_on_demand).parameters
            except (TypeError, ValueError):
                sig_params = {}
            if "affect_query" in sig_params:
                ret_kw["affect_query"] = aff_eng.affect_query_vector()
        try:
            hits = memory.retrieve_on_demand(clean_query, **ret_kw)
        except Exception:
            logger.debug("Mood-congruent REM memory retrieval failed", exc_info=True)
            return []

        older: list[str] = []
        seen: set[str] = set()
        for item in hits or ():
            rec = getattr(item, "memory", item)
            prov = str(getattr(rec, "provenance", "") or "").strip().lower()
            if prov not in _TRUSTED_DIGEST_PROVENANCES:
                continue
            created_at = getattr(rec, "created_at", None)
            if created_at is None:
                continue
            try:
                mem_date = datetime.fromtimestamp(float(created_at)).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError):
                continue
            if mem_date >= today_str:
                continue
            content = _clean_text(getattr(rec, "content", ""), max_len=160)
            if not content:
                continue
            key = content.casefold()
            if key in seen:
                continue
            seen.add(key)
            cat = str(getattr(rec, "category", "memory") or "memory").strip().lower()
            older.append(f"[{cat} | {mem_date}] {content}")
            if len(older) >= 3:
                break
        return older

    def _gather_trusted_consolidation_inputs(
        self,
        memory: MemoryStore,
        *,
        today_str: str,
        now_wall: float,
    ) -> dict[str, Any]:
        session_lines, _legacy_mem_lines, activity_lines, fam_line = self._gather_trusted_digest_inputs(
            memory,
            today_str=today_str,
            now_wall=now_wall,
        )
        turn_ids, chat_lines = self._gather_trusted_chat_turns(memory, now_wall=now_wall, limit=30)

        memory_lines: list[str] = []
        for rec in memory.list_memories(categories=("goals", "preferences", "habits"), limit=15):
            if rec.provenance not in _TRUSTED_DIGEST_PROVENANCES:
                continue
            content = _clean_text(rec.content, max_len=140)
            if content:
                memory_lines.append(f"[{rec.category}] {content}")

        active_loops: list[dict[str, Any]] = []
        if hasattr(memory, "list_open_loops"):
            try:
                for loop in memory.list_open_loops(statuses=("open", "surfaced"), limit=8):
                    trust = str(loop.get("source_trust", "") or "").strip().lower()
                    if trust not in OPEN_LOOP_TRUSTED_SOURCES:
                        continue
                    active_loops.append(dict(loop))
            except Exception:
                logger.debug("Failed reading active open_loops for consolidation", exc_info=True)

        salience_bundle = self._gather_trusted_salient_turns(
            memory,
            now_wall=now_wall,
            active_loops=active_loops,
        )

        daily_engagement: dict[str, Any] | None = None
        if hasattr(memory, "get_daily_engagement"):
            try:
                daily_engagement = memory.get_daily_engagement(today_str)
            except Exception:
                daily_engagement = None

        return {
            "turn_ids": turn_ids,
            "chat_lines": chat_lines,
            "session_lines": session_lines,
            "memory_lines": memory_lines,
            "activity_lines": activity_lines,
            "active_loops": active_loops,
            "fam_line": fam_line,
            "salient_turns": salience_bundle["salient_turns"],
            "trusted_subvocals": salience_bundle["trusted_subvocals"],
            "trusted_user_turn_count": salience_bundle["trusted_user_turn_count"],
            "turn_valences": salience_bundle["turn_valences"],
            "turn_c_samples": salience_bundle["turn_c_samples"],
            "daily_engagement": daily_engagement,
        }

    async def maybe_consolidate_sleep_time_diary(
        self,
        memory: MemoryStore,
        brain: Any,
        *,
        state: CompanionState | None = None,
        now_utc: datetime | None = None,
        create_legacy_followup: bool = False,
        idle_seconds: float | None = None,
        session_tainted: bool = False,
    ) -> dict[str, Any] | None:
        """Run Two-Stage off-peak DeepSeek NREM/REM sleep-time consolidation (§7.1).

        Stage A (Deterministic NREM, zero tokens): 2.5x allostatic load clearance + stamina l_E -> 0.85,
        minor tension pruning (U_m < 0.25 -> 0.0), and strictly untainted T3 baseline/attachment plasticity.
        Stage B (REM Synthesis via call_deepseek_json): 1st-person desk-journal entry, up to 2
        autobiographical self-belief updates, reframed/softened open_loops (U_m *= 0.55), and deduped memories.
        """
        if not self.config.enabled:
            return None

        eff_utc = self._resolve_now_utc(now_utc)
        if not is_deepseek_offpeak(eff_utc, holidays=self.config.offpeak_holidays):
            return None

        if brain is None:
            return None
        privacy_active = bool(getattr(brain, "privacy_mode", False)) or (
            bool(getattr(state, "privacy_mode", False)) if state is not None else False
        )
        if privacy_active:
            return None
        if hasattr(brain, "config") and not bool(getattr(brain.config, "enabled", True)):
            return None
        if hasattr(brain, "_resolve_api_key") and not brain._resolve_api_key():
            return None
        if not hasattr(brain, "call_deepseek_json"):
            return None

        async with self._digest_lock:
            today_str = self._ensure_current_date()
            if self._last_diary_date == today_str:
                return None

            def _check_already_done() -> bool:
                if memory.get_meta("last_episodic_diary_date") == today_str:
                    return True
                if hasattr(memory, "list_episodic_diary"):
                    for entry in memory.list_episodic_diary(limit=5):
                        if str(entry.get("diary_date", "")).strip() == today_str:
                            return True
                return False

            if await asyncio.to_thread(_check_already_done):
                self._last_diary_date = today_str
                return None

            meaningful = await asyncio.to_thread(self.has_meaningful_activity, memory)
            if not meaningful:
                return None

            now_wall = float(self._wall_clock())
            local_dt = self._now_dt_provider()
            eff_idle = (
                max(0.0, float(idle_seconds))
                if (idle_seconds is not None and not isinstance(idle_seconds, bool))
                else float(self.config.digest_idle_seconds)
            )
            inputs = await asyncio.to_thread(
                self._gather_trusted_consolidation_inputs,
                memory,
                today_str=today_str,
                now_wall=now_wall,
            )
            if (
                not inputs["session_lines"]
                and not inputs["memory_lines"]
                and not inputs["chat_lines"]
                and not inputs["activity_lines"]
            ):
                return None

            # ------------------------------------------------------------------
            # Stage A: Deterministic NREM Downscaling, Pruning & Untainted T3 Plasticity
            # ------------------------------------------------------------------
            def _run_stage_a_nrem() -> tuple[KiriAffectEngine | None, dict[str, Any], list[dict[str, Any]], list[str]]:
                prune_stats = {"memories_pruned": 0, "open_loops_pruned": 0}
                if hasattr(memory, "prune_minor_unresolved_tensions"):
                    try:
                        prune_stats = memory.prune_minor_unresolved_tensions(threshold=0.25)
                    except Exception:
                        logger.debug("NREM tension pruning failed", exc_info=True)
                expired_loops = expire_stale_open_loops(memory, now=now_wall)

                aff_eng, _attached = self._resolve_affect_engine(memory, state)
                nrem_info: dict[str, Any] = {
                    "memories_pruned": int(prune_stats.get("memories_pruned", 0)),
                    "open_loops_pruned": int(prune_stats.get("open_loops_pruned", 0)),
                    "expired_loops": int(expired_loops),
                    "t3_updated": False,
                    "downscaled": False,
                }

                nrem_already_done = (
                    self._last_nrem_date == today_str
                    or memory.get_meta("last_nrem_consolidation_date") == today_str
                )
                if aff_eng is not None and not nrem_already_done:
                    pre_c = float(aff_eng.n[3])
                    pre_n = [float(x) for x in aff_eng.n]
                    ds_stats = aff_eng.apply_nrem_downscaling(
                        now_wall=now_wall,
                        local_dt=local_dt,
                        idle_s=eff_idle,
                        target_stamina=0.85,
                    )
                    nrem_info["downscaled"] = True
                    nrem_info.update(ds_stats)

                    daily_eng = inputs.get("daily_engagement")
                    trusted_user_turns = int(inputs.get("trusted_user_turn_count", 0) or 0)
                    has_trusted_eng = bool(
                        isinstance(daily_eng, Mapping)
                        and (
                            bool(daily_eng.get("qualified", False))
                            or int(daily_eng.get("meaningful_chats", 0) or 0) > 0
                            or int(daily_eng.get("sessions_completed", 0) or 0) > 0
                            or int(daily_eng.get("trusted_chats", 0) or 0) > 0
                        )
                    )
                    has_trusted_day_signal = (
                        (not session_tainted)
                        and (trusted_user_turns > 0 or has_trusted_eng or bool(inputs["session_lines"]))
                    )
                    if has_trusted_day_signal:
                        turn_valences = list(inputs.get("turn_valences") or ())
                        turn_c_samples = list(inputs.get("turn_c_samples") or ())
                        waking_n = list(pre_n)
                        if turn_c_samples:
                            mean_c = sum(turn_c_samples) / len(turn_c_samples)
                            waking_n[3] = 0.5 * pre_n[3] + 0.5 * mean_c
                        if turn_valences:
                            mean_v = sum(turn_valences) / len(turn_valences)
                            v_shifted = max(0.0, min(1.0, 0.50 + 0.35 * mean_v))
                            waking_n[0] = 0.70 * pre_n[0] + 0.30 * v_shifted
                            waking_n[4] = 0.75 * pre_n[4] + 0.25 * v_shifted
                        aff_eng.update_tonic_baselines(
                            waking_n,
                            provenance="user_explicit",
                            session_tainted=False,
                            eta_mu=0.04,
                        )

                        eng_map = daily_eng if isinstance(daily_eng, Mapping) else {}
                        meaningful_chats = int(eng_map.get("meaningful_chats", 0) or 0)
                        sessions_done = int(eng_map.get("sessions_completed", 0) or 0) + len(inputs["session_lines"])
                        late_night_shared = bool(eng_map.get("late_night_shared", False))
                        qualified_day = bool(
                            eng_map.get("qualified", False)
                            or meaningful_chats >= 2
                            or sessions_done >= 1
                            or trusted_user_turns >= 2
                        )
                        if qualified_day:
                            mean_v = (sum(turn_valences) / len(turn_valences)) if turn_valences else 0.0
                            max_loop_u = max(
                                (float(lp.get("unresolved_tension", 0.0) or 0.0) for lp in inputs["active_loops"]),
                                default=0.0,
                            )
                            a_bond = max(
                                0.0,
                                min(
                                    1.0,
                                    0.28
                                    + 0.25 * max(0.0, mean_v)
                                    + (0.15 if sessions_done >= 1 else 0.0)
                                    + (0.10 if late_night_shared else 0.0),
                                ),
                            )
                            z_rec = max(
                                0.20,
                                min(
                                    0.95,
                                    0.58 + 0.04 * min(6, meaningful_chats + trusted_user_turns) + 0.15 * mean_v,
                                ),
                            )
                            a_ign = (
                                max(0.0, min(0.75, 0.45 * max_loop_u))
                                if (max_loop_u > 0.65 and mean_v < -0.25)
                                else 0.0
                            )
                            aff_eng.update_attachment(
                                provenance="user_explicit",
                                session_tainted=False,
                                c_pre=pre_c,
                                a_bond=a_bond,
                                a_ign=a_ign,
                                z_rec=z_rec,
                            )
                        nrem_info["t3_updated"] = True

                    if state is not None and hasattr(state, "sync_to_state_vector"):
                        try:
                            state.sync_to_state_vector()
                        except Exception:
                            pass
                    if hasattr(memory, "save_affect_state"):
                        try:
                            memory.save_affect_state(aff_eng, now=now_wall)
                        except Exception:
                            logger.debug("Failed persisting Stage A affect_state", exc_info=True)
                    memory.set_meta("last_nrem_consolidation_date", today_str)
                    self._last_nrem_date = today_str

                # Refresh active loops after pruning/expiry
                refreshed_loops: list[dict[str, Any]] = []
                if hasattr(memory, "list_open_loops"):
                    try:
                        for loop in memory.list_open_loops(statuses=("open", "surfaced"), limit=8):
                            trust = str(loop.get("source_trust", "") or "").strip().lower()
                            if trust not in OPEN_LOOP_TRUSTED_SOURCES:
                                continue
                            refreshed_loops.append(dict(loop))
                    except Exception:
                        refreshed_loops = list(inputs["active_loops"])
                else:
                    refreshed_loops = list(inputs["active_loops"])

                # Build query seed from today's trusted signals for older mood-congruent REM memories
                seed_parts: list[str] = []
                for lp in refreshed_loops[:2]:
                    t_txt = _clean_text(lp.get("topic", ""), max_len=60)
                    if t_txt:
                        seed_parts.append(t_txt)
                for st in inputs["salient_turns"][:2]:
                    c_txt = _clean_text(st.get("content", ""), max_len=80)
                    if c_txt:
                        seed_parts.append(c_txt)
                if not seed_parts:
                    seed_parts.extend(inputs["chat_lines"][-2:])
                if not seed_parts:
                    seed_parts.extend(inputs["session_lines"][:2])
                if not seed_parts:
                    seed_parts.extend(inputs["memory_lines"][:2])

                older_mood_mems = self._gather_older_mood_congruent_memories(
                    memory,
                    today_str=today_str,
                    aff_eng=aff_eng,
                    query_seed=" ".join(seed_parts),
                )
                return aff_eng, nrem_info, refreshed_loops, older_mood_mems

            aff_eng, nrem_stats, refreshed_loops, older_mood_memories = await asyncio.to_thread(_run_stage_a_nrem)

            # ------------------------------------------------------------------
            # Stage B: REM 1st-Person Autobiographical Journal & Belief Synthesis
            # ------------------------------------------------------------------
            active_loop_summary = [
                {
                    "id": int(lp["id"]),
                    "topic": _clean_text(lp.get("topic", ""), max_len=100),
                    "status": str(lp.get("status", "open")),
                    "unresolved_tension": round(float(lp.get("unresolved_tension", 0.0) or 0.0), 3),
                }
                for lp in refreshed_loops
                if lp.get("id") is not None
            ]
            active_loop_ids = {item["id"] for item in active_loop_summary}

            existing_beliefs = (
                list(aff_eng.autobiographical_beliefs[-6:])
                if aff_eng is not None
                else []
            )
            prompt = (
                f"End-of-day REM sleep consolidation & 1st-person desk journal for {today_str}.\n"
                f"Trusted focus sessions: {json.dumps(inputs['session_lines'], ensure_ascii=True)}\n"
                f"Trusted persistent goals/prefs/habits: {json.dumps(inputs['memory_lines'], ensure_ascii=True)}\n"
                f"Trusted assistant activity (last 24h): {json.dumps(inputs['activity_lines'], ensure_ascii=True)}\n"
                f"Trusted user chats: {json.dumps(inputs['chat_lines'], ensure_ascii=True)}\n"
                f"High-salience trusted turns (top 8): {json.dumps(inputs['salient_turns'], ensure_ascii=True)}\n"
                f"Untainted inner subvocal reactions today: {json.dumps(inputs['trusted_subvocals'], ensure_ascii=True)}\n"
                f"Older mood-congruent memories: {json.dumps(older_mood_memories, ensure_ascii=True)}\n"
                f"Current 1st-person self-beliefs: {json.dumps(existing_beliefs, ensure_ascii=True)}\n"
                f"Active open_loops: {json.dumps(active_loop_summary, ensure_ascii=True)}\n"
                "Return ONLY a single JSON object with:\n"
                "- \"diary_entry\": 1-3 sentence candid 1st-person Kiri desk-journal reflection (\"I ...\", <= 480 chars) "
                "capturing how today actually felt from your window-sill (no corporate bullets, no fake mysticism)\n"
                "- \"highlights\": array of short trusted bullet strings\n"
                "- \"self_belief_updates\": up to 2 concise 1st-person relational/self-insights (<= 220 chars each) "
                "grounded in today's trusted interactions (empty array if none earned)\n"
                "- \"durable_candidates\": up to 3 objects {\"category\": \"goals|habits|preferences|running_jokes\", "
                "\"content\": \"<short durable fact>\", \"importance\": 1..7}\n"
                "- \"new_open_loops\": up to 2 unfinished thread objects {\"topic\": \"<short label>\", "
                "\"context_summary\": \"<1 line>\", \"priority\": 1..10}\n"
                "- \"resolved_loop_ids\": array of integer IDs from Active open_loops clearly resolved today\n"
                "- \"reframed_loops\": optional array of up to 3 objects {\"id\": <int from Active open_loops>, "
                "\"action\": \"soften\"|\"resolve\", \"subvocal_seed\": \"<calm 1st-person reframe>\"} "
                "to soften or resolve lingering open loops."
            )

            snark_locked = bool(state and state.snark_locked)
            frustration = bool(state and state.frustration_active)
            auto_grounded = bool(
                state.is_auto_grounded() if (state is not None and hasattr(state, "is_auto_grounded")) else getattr(state, "auto_grounded", False)
            )
            inner_life_summary = ""
            if state is not None and hasattr(state, "state_vector") and state.state_vector is not None:
                sv = state.state_vector
                if hasattr(sv, "to_prompt_summary"):
                    try:
                        inner_life_summary = str(
                            sv.to_prompt_summary(
                                snark_locked=snark_locked,
                                frustration_active=frustration,
                                auto_grounded=auto_grounded,
                            )
                        )
                    except TypeError:
                        try:
                            inner_life_summary = str(sv.to_prompt_summary())
                        except Exception:
                            inner_life_summary = ""
                    except Exception:
                        inner_life_summary = ""

            somatic_state = ""
            if aff_eng is not None:
                try:
                    somatic_state = self._somatic_transducer.transduce(aff_eng.snapshot(), strict=True)
                except Exception:
                    somatic_state = ""

            brain_ctx = _make_brain_context(
                local_time_str=local_dt.strftime("%Y-%m-%d %H:%M (%A)"),
                snark_locked=snark_locked,
                frustration_active=frustration,
                auto_grounded=auto_grounded,
                privacy_mode=privacy_active,
                actions_allowed=False,
                lookup_allowed=False,
                screen_peek_allowed=False,
                active_memory_inventory=None,
                familiarity_summary=inputs["fam_line"],
                inner_life_summary=inner_life_summary,
                somatic_state=somatic_state,
            )
            messages = brain.build_messages(
                prompt,
                context=brain_ctx,
                mode="banter",
                include_history=False,
            )
            try:
                call_res = await brain.call_deepseek_json(
                    messages,
                    reasoning_effort="none",
                    timeout_s=max(1.0, self.config.llm_timeout_s),
                )
            except Exception as exc:
                logger.warning("Sleep-time consolidation DeepSeek call failed (%s); skipping.", exc)
                return None

            data = call_res.get("data") if isinstance(call_res, Mapping) else None
            if not isinstance(data, Mapping):
                return None

            has_v2_diary = "diary_entry" in data and bool(str(data.get("diary_entry") or "").strip())
            raw_diary = (
                data.get("diary_entry")
                if has_v2_diary
                else (
                    data.get("bubble")
                    or data.get("note")
                    or data.get("digest")
                    or data.get("summary")
                    or ""
                )
            )
            diary_text = _clean_text(raw_diary, max_len=480)
            if not diary_text:
                return None

            raw_highlights = data.get("highlights")
            highlights: list[str] = []
            if isinstance(raw_highlights, Sequence) and not isinstance(raw_highlights, (str, bytes)):
                for item in raw_highlights:
                    cleaned_hl = _clean_text(item, max_len=160)
                    if cleaned_hl:
                        highlights.append(cleaned_hl)
                    if len(highlights) >= 6:
                        break

            mood_snapshot: dict[str, Any] = {}
            if state is not None and hasattr(state, "state_vector") and state.state_vector is not None:
                sv = state.state_vector
                if hasattr(sv, "axes") and isinstance(sv.axes, Mapping):
                    mood_snapshot = {str(k): float(v) for k, v in sv.axes.items()}
                elif hasattr(sv, "to_dict"):
                    try:
                        sv_dict = sv.to_dict()
                        axes = sv_dict.get("axes") if isinstance(sv_dict, Mapping) else None
                        if isinstance(axes, Mapping):
                            mood_snapshot = {str(k): float(v) for k, v in axes.items()}
                    except Exception:
                        mood_snapshot = {}
            if not mood_snapshot and aff_eng is not None:
                mood_snapshot = {str(k): float(v) for k, v in aff_eng.project_to_5axes().items()}

            def _persist_consolidation() -> dict[str, Any]:
                # 1. Persist up to 2 consolidated 1st-person self-belief updates (taint-blocked)
                applied_beliefs: list[str] = []
                raw_beliefs = data.get("self_belief_updates")
                if (
                    not session_tainted
                    and isinstance(raw_beliefs, Sequence)
                    and not isinstance(raw_beliefs, (str, bytes))
                ):
                    for raw_b in raw_beliefs:
                        if len(applied_beliefs) >= 2:
                            break
                        clean_b = _clean_text(raw_b, max_len=220)
                        if not clean_b:
                            continue
                        if aff_eng is not None:
                            if aff_eng.add_autobiographical_belief(
                                clean_b,
                                provenance="assistant_inferred",
                                session_tainted=False,
                            ):
                                applied_beliefs.append(clean_b)
                        else:
                            applied_beliefs.append(clean_b)

                # 2. Resolve and reframe/soften open_loops (U_m *= 0.55)
                resolved_ids: list[int] = []
                raw_resolved = data.get("resolved_loop_ids")
                if (
                    hasattr(memory, "resolve_open_loop")
                    and isinstance(raw_resolved, Sequence)
                    and not isinstance(raw_resolved, (str, bytes))
                ):
                    for raw_lid in raw_resolved:
                        if isinstance(raw_lid, bool):
                            continue
                        try:
                            lid = int(raw_lid)
                        except (TypeError, ValueError):
                            continue
                        if lid not in active_loop_ids:
                            continue
                        if memory.resolve_open_loop(lid, status="resolved", now=now_wall):
                            resolved_ids.append(lid)

                reframed_ids: list[int] = []
                raw_reframed = data.get("reframed_loops")
                if isinstance(raw_reframed, Sequence) and not isinstance(raw_reframed, (str, bytes)):
                    for item in raw_reframed:
                        if len(reframed_ids) >= 3:
                            break
                        lid_raw: Any = None
                        action = "soften"
                        seed_opt: str | None = None
                        if isinstance(item, Mapping):
                            lid_raw = item.get("id")
                            action = str(item.get("action", "soften") or "soften").strip().lower()
                            raw_seed = item.get("subvocal_seed")
                            if isinstance(raw_seed, str) and raw_seed.strip():
                                seed_opt = _clean_text(raw_seed, max_len=240)
                        elif not isinstance(item, bool):
                            lid_raw = item
                        if isinstance(lid_raw, bool) or lid_raw is None:
                            continue
                        try:
                            lid = int(lid_raw)
                        except (TypeError, ValueError):
                            continue
                        if lid not in active_loop_ids or lid in resolved_ids:
                            continue
                        if action == "resolve" and hasattr(memory, "resolve_open_loop"):
                            if memory.resolve_open_loop(lid, status="resolved", now=now_wall):
                                resolved_ids.append(lid)
                                reframed_ids.append(lid)
                        elif hasattr(memory, "update_open_loop_affect"):
                            upd = memory.update_open_loop_affect(
                                lid,
                                tension_scale=0.55,
                                subvocal_seed=seed_opt,
                            )
                            if upd is not None:
                                reframed_ids.append(lid)

                # 3. Compute post-consolidation affective diary stamps & persist diary
                diary_val = 0.0
                diary_aro = 0.35
                if aff_eng is not None:
                    diary_val, diary_aro, _dom = aff_eng.core_affect()
                remaining_tension = 0.0
                if hasattr(memory, "list_open_loops"):
                    try:
                        rem_loops = memory.list_open_loops(statuses=("open", "surfaced"), limit=10)
                        remaining_tension = max(
                            (float(lp.get("unresolved_tension", 0.0) or 0.0) for lp in rem_loops),
                            default=0.0,
                        )
                    except Exception:
                        remaining_tension = 0.0

                diary_row: dict[str, Any] | None = None
                if hasattr(memory, "upsert_episodic_diary"):
                    diary_kw: dict[str, Any] = {
                        "diary_date": today_str,
                        "entry_text": diary_text,
                        "mood_snapshot": mood_snapshot,
                        "highlights": highlights,
                        "source_turn_ids": inputs["turn_ids"],
                        "now": now_wall,
                    }
                    try:
                        sig_params = inspect.signature(memory.upsert_episodic_diary).parameters
                    except (TypeError, ValueError):
                        sig_params = {}
                    if "valence" in sig_params:
                        diary_kw["valence"] = diary_val
                    if "arousal" in sig_params:
                        diary_kw["arousal"] = diary_aro
                    if "unresolved_tension" in sig_params:
                        diary_kw["unresolved_tension"] = remaining_tension
                    if "self_belief_delta" in sig_params:
                        diary_kw["self_belief_delta"] = applied_beliefs
                    diary_row = memory.upsert_episodic_diary(**diary_kw)
                memory.set_meta("last_episodic_diary_date", today_str)

                # 4. Persist updated affect_state (including new autobiographical beliefs)
                if aff_eng is not None:
                    if state is not None and hasattr(state, "sync_to_state_vector"):
                        try:
                            state.sync_to_state_vector()
                        except Exception:
                            pass
                    if hasattr(memory, "save_affect_state"):
                        try:
                            memory.save_affect_state(aff_eng, now=now_wall)
                        except Exception:
                            logger.debug("Failed persisting Stage B affect_state", exc_info=True)

                # 5. Deduped durable memory candidates
                promoted: list[MemoryRecord] = []
                raw_cands = data.get("durable_candidates")
                if isinstance(raw_cands, Sequence) and not isinstance(raw_cands, (str, bytes)):
                    for cand in raw_cands:
                        if len(promoted) >= 3:
                            break
                        if not isinstance(cand, Mapping):
                            continue
                        cat = str(cand.get("category", "") or "").strip().lower()
                        if cat not in _DURABLE_CANDIDATE_CATEGORIES:
                            continue
                        content = _clean_text(cand.get("content", ""), max_len=220)
                        if not content:
                            continue
                        if not is_novel_memory_candidate(
                            memory,
                            content,
                            max_cosine_distance=self.config.novelty_max_cosine_distance,
                        ):
                            continue
                        try:
                            imp = max(1, min(7, int(cand.get("importance", 5))))
                        except (TypeError, ValueError):
                            imp = 5
                        try:
                            rec = memory.add_memory(
                                category=cat,
                                content=content,
                                provenance="assistant_inferred",
                                importance=imp,
                                now=now_wall,
                            )
                            promoted.append(rec)
                        except Exception:
                            logger.debug("Failed adding consolidated durable candidate", exc_info=True)

                # 6. New open_loops from REM consolidation
                created_loops: list[dict[str, Any]] = []
                raw_loops = data.get("new_open_loops")
                if (
                    hasattr(memory, "create_open_loop")
                    and isinstance(raw_loops, Sequence)
                    and not isinstance(raw_loops, (str, bytes))
                ):
                    for item in raw_loops:
                        if len(created_loops) >= 2:
                            break
                        if not isinstance(item, Mapping):
                            continue
                        topic = _clean_text(item.get("topic", ""), max_len=100)
                        ctx_sum = _clean_text(item.get("context_summary", ""), max_len=240)
                        if not topic:
                            continue
                        try:
                            prio = max(1, min(10, int(item.get("priority", 5))))
                        except (TypeError, ValueError):
                            prio = 5
                        try:
                            lp = create_open_loop(
                                memory,
                                topic=topic,
                                context_summary=ctx_sum or topic,
                                source_type="diary",
                                source_trust="assistant_inferred",
                                priority=prio,
                                now=now_wall,
                            )
                            created_loops.append(lp)
                        except Exception:
                            logger.debug("Failed creating open_loop from diary consolidation", exc_info=True)

                legacy_rec: MemoryRecord | None = None
                if create_legacy_followup and not has_v2_diary:
                    if memory.get_meta("last_episodic_digest_date") != today_str:
                        legacy_rec = memory.add_memory(
                            category="session_logs",
                            content=_clean_text(diary_text, max_len=220),
                            provenance="assistant_inferred",
                            importance=6,
                            now=now_wall,
                            pending_followup=1,
                            metadata={"kind": "episodic_digest", "digest_date": today_str},
                        )
                        memory.set_meta("last_episodic_digest_date", today_str)
                elif has_v2_diary:
                    memory.set_meta("last_episodic_digest_date", today_str)

                return {
                    "diary": diary_row,
                    "promoted_memories": promoted,
                    "created_loops": created_loops,
                    "resolved_loop_ids": resolved_ids,
                    "reframed_loop_ids": reframed_ids,
                    "self_belief_updates": applied_beliefs,
                    "nrem_stats": nrem_stats,
                    "legacy_record": legacy_rec,
                }

            result = await asyncio.to_thread(_persist_consolidation)
            self._last_diary_date = today_str
            self._last_digest_date = today_str
            return result

    async def maybe_run_zeigarnik_rumination(
        self,
        memory: MemoryStore,
        brain: Any,
        *,
        state: CompanionState | None = None,
        idle_seconds: float = 900.0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Run at most one short off-peak 1st-person Zeigarnik rumination pass with vagal damping (§5.3).

        Triggers on idle_seconds >= 900 when is_deepseek_offpeak() and runtime/resource guards hold
        (not fullscreen, not privacy_mode, not high_load, battery healthy), selecting the highest-tension
        trusted open_loop with unresolved_tension > 0.50 and rumination_count < 2, storing the private
        1st-person reflection in open_loops.subvocal_seed, incrementing rumination_count, and decaying
        unresolved_tension *= 0.72.
        """
        if not self.config.enabled:
            return None
        try:
            idle_s = float(idle_seconds)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(idle_s) or idle_s < 900.0:
            return None

        eff_utc = self._resolve_now_utc(now_utc)
        if not is_deepseek_offpeak(eff_utc, holidays=self.config.offpeak_holidays):
            return None

        if brain is None or not hasattr(brain, "call_deepseek_json"):
            return None
        privacy_active = bool(getattr(brain, "privacy_mode", False)) or (
            bool(getattr(state, "privacy_mode", False)) if state is not None else False
        )
        if privacy_active:
            return None
        if state is not None:
            if bool(getattr(state, "fullscreen_active", False)):
                return None
            if hasattr(state, "has_fact"):
                if state.has_fact("power.battery_low") or state.has_fact("ambient.low_battery.cooldown"):
                    return None
                if state.has_fact("system.high_load") or state.has_fact("ambient.high_load.cooldown"):
                    return None
        if hasattr(brain, "config") and not bool(getattr(brain.config, "enabled", True)):
            return None
        if hasattr(brain, "_resolve_api_key") and not brain._resolve_api_key():
            return None
        if memory is None or not hasattr(memory, "list_open_loops") or not hasattr(memory, "update_open_loop_affect"):
            return None

        async with self._rumination_lock:
            def _pick_target() -> dict[str, Any] | None:
                loops = memory.list_open_loops(statuses=("open", "surfaced"), limit=10)
                eligible: list[dict[str, Any]] = []
                for lp in loops:
                    trust = str(lp.get("source_trust", "") or "").strip().lower()
                    if trust not in OPEN_LOOP_TRUSTED_SOURCES:
                        continue
                    rum_cnt = int(lp.get("rumination_count", 0) or 0)
                    u_val = float(lp.get("unresolved_tension", 0.0) or 0.0)
                    if rum_cnt < 2 and u_val > 0.50:
                        eligible.append(dict(lp))
                if not eligible:
                    return None
                eligible.sort(
                    key=lambda item: (
                        float(item.get("unresolved_tension", 0.0) or 0.0),
                        int(item.get("priority", 5) or 5),
                        float(item.get("created_at", 0.0) or 0.0),
                    ),
                    reverse=True,
                )
                return eligible[0]

            target = await asyncio.to_thread(_pick_target)
            if target is None:
                return None

            loop_id = int(target["id"])
            old_tension = float(target.get("unresolved_tension", 0.0) or 0.0)
            topic = _clean_text(target.get("topic", ""), max_len=100)
            ctx_sum = _clean_text(target.get("context_summary", ""), max_len=180)
            prev_seed = _clean_text(target.get("subvocal_seed", ""), max_len=180)

            aff_eng, _attached = self._resolve_affect_engine(memory, state)
            somatic_state = ""
            if aff_eng is not None:
                try:
                    somatic_state = self._somatic_transducer.transduce(aff_eng.snapshot(), strict=True)
                except Exception:
                    somatic_state = ""

            snark_locked = bool(state and state.snark_locked)
            frustration = bool(state and state.frustration_active)
            auto_grounded = bool(
                state.is_auto_grounded()
                if (state is not None and hasattr(state, "is_auto_grounded"))
                else getattr(state, "auto_grounded", False)
            )
            brain_ctx = _make_brain_context(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                snark_locked=snark_locked,
                frustration_active=frustration,
                auto_grounded=auto_grounded,
                privacy_mode=privacy_active,
                actions_allowed=False,
                lookup_allowed=False,
                screen_peek_allowed=False,
                somatic_state=somatic_state,
            )
            prompt = (
                f"Quiet idle reflection ({int(idle_s // 60)}m quiet) on an unresolved thread.\n"
                f"Thread topic: {topic!r}\n"
                f"Context: {ctx_sum!r}\n"
                f"Prior inner thought: {prev_seed!r}\n"
                "Return ONLY a single JSON object:\n"
                "- \"subvocal_seed\": 1-2 short, grounded 1st-person private sentences (<= 200 chars, ~60 tokens) "
                "processing what lingered and how to meet them steadily when they return (no melodrama, no emotion-variable jargon)."
            )
            messages = brain.build_messages(
                prompt,
                context=brain_ctx,
                mode="banter",
                include_history=False,
            )
            try:
                call_res = await brain.call_deepseek_json(
                    messages,
                    reasoning_effort="none",
                    max_tokens=180,
                    timeout_s=max(1.0, self.config.llm_timeout_s),
                )
            except Exception as exc:
                logger.warning("Idle Zeigarnik rumination DeepSeek call failed (%s); skipping.", exc)
                return None

            data = call_res.get("data") if isinstance(call_res, Mapping) else None
            if not isinstance(data, Mapping):
                return None
            raw_seed = (
                data.get("subvocal_seed")
                or data.get("subvocal")
                or data.get("reflection")
                or data.get("thought")
                or data.get("bubble")
                or ""
            )
            seed_clean = _clean_text(raw_seed, max_len=280)
            if not seed_clean:
                return None

            updated_loop = await asyncio.to_thread(
                memory.update_open_loop_affect,
                loop_id,
                tension_scale=0.72,
                subvocal_seed=seed_clean,
                increment_rumination=True,
            )
            if updated_loop is None:
                return None
            return {
                "loop": updated_loop,
                "loop_id": loop_id,
                "subvocal_seed": seed_clean,
                "old_tension": old_tension,
                "new_tension": float(updated_loop.get("unresolved_tension", old_tension * 0.72)),
                "rumination_count": int(updated_loop.get("rumination_count", 1)),
            }

    async def maybe_generate_daily_digest(
        self,
        memory: MemoryStore,
        brain: Any,
        *,
        state: CompanionState | None = None,
    ) -> MemoryRecord | None:
        """Generate and persist at most one episodic digest per calendar day."""
        if not self.config.enabled:
            return None

        async with self._digest_lock:
            today_str = self._ensure_current_date()
            if self._last_digest_date == today_str:
                return None

            already_done = await asyncio.to_thread(memory.get_meta, "last_episodic_digest_date")
            if already_done == today_str:
                self._last_digest_date = today_str
                return None

            meaningful = await asyncio.to_thread(self.has_meaningful_activity, memory)
            if not meaningful:
                return None

            if brain is None:
                return None
            privacy_active = bool(getattr(brain, "privacy_mode", False)) or (
                bool(getattr(state, "privacy_mode", False)) if state is not None else False
            )
            if privacy_active:
                return None
            if hasattr(brain, "_resolve_api_key") and not brain._resolve_api_key():
                return None

            now_wall = float(self._wall_clock())
            session_lines, memory_lines, activity_lines, fam_line = await asyncio.to_thread(
                self._gather_trusted_digest_inputs,
                memory,
                today_str=today_str,
                now_wall=now_wall,
            )
            _turn_ids, chat_lines = await asyncio.to_thread(
                self._gather_trusted_chat_turns,
                memory,
                now_wall=now_wall,
                limit=30,
            )
            if not session_lines and not memory_lines and not chat_lines and not activity_lines:
                return None

            prompt = (
                f"End-of-day episodic summary for {today_str}.\n"
                f"Trusted focus sessions: {json.dumps(session_lines, ensure_ascii=True)}\n"
                f"Trusted session/goal notes: {json.dumps(memory_lines, ensure_ascii=True)}\n"
                f"Trusted assistant activity (last 24h): {json.dumps(activity_lines, ensure_ascii=True)}\n"
                f"Trusted user chats: {json.dumps(chat_lines[-8:], ensure_ascii=True)}\n"
                "Distill today's main task, debugging/tutoring help, win, or unfinished thread into 1 concise plain-English "
                "episodic note (<= 180 chars) inside \"bubble\" so tomorrow morning you can ask a brief, "
                "casual roommate follow-up. Set \"memory_candidate\": null and \"actions\": []."
            )
            grounded_locked = _is_grounded_locked(state)
            auto_grounded = bool(
                state.is_auto_grounded() if (state is not None and hasattr(state, "is_auto_grounded")) else getattr(state, "auto_grounded", False)
            )
            brain_ctx = _make_brain_context(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                snark_locked=bool(state.snark_locked) if state is not None else False,
                frustration_active=bool(state.frustration_active) if state is not None else False,
                auto_grounded=auto_grounded,
                privacy_mode=privacy_active,
                actions_allowed=False,
                active_memory_inventory=None,
                familiarity_summary=fam_line,
            )
            resp = await brain.generate_episodic_text(
                prompt,
                context=brain_ctx,
                timeout_s=self.config.llm_timeout_s,
            )
            if resp is None or not str(resp.bubble).strip():
                return None

            note_text = _clean_text(resp.bubble, max_len=220)
            if not note_text:
                return None
            if grounded_locked and hasattr(resp, "mood"):
                pass

            def _persist_digest() -> MemoryRecord:
                rec = memory.add_memory(
                    category="session_logs",
                    content=note_text,
                    provenance="assistant_inferred",
                    importance=6,
                    now=now_wall,
                    pending_followup=1,
                    metadata={"kind": "episodic_digest", "digest_date": today_str},
                )
                memory.set_meta("last_episodic_digest_date", today_str)
                return rec

            saved = await asyncio.to_thread(_persist_digest)
            self._last_digest_date = today_str
            return saved

    def find_pending_morning_note(
        self,
        memory: MemoryStore,
        *,
        today_str: str | None = None,
    ) -> MemoryRecord | None:
        today = str(today_str).strip() if today_str else self._today_str()
        if memory.get_meta("last_morning_callback_date") == today:
            return None
        for rec in memory.list_pending_followups(limit=10):
            if extract_record_date(rec) < today:
                return rec
        return None

    async def build_and_consume_morning_callback(
        self,
        memory: MemoryStore,
        brain: Any | None,
        *,
        state: CompanionState | None = None,
    ) -> tuple[str, str, MemoryRecord] | None:
        """Build one next-day morning callback from a prior-day note and clear pending_followup."""
        if not self.config.enabled:
            return None

        async with self._callback_lock:
            today_str = self._today_str()
            rec = await asyncio.to_thread(
                self.find_pending_morning_note,
                memory,
                today_str=today_str,
            )
            if rec is None:
                return None

            grounded_locked = _is_grounded_locked(state)
            auto_grounded = bool(
                state.is_auto_grounded() if (state is not None and hasattr(state, "is_auto_grounded")) else getattr(state, "auto_grounded", False)
            )
            privacy_active = bool(state and state.privacy_mode) or (
                bool(getattr(brain, "privacy_mode", False)) if brain is not None else False
            )

            fam_line = ""
            unprompted_self_log: tuple[str, ...] = ()
            now_wall = float(self._wall_clock())
            try:
                def _gather_callback_context() -> tuple[str, tuple[str, ...]]:
                    fam = memory.get_companion_stats().to_context_line()
                    ulog = fetch_unprompted_self_log(
                        memory,
                        hours=48.0,
                        activity_limit=10,
                        session_limit=5,
                        now=now_wall,
                    )
                    return fam, ulog

                fam_line, unprompted_self_log = await asyncio.to_thread(_gather_callback_context)
            except Exception:
                fam_line = ""
                unprompted_self_log = ()

            text = ""
            pose = "grounded" if grounded_locked else "chill"
            if brain is not None and not privacy_active:
                prompt = (
                    f"Morning recall callback on {today_str}. "
                    f"Yesterday's episodic note: {_clean_text(rec.content, max_len=200)!r}. "
                    "Ask 1 brief, casual, non-nagging roommate follow-up (<= 150 chars) checking how "
                    "that task turned out. Ground any extra detail strictly in [UNPROMPTED SELF LOG]. "
                    "Set \"memory_candidate\": null, \"actions\": [], and \"lookup\": null."
                )
                brain_ctx = _make_brain_context(
                    local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                    contract_goal=state.active_contract.goal if (state and state.active_contract) else None,
                    snark_locked=bool(state.snark_locked) if state is not None else False,
                    frustration_active=bool(state.frustration_active) if state is not None else False,
                    auto_grounded=auto_grounded,
                    privacy_mode=privacy_active,
                    actions_allowed=False,
                    active_memory_inventory=None,
                    familiarity_summary=fam_line,
                    unprompted_self_log=unprompted_self_log,
                    lookup_allowed=False,
                )
                resp = await brain.generate_episodic_text(
                    prompt,
                    context=brain_ctx,
                    timeout_s=self.config.llm_timeout_s,
                )
                if resp is not None and str(resp.bubble).strip():
                    text = _clean_text(resp.bubble, max_len=180)
                    if not grounded_locked and is_valid_pose(resp.mood):
                        pose = resp.mood

            if not text:
                short_note = " ".join(rec.content.split()).rstrip(".!?")
                if len(short_note) > 95:
                    short_note = short_note[:92].rstrip() + "..."
                text = f"Morning. Yesterday left off on: {short_note}. How is it looking today?"
                pose = "grounded" if grounded_locked else "chill"

            def _consume() -> None:
                memory.clear_pending_followup(rec.id)
                memory.set_meta("last_morning_callback_date", today_str)
                if hasattr(memory, "mark_diary_surfaced"):
                    try:
                        rec_date = extract_record_date(rec)
                        memory.mark_diary_surfaced(rec_date, now=now_wall)
                    except Exception:
                        pass

            await asyncio.to_thread(_consume)
            return text, pose, rec

    async def build_and_consume_open_loop_callback(
        self,
        memory: MemoryStore,
        brain: Any | None,
        *,
        state: CompanionState | None = None,
    ) -> tuple[str, str, dict[str, Any]] | None:
        """Surface at most 1 eligible open_loop per day (settled+ tier, 18h cooldown, grounded-safe)."""
        if not self.config.enabled:
            return None
        if memory is None or not hasattr(memory, "list_open_loops"):
            return None

        async with self._callback_lock:
            today_str = self._today_str()
            now_wall = float(self._wall_clock())

            def _find_eligible() -> tuple[str, dict[str, Any] | None]:
                if memory.get_meta("last_morning_callback_date") == today_str:
                    return "already_surfaced", None
                tier = _get_v2_tier(memory)
                if tier not in ("settled", "old_roommate"):
                    return "tier_locked", None
                loop = select_next_open_loop_to_surface(memory, now_wall=now_wall)
                if loop is None:
                    return "empty", None
                return "ok", loop

            status, loop = await asyncio.to_thread(_find_eligible)
            if status != "ok" or loop is None:
                return None

            grounded_locked = _is_grounded_locked(state)
            auto_grounded = bool(
                state.is_auto_grounded() if (state is not None and hasattr(state, "is_auto_grounded")) else getattr(state, "auto_grounded", False)
            )
            privacy_active = bool(state and state.privacy_mode) or (
                bool(getattr(brain, "privacy_mode", False)) if brain is not None else False
            )

            fam_line = ""
            try:
                fam_line = await asyncio.to_thread(lambda: memory.get_companion_stats().to_context_line())
            except Exception:
                fam_line = ""

            text = ""
            pose = "grounded" if grounded_locked else "chill"
            topic = _clean_text(loop.get("topic", ""), max_len=100)
            ctx_sum = _clean_text(loop.get("context_summary", ""), max_len=180)
            if brain is not None and not privacy_active:
                tone_hint = (
                    "Use a calm, warm, zero-snark grounded tone with low pressure."
                    if grounded_locked
                    else "Use a brief, casual, zero-guilt roommate tone."
                )
                prompt = (
                    f"Morning open-loop sticky-note callback on {today_str}.\n"
                    f"Unfinished thread: {topic!r} ({ctx_sum!r}).\n"
                    f"{tone_hint} Ask 1 concise follow-up (<= 150 chars) checking if they're still "
                    "tackling it or shelving it. Set \"memory_candidate\": null, \"actions\": [], \"lookup\": null."
                )
                brain_ctx = _make_brain_context(
                    local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                    contract_goal=state.active_contract.goal if (state and state.active_contract) else None,
                    snark_locked=bool(state.snark_locked) if state is not None else False,
                    frustration_active=bool(state.frustration_active) if state is not None else False,
                    auto_grounded=auto_grounded,
                    privacy_mode=privacy_active,
                    actions_allowed=False,
                    active_memory_inventory=None,
                    familiarity_summary=fam_line,
                    lookup_allowed=False,
                )
                resp = await brain.generate_episodic_text(
                    prompt,
                    context=brain_ctx,
                    timeout_s=self.config.llm_timeout_s,
                )
                if resp is not None and str(resp.bubble).strip():
                    text = _clean_text(resp.bubble, max_len=180)
                    if not grounded_locked and is_valid_pose(resp.mood):
                        pose = resp.mood

            if not text:
                short_topic = topic.rstrip(".!?")
                if len(short_topic) > 85:
                    short_topic = short_topic[:82].rstrip() + "..."
                if grounded_locked:
                    text = f"Morning. No rush on {short_topic}—picking it up today, or shelving it for later?"
                else:
                    text = f"Morning. Left off on {short_topic}—still tackling that today, or shelving it for later?"
                pose = "grounded" if grounded_locked else "chill"

            def _mark_surfaced() -> dict[str, Any]:
                updated = surface_open_loop(
                    memory,
                    int(loop["id"]),
                    cooldown_s=self.config.open_loop_cooldown_s,
                    now=now_wall,
                )
                memory.set_meta("last_morning_callback_date", today_str)
                return updated or dict(loop)

            updated_loop = await asyncio.to_thread(_mark_surfaced)
            return text, pose, updated_loop
