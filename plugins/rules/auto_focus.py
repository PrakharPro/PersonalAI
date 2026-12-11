from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState
from plugins.rules.brain_chat import _resolve_event_provenance, _sanitize_activity_text

logger = logging.getLogger(__name__)

DEFAULT_TRUSTED_WORK_APPS: tuple[str, ...] = (
    "code.exe",
    "devenv.exe",
    "godot*.exe",
    "blender.exe",
    "windowsterminal.exe",
    "antigravity*.exe",
    "pycharm64.exe",
    "obsidian.exe",
    "cursor.exe",
)

BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "vivaldi.exe",
        "arc.exe",
        "iexplore.exe",
    }
)

_APP_DISPLAY_NAMES: tuple[tuple[str, str], ...] = (
    ("code.exe", "VS Code"),
    ("devenv.exe", "Visual Studio"),
    ("godot*.exe", "Godot"),
    ("blender.exe", "Blender"),
    ("windowsterminal.exe", "Terminal"),
    ("antigravity*.exe", "Antigravity"),
    ("pycharm64.exe", "PyCharm"),
    ("obsidian.exe", "Obsidian"),
    ("cursor.exe", "Cursor"),
)

_GENERIC_APP_SEGMENTS: frozenset[str] = frozenset(
    {
        "visual studio code",
        "vs code",
        "microsoft visual studio",
        "visual studio",
        "godot",
        "godot engine",
        "blender",
        "windows terminal",
        "windows powershell",
        "powershell",
        "command prompt",
        "cmd.exe",
        "antigravity",
        "pycharm",
        "obsidian",
        "cursor",
        "administrator",
        "untitled",
    }
)

_PROPOSE_CONFIRM_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "sure",
        "ok",
        "okay",
        "lock it in",
        "lock in",
        "do it",
        "go ahead",
    }
)

_PROPOSE_DECLINE_PHRASES: frozenset[str] = frozenset(
    {
        "no",
        "nope",
        "nah",
        "not focusing",
        "just browsing",
        "chill, not working",
        "chill not working",
        "not working",
        "cancel",
        "skip",
        "pass",
    }
)

_STOP_KEYWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "session",
        "code",
        "visual",
        "studio",
        "terminal",
        "windows",
        "exe",
        "untitled",
    }
)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"(?:https?://\S+|www\.\S+)", flags=re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s|]*")
_INJECTION_RE = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)|"
    r"disregard\s+(?:all\s+)?(?:previous|prior|instructions)|"
    r"(?:^|\b)(?:system|assistant|developer)\s*:|"
    r"</?\s*(?:system|user|assistant)\s*>|"
    r"override\s+(?:all\s+)?rules|"
    r"forget\s+(?:all|your)\b|"
    r"\bmemory_(?:add|forget|clear_category|supersede|restore)\b|"
    r"\bactions_allowed\b|"
    r"\bcontract_(?:set|cancel|complete)\b|"
    r"you\s+are\s+now\b|"
    r"execute\s+action|"
    r"prompt\s+injection|"
    r"jailbreak"
    r")",
    flags=re.IGNORECASE,
)
_SAFE_SEGMENT_CHARS_RE = re.compile(r"[^A-Za-z0-9 ._\-/+#]")
_SPLIT_DELIM_RE = re.compile(r"\s+(?:-|—|–|\|)\s+")
_WORD_RE = re.compile(r"[a-z0-9]{3,}")


def _resolve_app_label(process: str) -> str:
    proc_l = str(process or "").strip().lower()
    for pat, label in _APP_DISPLAY_NAMES:
        if fnmatch.fnmatchcase(proc_l, pat):
            return label
    stem = proc_l[:-4] if proc_l.endswith(".exe") else proc_l
    clean_stem = _SAFE_SEGMENT_CHARS_RE.sub("", stem).strip()
    return clean_stem.title() if clean_stem else "Work"


def is_trusted_work_app(
    process: str,
    title: str,
    *,
    trusted_apps: Iterable[str] = DEFAULT_TRUSTED_WORK_APPS,
    trusted_keywords: Iterable[str] = (),
) -> bool:
    """Return True only for allowlisted dev/study apps (never generic browsers)."""
    proc_l = str(process or "").strip().lower()
    if not proc_l or proc_l in BROWSER_PROCESSES:
        return False
    for pat in trusted_apps:
        pat_l = str(pat or "").strip().lower()
        if pat_l and fnmatch.fnmatchcase(proc_l, pat_l):
            return True
    title_l = str(title or "").strip().lower()
    if title_l:
        for kw in trusted_keywords:
            kw_l = str(kw or "").strip().lower()
            if kw_l and kw_l in title_l:
                return True
    return False


def derive_sanitized_goal(process: str, title: str, *, max_len: int = 50) -> tuple[str, tuple[str, ...]]:
    """Derive a safe, <= 50-char focus goal and keywords from trusted app + window title."""
    eff_max = max(16, int(max_len))
    app_label = _resolve_app_label(process)
    fallback = f"{app_label} session"[:eff_max].strip()

    raw_title = str(title or "").strip()
    if not raw_title or _INJECTION_RE.search(raw_title):
        return fallback, ()

    cleaned = _CTRL_RE.sub(" ", raw_title)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _WIN_PATH_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return fallback, ()

    parts = [p.strip() for p in _SPLIT_DELIM_RE.split(cleaned) if p.strip()]
    candidates: list[str] = []
    for part in parts:
        low = part.lower().rstrip(":")
        if low in _GENERIC_APP_SEGMENTS or low == app_label.lower():
            continue
        safe_part = " ".join(_SAFE_SEGMENT_CHARS_RE.sub(" ", part).split()).strip(" .:-_")
        if len(re.findall(r"[A-Za-z0-9]", safe_part)) >= 2:
            candidates.append(safe_part)

    if not candidates:
        return fallback, ()

    # Prefer the workspace/project segment (typically last before app name in IDEs)
    chosen = candidates[-1]
    if chosen.lower().startswith(app_label.lower()):
        goal = chosen
    else:
        goal = f"{app_label}: {chosen}"

    if len(goal) > eff_max:
        goal = goal[:eff_max].rstrip(" .:-_")
    if len(re.findall(r"[A-Za-z0-9]", goal)) < 2:
        return fallback, ()

    kw_list: list[str] = []
    for tok in _WORD_RE.findall(chosen.lower()):
        if tok in _STOP_KEYWORDS or tok in kw_list:
            continue
        kw_list.append(tok)
        if len(kw_list) >= 3:
            break
    return goal, tuple(kw_list)


@rule(
    "auto_focus",
    subscribes=(
        "sense.window.changed",
        "sense.idle.started",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.fullscreen.entered",
        "sense.fullscreen.exited",
        "state.contract.set",
        "state.contract.cleared",
        "user.quick_reply",
    ),
    priority=Priority.CRITICAL,
    description="Zero-polling sustained-work detector opening soft, dismissible focus contracts",
)
class AutoFocusRule:
    """Detects sustained trusted dev/study work via EventBus events and opens soft focus contracts."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._mode: str = "soft_auto"
        self._sustained_s: float = 12.0 * 60.0
        self._brief_lookup_grace_s: float = 90.0
        self._dismiss_cooldown_s: float = 90.0 * 60.0
        self._propose_ttl_s: float = 120.0
        self._trusted_work_apps: tuple[str, ...] = DEFAULT_TRUSTED_WORK_APPS
        self._trusted_work_keywords: tuple[str, ...] = ()

        self._accumulated_work_s: float = 0.0
        self._work_segment_start: float | None = None
        self._off_app_since: float | None = None
        self._active_work_process: str = ""
        self._active_work_title: str = ""
        self._cooldown_until: float = 0.0
        self._last_handled_reply_ts: float | None = None

        self._dwell_timer: asyncio.TimerHandle | None = None
        self._grace_timer: asyncio.TimerHandle | None = None
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config

        raw_mode = str(cfg.get("mode", "soft_auto")).strip().lower()
        self._mode = raw_mode if raw_mode in ("soft_auto", "propose", "off") else "soft_auto"
        self._sustained_s = max(0.02, float(cfg.get("sustained_minutes", 12.0)) * 60.0)
        self._brief_lookup_grace_s = max(0.02, float(cfg.get("brief_lookup_grace_s", 90.0)))
        self._dismiss_cooldown_s = max(0.0, float(cfg.get("dismiss_cooldown_minutes", 90.0)) * 60.0)
        self._propose_ttl_s = max(1.0, float(cfg.get("propose_ttl_s", 120.0)))

        raw_apps = cfg.get("trusted_work_apps", DEFAULT_TRUSTED_WORK_APPS)
        self._trusted_work_apps = tuple(str(a).strip().lower() for a in raw_apps if str(a).strip())
        raw_kws = cfg.get("trusted_work_keywords", ())
        self._trusted_work_keywords = tuple(str(k).strip().lower() for k in raw_kws if str(k).strip())

        self._cooldown_until = 0.0
        self._last_handled_reply_ts = None
        self._reset_dwell()

    async def stop(self) -> None:
        self._reset_dwell()
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)
            self._pending_tasks.clear()
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    def _cancel_dwell_timer(self) -> None:
        if self._dwell_timer is not None:
            self._dwell_timer.cancel()
            self._dwell_timer = None

    def _cancel_grace_timer(self) -> None:
        if self._grace_timer is not None:
            self._grace_timer.cancel()
            self._grace_timer = None

    def _reset_dwell(self) -> None:
        self._cancel_dwell_timer()
        self._cancel_grace_timer()
        self._accumulated_work_s = 0.0
        self._work_segment_start = None
        self._off_app_since = None
        self._active_work_process = ""
        self._active_work_title = ""

    def _in_dismiss_cooldown(self, now: float) -> bool:
        if self._cooldown_until > 0.0 and now < self._cooldown_until:
            return True
        state = self._state()
        return bool(state is not None and state.has_fact("auto_focus.dismiss_cooldown"))

    def _log_activity_async(
        self,
        action_type: str,
        summary: str,
        *,
        trigger_source: str,
    ) -> None:
        ctx = self._ctx
        if ctx is None or ctx.memory is None or not hasattr(ctx.memory, "log_activity"):
            return
        memory = ctx.memory
        clean_summary = _sanitize_activity_text(summary, max_len=240)
        if not clean_summary:
            return

        async def _write() -> None:
            try:
                await asyncio.to_thread(
                    memory.log_activity,
                    action_type,
                    clean_summary,
                    trigger_source=trigger_source,
                )
            except Exception:
                logger.debug("Failed logging %s activity", action_type, exc_info=True)

        loop = self._loop or asyncio.get_running_loop()
        task = loop.create_task(_write(), name=f"auto_focus:log:{action_type}")
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        if hasattr(ctx.bus, "track_task"):
            ctx.bus.track_task(task)

    def _activate_inferred_contract(
        self,
        *,
        goal: str,
        process: str,
        keywords: tuple[str, ...],
        trigger_source: str,
        bubble_text: str,
        user_triggered: bool = False,
    ) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        state = self._state()
        locked = bool(state and (state.snark_locked or state.frustration_active))
        pose = "grounded" if locked else "copilot"
        proc_l = str(process or "").strip().lower()
        processes = [proc_l] if proc_l else []

        ctx.bus.emit_nowait(
            Event(
                topic="state.contract.set",
                payload={
                    "goal": goal,
                    "processes": processes,
                    "keywords": list(keywords),
                    "inferred": True,
                    "source": "assistant_auto",
                },
                source="auto_focus",
                priority=Priority.HIGH,
            )
        )
        self._log_activity_async(
            "contract_auto_set",
            f"Auto-started soft focus session: {goal}",
            trigger_source=trigger_source,
        )
        intent = ReactionIntent(
            rule_id="auto_focus",
            category="auto_focus_set",
            pose=pose,
            mood=pose,
            text=bubble_text,
            delay_seconds=0.3,
            priority=Priority.LOW if not user_triggered else Priority.HIGH,
            user_triggered=user_triggered,
            require_breakpoint=not user_triggered,
            allow_silent_glance=False,
            preserve_text_when_grounded=True,
        )
        ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="auto_focus",
                priority=intent.priority,
            )
        )

    def _on_grace_expired(self) -> None:
        self._grace_timer = None
        self._reset_dwell()

    def _on_dwell_complete(self) -> None:
        self._dwell_timer = None
        if self._ctx is None or self._mode == "off":
            return
        state = self._state()
        now = self._clock()
        if (
            state is None
            or state.fullscreen_active
            or state.active_contract is not None
            or self._in_dismiss_cooldown(now)
            or self._work_segment_start is None
        ):
            self._reset_dwell()
            return

        proc = self._active_work_process
        title = self._active_work_title
        goal, keywords = derive_sanitized_goal(proc, title)
        self._reset_dwell()

        if self._mode == "soft_auto":
            self._activate_inferred_contract(
                goal=goal,
                process=proc,
                keywords=keywords,
                trigger_source="proactive_rule",
                bubble_text=(
                    f"Quietly locking in a focus session for {goal}. "
                    "Say 'not focusing' if you're just browsing."
                ),
                user_triggered=False,
            )
            return

        if self._mode == "propose":
            if state.has_fact("auto_focus.pending_offer"):
                return
            state.set_fact(
                "auto_focus.pending_offer",
                {
                    "goal": goal,
                    "process": proc.strip().lower(),
                    "keywords": list(keywords),
                },
                ttl_s=self._propose_ttl_s,
            )
            locked = bool(state.snark_locked or state.frustration_active)
            pose = "grounded" if locked else "copilot"
            intent = ReactionIntent(
                rule_id="auto_focus",
                category="auto_focus_propose",
                pose=pose,
                mood=pose,
                text=(
                    f"Looks like you've been deep in {goal}. "
                    "Lock in a soft focus session? (yes / not focusing)"
                ),
                delay_seconds=0.3,
                priority=Priority.LOW,
                require_breakpoint=True,
                allow_silent_glance=False,
                preserve_text_when_grounded=True,
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="reaction.intent",
                    payload=intent.to_payload(),
                    source="auto_focus",
                    priority=Priority.LOW,
                )
            )

    def _handle_quick_reply(self, event: Event, state: CompanionState | None) -> None:
        if self._ctx is None or state is None:
            return
        if _resolve_event_provenance(event) != "user_explicit":
            return
        if event.ts == self._last_handled_reply_ts:
            return
        if state.get_fact("study.quiz_consumed_ts") == event.ts:
            return

        offer = state.get_fact("auto_focus.pending_offer")
        if not isinstance(offer, Mapping):
            return

        raw_text = str(event.payload.get("text", "")).strip()
        low = " ".join(raw_text.lower().rstrip(".!?").split())
        if not low:
            return

        if low in _PROPOSE_CONFIRM_PHRASES:
            self._last_handled_reply_ts = event.ts
            state.delete_fact("auto_focus.pending_offer")
            state.set_fact("auto_focus.reply_consumed_ts", event.ts, ttl_s=10.0)
            goal = str(offer.get("goal", "")).strip() or "Focus Session"
            process = str(offer.get("process", "")).strip().lower()
            raw_kw = offer.get("keywords", ())
            keywords = tuple(str(k) for k in raw_kw) if isinstance(raw_kw, Iterable) and not isinstance(raw_kw, (str, bytes)) else ()
            self._activate_inferred_contract(
                goal=goal,
                process=process,
                keywords=keywords,
                trigger_source="user_chat",
                bubble_text=f"Locked in: {goal}.",
                user_triggered=True,
            )
            return

        if low in _PROPOSE_DECLINE_PHRASES:
            self._last_handled_reply_ts = event.ts
            state.delete_fact("auto_focus.pending_offer")
            state.set_fact("auto_focus.reply_consumed_ts", event.ts, ttl_s=10.0)
            now = self._clock()
            self._cooldown_until = now + self._dismiss_cooldown_s
            state.set_fact("auto_focus.dismiss_cooldown", True, ttl_s=self._dismiss_cooldown_s)
            self._reset_dwell()
            self._log_activity_async(
                "contract_auto_dismissed",
                f"Declined proposed auto-focus session: {offer.get('goal', '')}",
                trigger_source="user_chat",
            )
            locked = bool(state.snark_locked or state.frustration_active)
            pose = "grounded" if locked else "chill"
            intent = ReactionIntent(
                rule_id="auto_focus",
                category="auto_focus_declined",
                pose=pose,
                mood=pose,
                text="Got it—staying hands-off for a bit.",
                delay_seconds=0.0,
                priority=Priority.HIGH,
                user_triggered=True,
                require_breakpoint=False,
                preserve_text_when_grounded=True,
            )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="reaction.intent",
                    payload=intent.to_payload(),
                    source="auto_focus",
                    priority=Priority.HIGH,
                )
            )

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        state = self._state()
        topic = event.topic

        if topic == "user.quick_reply":
            self._handle_quick_reply(event, state)
            return

        if topic in ("sense.fullscreen.entered", "sense.idle.started", "sense.idle.threshold", "state.contract.set"):
            self._reset_dwell()
            return

        if topic == "state.contract.cleared":
            self._reset_dwell()
            if bool(event.payload.get("dismissed", False)):
                self._cooldown_until = self._clock() + self._dismiss_cooldown_s
            return

        if topic in ("sense.idle.resumed", "sense.fullscreen.exited"):
            return

        if topic != "sense.window.changed":
            return

        now = self._clock()
        if (
            self._mode == "off"
            or state is None
            or state.fullscreen_active
            or state.active_contract is not None
            or self._in_dismiss_cooldown(now)
        ):
            self._reset_dwell()
            return

        process = str(event.payload.get("process", ""))
        title = str(event.payload.get("title", ""))
        if is_trusted_work_app(
            process,
            title,
            trusted_apps=self._trusted_work_apps,
            trusted_keywords=self._trusted_work_keywords,
        ):
            if self._off_app_since is not None:
                off_elapsed = now - self._off_app_since
                if off_elapsed > self._brief_lookup_grace_s:
                    self._reset_dwell()
                else:
                    self._cancel_grace_timer()
                    self._off_app_since = None

            if self._work_segment_start is not None:
                self._accumulated_work_s += max(0.0, now - self._work_segment_start)

            self._work_segment_start = now
            self._active_work_process = process
            self._active_work_title = title

            remaining = self._sustained_s - self._accumulated_work_s
            if remaining <= 0.0:
                self._on_dwell_complete()
                return

            self._cancel_dwell_timer()
            loop = self._loop or asyncio.get_running_loop()
            self._dwell_timer = loop.call_later(remaining, self._on_dwell_complete)
            return

        # Non-work window (e.g., brief browser doc lookup)
        if self._work_segment_start is not None:
            self._accumulated_work_s += max(0.0, now - self._work_segment_start)
            self._work_segment_start = None
            self._cancel_dwell_timer()
            self._off_app_since = now
            self._cancel_grace_timer()
            loop = self._loop or asyncio.get_running_loop()
            self._grace_timer = loop.call_later(self._brief_lookup_grace_s, self._on_grace_expired)
        elif self._off_app_since is not None and (now - self._off_app_since) > self._brief_lookup_grace_s:
            self._reset_dwell()
