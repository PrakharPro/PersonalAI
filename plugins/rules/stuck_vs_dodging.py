from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState, FocusContract, WorkAssessment, WorkLabel
from plugins.rules.debug_spiral import DEFAULT_BROWSER_PROCESSES
from plugins.rules.distraction_drift import DEFAULT_DISTRACTION_KEYWORDS, DEFAULT_DISTRACTION_PROCESSES

logger = logging.getLogger(__name__)

DEFAULT_IDE_PROCESSES: tuple[str, ...] = (
    "code.exe",
    "devenv.exe",
    "godot*.exe",
    "blender.exe",
    "antigravity*.exe",
    "pycharm64.exe",
    "cursor.exe",
    "obsidian.exe",
    "idea64.exe",
    "webstorm64.exe",
    "notepad++.exe",
)
DEFAULT_TERMINAL_PROCESSES: tuple[str, ...] = (
    "windowsterminal.exe",
    "wt.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
)

_DIRTY_TITLE_PREFIX_RE = re.compile(r"^[\s●•*✎]+")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_window_title(title: str) -> str:
    """Normalize a window title by stripping dirty-file markers and collapsing whitespace."""
    cleaned = _DIRTY_TITLE_PREFIX_RE.sub("", str(title or ""))
    return _WHITESPACE_RE.sub(" ", cleaned).strip().lower()


def decay_weight(
    age_s: float,
    *,
    full_window_s: float = 900.0,
    fade_window_s: float = 1200.0,
) -> float:
    """Return 1.0 up to full_window_s, then linearly decay to 0.0 by fade_window_s."""
    age = max(0.0, float(age_s))
    full_s = max(0.0, float(full_window_s))
    fade_s = max(full_s + 1.0, float(fade_window_s))
    if age <= full_s:
        return 1.0
    if age >= fade_s:
        return 0.0
    return max(0.0, (fade_s - age) / (fade_s - full_s))


def _matches_any(process: str, patterns: Iterable[str]) -> bool:
    proc_l = str(process or "").strip().lower()
    if not proc_l:
        return False
    for pat in patterns:
        p = str(pat).strip().lower()
        if p and fnmatch.fnmatchcase(proc_l, p):
            return True
    return False


def classify_work_bucket(
    process: str,
    title: str,
    contract: FocusContract | None,
    *,
    ide_processes: Iterable[str] = DEFAULT_IDE_PROCESSES,
    terminal_processes: Iterable[str] = DEFAULT_TERMINAL_PROCESSES,
    browser_processes: Iterable[str] = DEFAULT_BROWSER_PROCESSES,
    distraction_keywords: Iterable[str] = DEFAULT_DISTRACTION_KEYWORDS,
    distraction_processes: Iterable[str] = DEFAULT_DISTRACTION_PROCESSES,
) -> tuple[str, str]:
    """Return (bucket, sub_bucket) using only window metadata and contract exemptions."""
    proc_l = str(process or "").strip().lower()
    title_l = str(title or "").strip().lower()

    if contract is not None:
        if proc_l and proc_l in contract.target_processes:
            return "work", "ide"
        for kw in contract.target_keywords:
            token = str(kw).strip().lower()
            if token and (token in title_l or token in proc_l):
                return "work", "ide"

    if _matches_any(proc_l, distraction_processes):
        return "distraction", "distraction"
    for d_kw in distraction_keywords:
        token = str(d_kw).strip().lower()
        if token and (token in title_l or token in proc_l):
            return "distraction", "distraction"

    if _matches_any(proc_l, ide_processes):
        return "work", "ide"
    if _matches_any(proc_l, terminal_processes):
        return "work", "terminal"
    if _matches_any(proc_l, browser_processes):
        return "reference", "docs"
    return "other", "other"


@dataclass(frozen=True, slots=True)
class _TransitionRecord:
    ts: float
    bucket: str
    sub_bucket: str
    process: str
    norm_title: str


@dataclass(frozen=True, slots=True)
class _SignalRecord:
    ts: float
    kind: str
    weight: float
    reason: str


@rule(
    "stuck_vs_dodging",
    subscribes=(
        "sense.window.changed",
        "sense.idle.started",
        "sense.idle.ended",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.browser.video_rewind_loop",
        "sense.browser.video_paused",
        "sense.fullscreen.entered",
        "state.contract.*",
        "sense.work.debug_spiral",
        "state.work_override.set",
    ),
    priority=Priority.HIGH,
    description="Event-driven behavioral classifier distinguishing stuck vs dodging",
)
class StuckVsDodgingRule:
    """Zero-polling, zero-keylogging classifier updating CompanionState.work_assessment."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._rolling_window_s: float = 1200.0
        self._friction_full_window_s: float = 900.0
        self._friction_decay_window_s: float = 1200.0
        self._same_file_stall_s: float = 600.0
        self._same_file_prolonged_s: float = 840.0
        self._min_stall_idle_spikes: int = 2
        self._thinking_pause_min_s: float = 20.0
        self._thinking_pause_max_s: float = 120.0
        self._oscillation_window_s: float = 180.0
        self._min_oscillation_switches: int = 4
        self._cold_bounce_window_s: float = 180.0
        self._guilt_glance_max_s: float = 45.0
        self._sustained_drift_s: float = 120.0
        self._stall_check_cooldown_s: float = 1800.0
        self._long_idle_reset_s: float = 300.0

        self._ide_processes: tuple[str, ...] = DEFAULT_IDE_PROCESSES
        self._terminal_processes: tuple[str, ...] = DEFAULT_TERMINAL_PROCESSES
        self._browser_processes: tuple[str, ...] = DEFAULT_BROWSER_PROCESSES
        self._distraction_keywords: tuple[str, ...] = DEFAULT_DISTRACTION_KEYWORDS
        self._distraction_processes: tuple[str, ...] = DEFAULT_DISTRACTION_PROCESSES

        self._transitions: deque[_TransitionRecord] = deque(maxlen=256)
        self._idle_spikes: deque[_SignalRecord] = deque(maxlen=64)
        self._friction_events: deque[_SignalRecord] = deque(maxlen=64)
        self._avoidance_events: deque[_SignalRecord] = deque(maxlen=64)

        self._current_bucket: str = "other"
        self._current_sub_bucket: str = "other"
        self._current_process: str = ""
        self._current_norm_title: str = ""
        self._work_block_start_ts: float | None = None
        self._current_work_enter_ts: float | None = None
        self._same_file_start_ts: float | None = None
        self._same_file_idle_spikes: int = 0
        self._distraction_start_ts: float | None = None
        self._last_distraction_exit_ts: float | None = None
        self._idle_started_ts: float | None = None
        self._last_external_friction_ts: float = -1e9
        self._last_emitted_label: str = "flowing"
        self._sustained_drift_timer: asyncio.TimerHandle | None = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config

        self._rolling_window_s = max(60.0, float(cfg.get("rolling_window_s", 1200.0)))
        self._friction_full_window_s = max(10.0, float(cfg.get("friction_full_window_s", 900.0)))
        self._friction_decay_window_s = max(
            self._friction_full_window_s + 1.0,
            float(cfg.get("friction_decay_window_s", 1200.0)),
        )
        self._same_file_stall_s = max(5.0, float(cfg.get("same_file_stall_s", 600.0)))
        self._same_file_prolonged_s = max(
            self._same_file_stall_s,
            float(cfg.get("same_file_prolonged_s", 840.0)),
        )
        self._min_stall_idle_spikes = max(1, int(cfg.get("min_stall_idle_spikes", 2)))
        self._thinking_pause_min_s = max(1.0, float(cfg.get("thinking_pause_min_s", 20.0)))
        self._thinking_pause_max_s = max(
            self._thinking_pause_min_s,
            float(cfg.get("thinking_pause_max_s", 120.0)),
        )
        self._oscillation_window_s = max(5.0, float(cfg.get("oscillation_window_s", 180.0)))
        self._min_oscillation_switches = max(2, int(cfg.get("min_oscillation_switches", 4)))
        self._cold_bounce_window_s = max(5.0, float(cfg.get("cold_bounce_window_s", 180.0)))
        self._guilt_glance_max_s = max(1.0, float(cfg.get("guilt_glance_max_s", 45.0)))
        self._sustained_drift_s = max(0.05, float(cfg.get("sustained_drift_s", 120.0)))
        self._stall_check_cooldown_s = max(0.0, float(cfg.get("stall_check_cooldown_s", 1800.0)))
        self._long_idle_reset_s = max(60.0, float(cfg.get("long_idle_reset_s", 300.0)))

        raw_ide = cfg.get("ide_processes", DEFAULT_IDE_PROCESSES)
        self._ide_processes = tuple(str(p).strip().lower() for p in raw_ide if str(p).strip())
        raw_term = cfg.get("terminal_processes", DEFAULT_TERMINAL_PROCESSES)
        self._terminal_processes = tuple(str(p).strip().lower() for p in raw_term if str(p).strip())
        raw_br = cfg.get("browser_processes", DEFAULT_BROWSER_PROCESSES)
        self._browser_processes = tuple(str(p).strip().lower() for p in raw_br if str(p).strip())

        dd_cfg = ctx.global_config.get("rules", {}).get("distraction_drift", {})
        raw_dkw = cfg.get("distraction_keywords", dd_cfg.get("distraction_keywords", DEFAULT_DISTRACTION_KEYWORDS))
        self._distraction_keywords = tuple(str(k).strip().lower() for k in raw_dkw if str(k).strip())
        raw_dproc = cfg.get("distraction_processes", dd_cfg.get("distraction_processes", DEFAULT_DISTRACTION_PROCESSES))
        self._distraction_processes = tuple(str(p).strip().lower() for p in raw_dproc if str(p).strip())

        self._reset_windows()

    async def stop(self) -> None:
        self._cancel_sustained_drift_timer()
        self._reset_windows()
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _cancel_sustained_drift_timer(self) -> None:
        if self._sustained_drift_timer is not None:
            self._sustained_drift_timer.cancel()
            self._sustained_drift_timer = None

    def _arm_sustained_drift_timer(self, now: float) -> None:
        self._cancel_sustained_drift_timer()
        if self._ctx is None or self._sustained_drift_s <= 0.0:
            return
        try:
            loop = self._loop or asyncio.get_running_loop()
        except RuntimeError:
            return
        del now
        self._sustained_drift_timer = loop.call_later(
            self._sustained_drift_s,
            self._on_sustained_drift_timer,
        )

    def _on_sustained_drift_timer(self) -> None:
        self._sustained_drift_timer = None
        if self._ctx is None or self._current_bucket != "distraction":
            return
        self.evaluate(allow_proactive_stall_check=False)

    def _reset_windows(self) -> None:
        self._transitions.clear()
        self._idle_spikes.clear()
        self._friction_events.clear()
        self._avoidance_events.clear()
        self._current_bucket = "other"
        self._current_sub_bucket = "other"
        self._current_process = ""
        self._current_norm_title = ""
        self._work_block_start_ts = None
        self._current_work_enter_ts = None
        self._same_file_start_ts = None
        self._same_file_idle_spikes = 0
        self._distraction_start_ts = None
        self._last_distraction_exit_ts = None
        self._idle_started_ts = None
        self._last_external_friction_ts = -1e9
        self._last_emitted_label = "flowing"

    def _prune(self, now: float) -> None:
        cutoff = now - self._rolling_window_s
        for dq in (self._transitions, self._idle_spikes, self._friction_events, self._avoidance_events):
            while dq and dq[0].ts < cutoff:
                dq.popleft()

    def _upsert_friction(self, *, ts: float, kind: str, weight: float, reason: str) -> None:
        kept = [item for item in self._friction_events if item.kind != kind]
        self._friction_events.clear()
        self._friction_events.extend(kept)
        self._friction_events.append(_SignalRecord(ts=ts, kind=kind, weight=weight, reason=reason))

    def _upsert_avoidance(self, *, ts: float, kind: str, weight: float, reason: str, replace: bool = True) -> None:
        if replace:
            kept = [item for item in self._avoidance_events if item.kind != kind]
            self._avoidance_events.clear()
            self._avoidance_events.extend(kept)
        self._avoidance_events.append(_SignalRecord(ts=ts, kind=kind, weight=weight, reason=reason))

    def _compute_friction(self, now: float) -> tuple[float, list[tuple[float, str]]]:
        total = 0.0
        weighted_reasons: list[tuple[float, str]] = []
        for item in self._friction_events:
            w = item.weight * decay_weight(
                now - item.ts,
                full_window_s=self._friction_full_window_s,
                fade_window_s=self._friction_decay_window_s,
            )
            if w > 0.0:
                total += w
                weighted_reasons.append((w, item.reason))
        weighted_reasons.sort(key=lambda pair: pair[0], reverse=True)
        return min(1.0, total), weighted_reasons

    def _compute_avoidance(self, now: float) -> tuple[float, list[tuple[float, str]]]:
        total = 0.0
        guilt_total = 0.0
        weighted_reasons: list[tuple[float, str]] = []
        for item in self._avoidance_events:
            w = item.weight * decay_weight(
                now - item.ts,
                full_window_s=self._friction_full_window_s,
                fade_window_s=self._friction_decay_window_s,
            )
            if w <= 0.0:
                continue
            if item.kind == "guilt_glance":
                remaining_cap = max(0.0, 0.90 - guilt_total)
                eff = min(w, remaining_cap)
                guilt_total += eff
                total += eff
            else:
                total += w
            weighted_reasons.append((w, item.reason))
        weighted_reasons.sort(key=lambda pair: pair[0], reverse=True)
        return min(1.0, total), weighted_reasons

    def _count_oscillation_switches(self, now: float) -> int:
        cutoff = now - self._oscillation_window_s
        switches = 0
        prev_sub: str | None = None
        for rec in self._transitions:
            if rec.ts < cutoff:
                continue
            if rec.bucket not in ("work", "reference") or rec.sub_bucket not in ("ide", "terminal", "docs"):
                prev_sub = None
                continue
            if prev_sub is not None and rec.sub_bucket != prev_sub:
                switches += 1
            prev_sub = rec.sub_bucket
        return switches

    def _same_file_spike_count(self) -> int:
        if self._same_file_start_ts is None:
            return 0
        start_ts = self._same_file_start_ts
        return sum(1 for item in self._idle_spikes if item.ts >= start_ts)

    def _refresh_same_file_stall(self, now: float) -> None:
        spike_count = self._same_file_spike_count()
        if (
            self._current_bucket == "work"
            and self._same_file_start_ts is not None
            and spike_count >= self._min_stall_idle_spikes
        ):
            dwell_s = max(0.0, now - self._same_file_start_ts)
            if dwell_s >= self._same_file_stall_s:
                mins = max(1, int(round(dwell_s / 60.0)))
                weight = (
                    0.55
                    if (spike_count >= 3 or dwell_s >= self._same_file_prolonged_s)
                    else 0.40
                )
                self._upsert_friction(
                    ts=now,
                    kind="same_file_stall",
                    weight=weight,
                    reason=f"same file stalled {mins}m",
                )

    def _refresh_derived_signals(self, now: float, friction_pre: float) -> None:
        # 1. Same-file stall detection
        self._refresh_same_file_stall(now)

        # 2. Moderate IDE<->docs/terminal oscillation
        switches = self._count_oscillation_switches(now)
        if switches >= self._min_oscillation_switches:
            self._upsert_friction(
                ts=now,
                kind="moderate_oscillation",
                weight=0.30,
                reason=f"{switches} IDE/docs loops",
            )

        # 3. Sustained zero-friction drift (suppressed while user is on declared break)
        state = self._state()
        on_break = state is not None and state.active_work_override(now=now) == "break"
        if (
            not on_break
            and self._current_bucket == "distraction"
            and self._distraction_start_ts is not None
            and friction_pre < 0.20
        ):
            drift_s = max(0.0, now - self._distraction_start_ts)
            if drift_s >= self._sustained_drift_s:
                mins = max(2, int(drift_s // 60.0))
                self._upsert_avoidance(
                    ts=now,
                    kind="sustained_drift",
                    weight=0.35,
                    reason=f"drift {mins}m zero friction",
                )

    def _emit_assessment_changed(self, state: CompanionState, prev_label: str) -> None:
        if self._ctx is None:
            return
        wa = state.work_assessment
        self._ctx.bus.emit_nowait(
            Event(
                topic="state.work_assessment.changed",
                payload={
                    "previous_label": prev_label,
                    "label": wa.label,
                    "confidence": wa.confidence,
                    "friction_score": wa.friction_score,
                    "avoidance_score": wa.avoidance_score,
                    "reasons": list(wa.reasons),
                    "user_override": wa.user_override,
                },
                source="stuck_vs_dodging",
                priority=Priority.NORMAL,
            )
        )

    def _maybe_emit_proactive_stall_check(
        self,
        state: CompanionState,
        *,
        prev_label: str,
        now: float,
    ) -> None:
        if self._ctx is None:
            return
        wa = state.work_assessment
        if wa.label != "stuck" or prev_label == "stuck":
            return
        if wa.user_override is not None:
            return
        if self._current_bucket == "distraction":
            return
        if state.fullscreen_active or state.is_in_cooldown(now):
            return
        if state.has_fact("stuck_vs_dodging.stall_check_cooldown"):
            return
        if (now - self._last_external_friction_ts) <= 60.0:
            return
        if not any(item.kind == "same_file_stall" for item in self._friction_events):
            return

        if self._stall_check_cooldown_s > 0.0:
            state.set_fact(
                "stuck_vs_dodging.stall_check_cooldown",
                True,
                ttl_s=self._stall_check_cooldown_s,
            )

        pose = "grounded" if (state.snark_locked or state.frustration_active) else "copilot"
        intent = ReactionIntent(
            rule_id="stuck_vs_dodging",
            category="stuck_stall_check",
            pose=pose,
            mood=pose,
            priority=Priority.NORMAL,
            tags=("stuck", "has_contract") if state.active_contract is not None else ("stuck",),
            context={"goal": state.active_contract.goal if state.active_contract is not None else ""},
            require_breakpoint=True,
            allow_silent_glance=False,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="stuck_vs_dodging",
                priority=Priority.NORMAL,
            )
        )

    def evaluate(
        self,
        *,
        now: float | None = None,
        allow_proactive_stall_check: bool = False,
    ) -> WorkAssessment | None:
        """Recompute WorkAssessment from current bounded signals and emit change events."""
        state = self._state()
        if state is None:
            return None

        cur_now = self._clock() if now is None else float(now)
        self._prune(cur_now)
        friction_pre, _ = self._compute_friction(cur_now)
        self._refresh_derived_signals(cur_now, friction_pre)

        friction_score, friction_reasons = self._compute_friction(cur_now)
        avoidance_score, avoidance_reasons = self._compute_avoidance(cur_now)

        prev_label = state.work_assessment.label
        active_override = state.active_work_override(now=cur_now)
        if active_override is not None:
            override_label: WorkLabel = "flowing" if active_override == "break" else active_override  # type: ignore[assignment]
            state.update_work_assessment(
                label=override_label,
                confidence=1.0,
                friction_score=friction_score,
                avoidance_score=avoidance_score,
                reasons=[f"user said {active_override}"],
                now=cur_now,
            )
            if override_label != self._last_emitted_label:
                prev_emitted = self._last_emitted_label
                self._last_emitted_label = override_label
                self._emit_assessment_changed(state, prev_emitted)
            return state.work_assessment

        in_distraction = self._current_bucket == "distraction"
        had_distraction_drift = in_distraction or avoidance_score > 0.0

        reasons: list[str] = []
        label: WorkLabel = "flowing"
        confidence = 0.0

        if friction_score >= 0.55 or (in_distraction and friction_score >= 0.45):
            label = "stuck"
            confidence = max(friction_score, 0.55 if in_distraction else 0.0)
            if in_distraction:
                reasons.append("escape after friction")
            for _, r in friction_reasons:
                if r not in reasons:
                    reasons.append(r)
        elif avoidance_score >= 0.55 and friction_score < 0.35:
            label = "dodging"
            confidence = avoidance_score
            for _, r in avoidance_reasons:
                if r not in reasons:
                    reasons.append(r)
        elif had_distraction_drift and (
            (0.25 <= max(friction_score, avoidance_score) < 0.55)
            or (avoidance_score >= 0.55 and friction_score >= 0.35)
        ):
            label = "unclear"
            confidence = max(friction_score, avoidance_score)
            for _, r in [*friction_reasons, *avoidance_reasons]:
                if r not in reasons:
                    reasons.append(r)
        else:
            label = "flowing"
            confidence = max(0.0, 1.0 - max(friction_score, avoidance_score))
            for _, r in [*friction_reasons, *avoidance_reasons]:
                if r not in reasons:
                    reasons.append(r)

        state.update_work_assessment(
            label=label,
            confidence=confidence,
            friction_score=friction_score,
            avoidance_score=avoidance_score,
            reasons=reasons[:3],
            now=cur_now,
        )
        if label != self._last_emitted_label:
            prev_emitted = self._last_emitted_label
            self._last_emitted_label = label
            self._emit_assessment_changed(state, prev_emitted)
        if allow_proactive_stall_check:
            self._maybe_emit_proactive_stall_check(state, prev_label=prev_label, now=cur_now)
        return state.work_assessment

    def _record_idle_duration(self, duration_s: float, now: float) -> None:
        dur = max(0.0, float(duration_s))
        if dur >= self._long_idle_reset_s:
            self._same_file_start_ts = None
            self._same_file_idle_spikes = 0
            self._work_block_start_ts = None
            return
        if self._thinking_pause_min_s <= dur <= self._thinking_pause_max_s:
            self._idle_spikes.append(_SignalRecord(ts=now, kind="thinking_pause", weight=1.0, reason="thinking pause"))
            if self._current_bucket == "work":
                self._same_file_idle_spikes += 1

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        state = self._state()
        if state is None:
            return

        now = self._clock()
        topic = event.topic

        if topic == "sense.fullscreen.entered":
            self._cancel_sustained_drift_timer()
            return

        if topic == "state.work_override.set":
            override = state.active_work_override(now=now)
            if override in ("break", "stuck"):
                self._cancel_sustained_drift_timer()
            self.evaluate(now=now, allow_proactive_stall_check=False)
            return

        if topic == "state.contract.cleared":
            self._cancel_sustained_drift_timer()
            self._work_block_start_ts = None
            self._distraction_start_ts = None
            self._last_distraction_exit_ts = None
            self.evaluate(now=now, allow_proactive_stall_check=False)
            return

        if topic == "state.contract.set":
            self._avoidance_events.clear()
            self._last_distraction_exit_ts = None
            self._distraction_start_ts = now if self._current_bucket == "distraction" else None
            if self._current_bucket == "work":
                self._work_block_start_ts = now
            self.evaluate(now=now, allow_proactive_stall_check=False)
            return

        if topic == "sense.browser.video_rewind_loop":
            self._last_external_friction_ts = now
            self._upsert_friction(
                ts=now,
                kind="video_rewind_loop",
                weight=0.55,
                reason="video rewind loop",
            )
            self.evaluate(now=now, allow_proactive_stall_check=False)
            return

        if topic == "sense.work.debug_spiral":
            self._last_external_friction_ts = now
            alts = int(event.payload.get("alternations", 0) or 0)
            reason = f"{alts} IDE/docs loops" if alts > 0 else "debug spiral"
            self._upsert_friction(
                ts=now,
                kind="debug_spiral",
                weight=0.55,
                reason=reason,
            )
            self.evaluate(now=now, allow_proactive_stall_check=False)
            return

        if topic == "sense.browser.video_paused":
            self.evaluate(now=now, allow_proactive_stall_check=False)
            return

        if topic == "sense.idle.started":
            self._idle_started_ts = now
            return

        if topic == "sense.idle.threshold":
            idle_s = float(event.payload.get("idle_seconds", event.payload.get("threshold_seconds", 0.0)) or 0.0)
            if self._idle_started_ts is None:
                self._idle_started_ts = max(0.0, now - max(0.0, idle_s))
            if idle_s >= self._long_idle_reset_s:
                self._same_file_start_ts = None
                self._same_file_idle_spikes = 0
                self._work_block_start_ts = None
            return

        if topic in ("sense.idle.ended", "sense.idle.resumed"):
            raw_dur = event.payload.get("duration_s", event.payload.get("was_idle_seconds"))
            if raw_dur is not None:
                dur = float(raw_dur or 0.0)
            elif self._idle_started_ts is not None:
                dur = max(0.0, now - self._idle_started_ts)
            else:
                dur = float(event.payload.get("reached_threshold", 0.0) or 0.0)
            self._idle_started_ts = None
            self._record_idle_duration(dur, now)
            self.evaluate(now=now, allow_proactive_stall_check=True)
            return

        if topic != "sense.window.changed":
            return

        process = str(event.payload.get("process", ""))
        title = str(event.payload.get("title", ""))
        proc_l = process.strip().lower()
        norm_title = normalize_window_title(title)

        bucket, sub_bucket = classify_work_bucket(
            process,
            title,
            state.active_contract,
            ide_processes=self._ide_processes,
            terminal_processes=self._terminal_processes,
            browser_processes=self._browser_processes,
            distraction_keywords=self._distraction_keywords,
            distraction_processes=self._distraction_processes,
        )

        self._prune(now)
        self._refresh_same_file_stall(now)
        friction_pre, _ = self._compute_friction(now)
        prev_bucket = self._current_bucket

        # Latch sustained drift if leaving distraction after >= 120s with low friction (unless on declared break)
        on_break = state.active_work_override(now=now) == "break"
        if prev_bucket == "distraction" and bucket != "distraction":
            if not on_break and self._distraction_start_ts is not None and friction_pre < 0.20:
                drift_s = max(0.0, now - self._distraction_start_ts)
                if drift_s >= self._sustained_drift_s:
                    mins = max(2, int(drift_s // 60.0))
                    self._upsert_avoidance(
                        ts=now,
                        kind="sustained_drift",
                        weight=0.35,
                        reason=f"drift {mins}m zero friction",
                    )
            self._last_distraction_exit_ts = None if on_break else now
            self._distraction_start_ts = None
            self._cancel_sustained_drift_timer()

        self._transitions.append(
            _TransitionRecord(
                ts=now,
                bucket=bucket,
                sub_bucket=sub_bucket,
                process=proc_l,
                norm_title=norm_title,
            )
        )

        if bucket == "work":
            if state.active_work_override(now=now) == "break":
                state.clear_work_override(now=now)
            if self._work_block_start_ts is None:
                state.clear_work_override(now=now)
                self._work_block_start_ts = now
            if prev_bucket != "work":
                self._current_work_enter_ts = now
            if proc_l != self._current_process or norm_title != self._current_norm_title or prev_bucket != "work":
                self._same_file_start_ts = now
                self._same_file_idle_spikes = 0

        elif bucket == "distraction":
            if prev_bucket != "distraction":
                self._distraction_start_ts = now
                self._arm_sustained_drift_timer(now)

                # Guilt-glance bounce-back: distraction -> work (< 45s) -> distraction
                if (
                    prev_bucket == "work"
                    and self._last_distraction_exit_ts is not None
                    and self._current_work_enter_ts is not None
                    and (now - self._current_work_enter_ts) < self._guilt_glance_max_s
                ):
                    self._upsert_avoidance(
                        ts=now,
                        kind="guilt_glance",
                        weight=0.45,
                        reason="guilt-glance bounce",
                        replace=False,
                    )
                    self._last_distraction_exit_ts = None

                # Cold bounce: < 180s of starting work or setting contract with low friction
                ref_starts = [ts for ts in (self._work_block_start_ts, state.active_contract.started_ts if state.active_contract else None) if ts is not None]
                if ref_starts and friction_pre < 0.25:
                    ref_start = max(ref_starts)
                    elapsed_s = max(0.0, now - ref_start)
                    if elapsed_s < self._cold_bounce_window_s:
                        reason = "cold bounce < 2m" if elapsed_s < 120.0 else "cold bounce < 3m"
                        self._upsert_avoidance(
                            ts=now,
                            kind="cold_bounce",
                            weight=0.55,
                            reason=reason,
                        )

        self._current_bucket = bucket
        self._current_sub_bucket = sub_bucket
        self._current_process = proc_l
        self._current_norm_title = norm_title

        self.evaluate(now=now, allow_proactive_stall_check=(bucket == "work"))
