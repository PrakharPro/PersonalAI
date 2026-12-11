from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Iterable
from typing import Any

from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState

logger = logging.getLogger(__name__)

DEFAULT_BROWSER_PROCESSES: tuple[str, ...] = (
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "arc.exe",
)
DEFAULT_MEDIA_PROCESSES: tuple[str, ...] = (
    "vlc.exe",
    "mpv.exe",
    "mpc-hc64.exe",
    "mpc-be64.exe",
    "potplayermini64.exe",
    "kodi.exe",
    "netflix.exe",
)
_MOVIE_TITLE_TOKENS: tuple[str, ...] = (
    "youtube",
    "netflix",
    "prime video",
    "plex",
    "disney+",
    "hulu",
    "crunchyroll",
    "vlc",
    "mpv",
    "episode",
    "season ",
    "movie",
    "film",
    "anime",
)


def _friendly_app_label(process: str, title: str) -> str:
    clean_title = " ".join(str(title or "").split())
    if clean_title and len(clean_title) <= 42:
        return clean_title
    proc = str(process or "").strip()
    if proc.lower().endswith(".exe"):
        proc = proc[:-4]
    return proc or "that session"


def classify_fullscreen_exit(
    *,
    duration_s: float,
    process: str,
    title: str,
    long_session_s: float = 1800.0,
    short_session_min_s: float = 120.0,
    short_session_max_s: float = 600.0,
    browser_processes: Iterable[str] = DEFAULT_BROWSER_PROCESSES,
    media_processes: Iterable[str] = DEFAULT_MEDIA_PROCESSES,
) -> tuple[str, tuple[str, ...]] | None:
    """Classify a fullscreen exit into (category, tags) or None if unremarkable."""
    proc_l = str(process or "").strip().lower()
    title_l = str(title or "").strip().lower()
    browsers = {str(p).strip().lower() for p in browser_processes if str(p).strip()}
    media_apps = {str(p).strip().lower() for p in media_processes if str(p).strip()}

    is_movie_like = (
        proc_l in browsers
        or proc_l in media_apps
        or any(tok in title_l for tok in _MOVIE_TITLE_TOKENS)
    )

    if duration_s >= long_session_s:
        kind_tag = "movie" if is_movie_like else "game"
        return "post_game_long", (kind_tag,)

    if (
        short_session_min_s <= duration_s <= short_session_max_s
        and proc_l
        and proc_l not in browsers
        and proc_l not in media_apps
    ):
        return "post_game_short", ("game",)

    return None


@rule(
    "post_fullscreen",
    subscribes=("sense.fullscreen.exited", "sense.fullscreen.entered"),
    priority=Priority.LOW,
    description="Post-game and post-movie debrief after a randomized 4-8s settle delay",
)
class PostFullscreenRule:
    """Waits 4-8s after exiting fullscreen, then comments on long or suspiciously short sessions."""

    def __init__(self, *, rng: random.Random | None = None) -> None:
        self._rng = rng or random.Random()
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._settle_timer: asyncio.TimerHandle | None = None

        self._settle_min_s: float = 4.0
        self._settle_max_s: float = 8.0
        self._long_session_s: float = 1800.0
        self._short_session_min_s: float = 120.0
        self._short_session_max_s: float = 600.0
        self._cooldown_s: float = 1200.0
        self._browser_processes: tuple[str, ...] = DEFAULT_BROWSER_PROCESSES
        self._media_processes: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config
        self._settle_min_s = max(0.0, float(cfg.get("settle_min_s", 4.0)))
        self._settle_max_s = max(self._settle_min_s, float(cfg.get("settle_max_s", 8.0)))
        self._long_session_s = max(1.0, float(cfg.get("long_session_s", 1800.0)))
        self._short_session_min_s = max(0.0, float(cfg.get("short_session_min_s", 120.0)))
        self._short_session_max_s = max(
            self._short_session_min_s,
            float(cfg.get("short_session_max_s", 600.0)),
        )
        self._cooldown_s = max(0.0, float(cfg.get("cooldown_s", 1200.0)))
        raw_b = cfg.get("browser_processes", DEFAULT_BROWSER_PROCESSES)
        self._browser_processes = tuple(str(p).strip().lower() for p in raw_b if str(p).strip())
        raw_m = cfg.get("media_processes", DEFAULT_MEDIA_PROCESSES)
        self._media_processes = tuple(str(p).strip().lower() for p in raw_m if str(p).strip())

    async def stop(self) -> None:
        self._cancel_timer()
        self._ctx = None

    def _cancel_timer(self) -> None:
        if self._settle_timer is not None:
            self._settle_timer.cancel()
            self._settle_timer = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        if event.topic == "sense.fullscreen.entered":
            self._cancel_timer()
            return
        if event.topic != "sense.fullscreen.exited":
            return

        state = self._state()
        if state is None or state.fullscreen_active:
            return
        if state.has_fact("post_fullscreen.cooldown"):
            return

        p = event.payload
        duration_s = max(0.0, float(p.get("duration_s", 0.0) or 0.0))
        prev_proc = str(p.get("previous_process", "") or "")
        prev_title = str(p.get("previous_title", "") or "")

        classified = classify_fullscreen_exit(
            duration_s=duration_s,
            process=prev_proc,
            title=prev_title,
            long_session_s=self._long_session_s,
            short_session_min_s=self._short_session_min_s,
            short_session_max_s=self._short_session_max_s,
            browser_processes=self._browser_processes,
            media_processes=self._media_processes,
        )
        if classified is None:
            return

        category, tags = classified
        self._cancel_timer()
        delay = (
            self._settle_min_s
            if self._settle_max_s <= self._settle_min_s
            else self._rng.uniform(self._settle_min_s, self._settle_max_s)
        )
        payload = {
            "category": category,
            "tags": tags,
            "duration_s": duration_s,
            "app": _friendly_app_label(prev_proc, prev_title),
        }
        if delay <= 0.0:
            self._on_settle_ready(payload)
            return
        loop = self._loop or asyncio.get_running_loop()
        self._settle_timer = loop.call_later(delay, self._on_settle_ready, payload)

    def _on_settle_ready(self, info: dict[str, Any]) -> None:
        self._settle_timer = None
        if self._ctx is None:
            return
        state = self._state()
        if state is None or state.fullscreen_active:
            return
        if state.has_fact("post_fullscreen.cooldown"):
            return

        if self._cooldown_s > 0.0:
            state.set_fact("post_fullscreen.cooldown", True, ttl_s=self._cooldown_s)

        category = str(info["category"])
        tags = tuple(info["tags"])
        minutes = max(1, int(round(float(info["duration_s"]) / 60.0)))
        pose = "side_eye" if category == "post_game_short" else "chill"
        intent = ReactionIntent(
            rule_id="post_fullscreen",
            category=category,
            pose=pose,
            mood=pose,
            priority=Priority.LOW,
            tags=tags,
            context={"app": str(info["app"]), "minutes": minutes},
            require_breakpoint=True,
            allow_silent_glance=(category == "post_game_short"),
            glance_pose="side_eye",
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="post_fullscreen",
                priority=Priority.LOW,
            )
        )
