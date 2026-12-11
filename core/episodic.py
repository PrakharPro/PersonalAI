from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.brain import BrainContext
from core.memory import MemoryRecord, MemoryStore, fetch_unprompted_self_log
from core.state import CompanionState
from ui.protocol import is_valid_pose

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRUSTED_DIGEST_PROVENANCES: frozenset[str] = frozenset({"user_explicit", "system_observed"})


def _clean_text(text: Any, *, max_len: int = 200) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(text or "")).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


@dataclass(slots=True)
class EpisodicConfig:
    """Configuration for end-of-day episodic digests and next-day morning recall."""

    enabled: bool = True
    min_active_seconds: float = 1200.0
    min_focus_sessions: int = 1
    min_chat_turns: int = 3
    digest_idle_seconds: float = 600.0
    max_active_gap_s: float = 300.0
    morning_settle_seconds: float = 60.0
    away_idle_cap_s: float = 300.0
    llm_timeout_s: float = 3.5

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> EpisodicConfig:
        raw = dict(cfg or {})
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
    """Tracks daily trusted activity, distills max-1/day digests, and surfaces morning callbacks."""

    def __init__(
        self,
        config: EpisodicConfig | Mapping[str, Any] | None = None,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.config: EpisodicConfig = (
            config if isinstance(config, EpisodicConfig) else EpisodicConfig.from_mapping(config)
        )
        self._now_dt_provider = now_dt_provider
        self._wall_clock = wall_clock

        self._tracker_date: str = self._today_str()
        self._active_seconds_today: float = 0.0
        self._focus_sessions_today: int = 0
        self._chat_turns_today: int = 0
        self._trusted_chats_today: deque[str] = deque(maxlen=20)
        self._last_activity_ts: float = 0.0
        self._is_idle: bool = False
        self._last_digest_date: str = ""

        self._digest_lock = asyncio.Lock()
        self._callback_lock = asyncio.Lock()

    def _today_str(self) -> str:
        return self._now_dt_provider().strftime("%Y-%m-%d")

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
            except Exception:
                logger.debug("Failed checking today's focus sessions", exc_info=True)
        return False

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
        for rec in memory.list_memories(categories=("goals", "session_logs"), limit=40):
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
        if hasattr(memory, "get_activity_log"):
            try:
                for row in memory.get_activity_log(since_hours=24, limit=12, now=now_wall):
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
            chat_lines = list(self._trusted_chats_today)[-8:]
            if not session_lines and not memory_lines and not chat_lines and not activity_lines:
                return None

            prompt = (
                f"End-of-day episodic summary for {today_str}.\n"
                f"Trusted focus sessions: {json.dumps(session_lines, ensure_ascii=True)}\n"
                f"Trusted session/goal notes: {json.dumps(memory_lines, ensure_ascii=True)}\n"
                f"Trusted assistant activity (last 24h): {json.dumps(activity_lines, ensure_ascii=True)}\n"
                f"Trusted user chats: {json.dumps(chat_lines, ensure_ascii=True)}\n"
                "Distill today's main task, debugging/tutoring help, win, or unfinished thread into 1 concise plain-English "
                "episodic note (<= 180 chars) inside \"bubble\" so tomorrow morning you can ask a brief, "
                "casual roommate follow-up. Set \"memory_candidate\": null and \"actions\": []."
            )
            brain_ctx = BrainContext(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                snark_locked=bool(state.snark_locked) if state is not None else False,
                frustration_active=bool(state.frustration_active) if state is not None else False,
                privacy_mode=privacy_active,
                actions_allowed=False,
                active_memory_inventory=None,
                familiarity_summary=fam_line,
            )
            resp = await brain.generate_episodic_text(
                prompt,
                context=brain_ctx,
                timeout_s=self.config.llm_timeout_s,
                max_tokens=180,
            )
            if resp is None or not str(resp.bubble).strip():
                return None

            note_text = _clean_text(resp.bubble, max_len=220)
            if not note_text:
                return None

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

            snark_locked = bool(state and (state.snark_locked or state.frustration_active))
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
            pose = "grounded" if snark_locked else "chill"
            if brain is not None and not privacy_active:
                prompt = (
                    f"Morning recall callback on {today_str}. "
                    f"Yesterday's episodic note: {_clean_text(rec.content, max_len=200)!r}. "
                    "Ask 1 brief, casual, non-nagging roommate follow-up (<= 150 chars) checking how "
                    "that task turned out. Ground any extra detail strictly in [UNPROMPTED SELF LOG]. "
                    "Set \"memory_candidate\": null, \"actions\": [], and \"lookup\": null."
                )
                brain_ctx = BrainContext(
                    local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                    contract_goal=state.active_contract.goal if (state and state.active_contract) else None,
                    snark_locked=snark_locked,
                    frustration_active=bool(state.frustration_active) if state is not None else False,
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
                    max_tokens=150,
                )
                if resp is not None and str(resp.bubble).strip():
                    text = _clean_text(resp.bubble, max_len=180)
                    if not snark_locked and is_valid_pose(resp.mood):
                        pose = resp.mood

            if not text:
                short_note = " ".join(rec.content.split()).rstrip(".!?")
                if len(short_note) > 95:
                    short_note = short_note[:92].rstrip() + "..."
                text = f"Morning. Yesterday left off on: {short_note}. How is it looking today?"
                pose = "grounded" if snark_locked else "chill"

            def _consume() -> None:
                memory.clear_pending_followup(rec.id)
                memory.set_meta("last_morning_callback_date", today_str)

            await asyncio.to_thread(_consume)
            return text, pose, rec
