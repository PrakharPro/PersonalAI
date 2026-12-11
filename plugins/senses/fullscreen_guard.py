from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import (
    CHILDID_SELF,
    EVENT_SYSTEM_FOREGROUND,
    EVENT_SYSTEM_MINIMIZEEND,
    OBJID_WINDOW,
    QUNS_BUSY,
    QUNS_PRESENTATION_MODE,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
    WinEventHookThread,
    get_foreground_hwnd,
    get_monitor_info_for_window,
    get_window_info,
    get_window_rect,
    is_shell_or_desktop_window,
    is_window_maximized_with_chrome,
    is_window_visible_uncloaked,
    query_user_notification_state,
)
from ui.protocol import COMPANION_WINDOW_TITLES

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FullscreenSnapshot:
    """Immutable window + OS notification snapshot for pure fullscreen evaluation."""

    quns_state: int
    hwnd: int
    pid: int
    tid: int
    process: str
    title: str
    class_name: str
    is_visible_uncloaked: bool
    is_shell_or_desktop: bool
    is_maximized_with_chrome: bool
    window_rect: Rect | None
    monitor_rect: Rect | None
    monitor_is_primary: bool
    own_pid: int


@dataclass(frozen=True, slots=True)
class FullscreenDecision:
    is_fullscreen: bool
    reason: str


def evaluate_fullscreen_state(
    snapshot: FullscreenSnapshot,
    *,
    primary_monitor_only: bool = False,
    bounds_tolerance_px: int = 2,
) -> FullscreenDecision:
    """Determine whether the active foreground environment represents fullscreen media/game."""
    if snapshot.quns_state == QUNS_RUNNING_D3D_FULL_SCREEN:
        return FullscreenDecision(True, "quns_d3d")
    if snapshot.quns_state == QUNS_PRESENTATION_MODE:
        return FullscreenDecision(True, "quns_presentation")
    if snapshot.quns_state == QUNS_BUSY:
        if snapshot.hwnd == 0 or (
            not snapshot.is_shell_or_desktop
            and snapshot.pid != snapshot.own_pid
            and snapshot.title not in COMPANION_WINDOW_TITLES
        ):
            return FullscreenDecision(True, "quns_busy")

    if snapshot.hwnd == 0:
        return FullscreenDecision(False, "no_foreground_window")
    if snapshot.pid == snapshot.own_pid or snapshot.title in COMPANION_WINDOW_TITLES:
        return FullscreenDecision(False, "own_window")
    if snapshot.is_shell_or_desktop:
        return FullscreenDecision(False, "shell_or_desktop")
    if not snapshot.is_visible_uncloaked:
        return FullscreenDecision(False, "hidden_or_cloaked")
    if snapshot.is_maximized_with_chrome:
        return FullscreenDecision(False, "maximized_chrome")
    if snapshot.window_rect is None or snapshot.monitor_rect is None:
        return FullscreenDecision(False, "missing_geometry")
    if primary_monitor_only and not snapshot.monitor_is_primary:
        return FullscreenDecision(False, "secondary_monitor_ignored")

    w = snapshot.window_rect
    m = snapshot.monitor_rect
    tol = max(0, int(bounds_tolerance_px))
    covers_monitor = (
        w.left <= m.left + tol
        and w.top <= m.top + tol
        and w.right >= m.right - tol
        and w.bottom >= m.bottom - tol
    )
    if covers_monitor:
        return FullscreenDecision(True, "bounds")
    return FullscreenDecision(False, "normal")


def capture_live_snapshot(own_pid: int) -> FullscreenSnapshot:
    """Read live Windows state into a FullscreenSnapshot."""
    quns = query_user_notification_state()
    hwnd = get_foreground_hwnd()
    if not hwnd:
        return FullscreenSnapshot(
            quns_state=quns,
            hwnd=0,
            pid=0,
            tid=0,
            process="",
            title="",
            class_name="",
            is_visible_uncloaked=False,
            is_shell_or_desktop=True,
            is_maximized_with_chrome=False,
            window_rect=None,
            monitor_rect=None,
            monitor_is_primary=True,
            own_pid=own_pid,
        )

    info = get_window_info(hwnd)
    class_name = info.class_name if info else ""
    pid = info.pid if info else 0
    tid = info.tid if info else 0
    process = info.process if info else ""
    title = info.title if info else ""

    mon = get_monitor_info_for_window(hwnd)
    mon_rect = mon[0] if mon else None
    mon_primary = mon[2] if mon else True

    return FullscreenSnapshot(
        quns_state=quns,
        hwnd=hwnd,
        pid=pid,
        tid=tid,
        process=process,
        title=title,
        class_name=class_name,
        is_visible_uncloaked=is_window_visible_uncloaked(hwnd),
        is_shell_or_desktop=is_shell_or_desktop_window(hwnd, class_name),
        is_maximized_with_chrome=is_window_maximized_with_chrome(hwnd),
        window_rect=get_window_rect(hwnd),
        monitor_rect=mon_rect,
        monitor_is_primary=mon_primary,
        own_pid=own_pid,
    )


@sense("fullscreen_guard", description="Zero-polling fullscreen game/video detector")
class FullscreenGuardSense:
    """Detects fullscreen games/videos and suspends overlay rendering immediately."""

    def __init__(
        self,
        *,
        hook_factory: Callable[..., Any] | None = None,
        snapshot_provider: Callable[[int], FullscreenSnapshot] = capture_live_snapshot,
        foreground_hwnd_provider: Callable[[], int] = get_foreground_hwnd,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hook_factory = hook_factory or WinEventHookThread
        self._snapshot_provider = snapshot_provider
        self._foreground_hwnd_provider = foreground_hwnd_provider
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hook_thread: Any = None
        self._coalesce_handle: asyncio.TimerHandle | None = None
        self._watchdog_task: asyncio.Task[Any] | None = None

        self._location_coalesce_ms: int = 50
        self._primary_monitor_only: bool = False
        self._hidden_watchdog_s: float = 1.0
        self._bounds_tolerance_px: int = 2
        self._own_pid: int = os.getpid()

        self._fullscreen_active: bool = False
        self._active_process: str = ""
        self._active_title: str = ""
        self._entered_ts: float = 0.0
        self._scoped_location_tid: int = -1

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        self._location_coalesce_ms = int(ctx.config.get("location_coalesce_ms", 50))
        self._primary_monitor_only = bool(ctx.config.get("primary_monitor_only", False))
        self._hidden_watchdog_s = float(ctx.config.get("hidden_watchdog_s", 1.0))
        self._bounds_tolerance_px = int(ctx.config.get("bounds_tolerance_px", 2))
        self._fullscreen_active = False
        self._active_process = ""
        self._active_title = ""
        self._entered_ts = 0.0
        self._scoped_location_tid = -1

        # Strictly hook only FOREGROUND and MINIMIZEEND globally;
        # LOCATIONCHANGE is dynamically scoped to the active foreground thread only!
        self._hook_thread = self._hook_factory(
            events=(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MINIMIZEEND),
            callback=self._on_foreground_or_minimize_event,
            location_callback=self._on_location_change_event,
            name="sense-fullscreen-guard",
        )
        self._hook_thread.start()
        self._evaluate_and_sync()

    async def stop(self) -> None:
        if self._coalesce_handle is not None:
            self._coalesce_handle.cancel()
            self._coalesce_handle = None
        await self._stop_watchdog()
        if self._hook_thread is not None:
            self._hook_thread.stop()
            self._hook_thread = None

    def _on_foreground_or_minimize_event(
        self,
        event: int,
        hwnd: int,
        id_object: int,
        id_child: int,
        thread_id: int,
        event_time: int,
    ) -> None:
        del event, hwnd, id_object, id_child, thread_id, event_time
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            # 0 ms delay on foreground/minimize-restore events for instant game hiding.
            loop.call_soon_threadsafe(self._evaluate_and_sync)
        except RuntimeError:
            pass

    def _on_location_change_event(
        self,
        event: int,
        hwnd: int,
        id_object: int,
        id_child: int,
        thread_id: int,
        event_time: int,
    ) -> None:
        del event, thread_id, event_time
        if id_object != OBJID_WINDOW or id_child != CHILDID_SELF:
            return
        if not hwnd or hwnd != self._foreground_hwnd_provider():
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_coalesced_eval)
        except RuntimeError:
            pass

    def _schedule_coalesced_eval(self) -> None:
        if self._coalesce_handle is not None:
            self._coalesce_handle.cancel()
        if self._loop is None:
            return
        delay = max(0.0, self._location_coalesce_ms / 1000.0)
        self._coalesce_handle = self._loop.call_later(delay, self._run_coalesced_eval)

    def _run_coalesced_eval(self) -> None:
        self._coalesce_handle = None
        self._evaluate_and_sync()

    def _update_location_hook_scope(self, snapshot: FullscreenSnapshot, is_fullscreen: bool) -> None:
        if self._hook_thread is None:
            return
        if is_fullscreen:
            target_tid = 0
        elif (
            snapshot.hwnd == 0
            or snapshot.is_shell_or_desktop
            or snapshot.pid == snapshot.own_pid
            or snapshot.title in COMPANION_WINDOW_TITLES
        ):
            target_tid = 0
        else:
            target_tid = snapshot.tid

        if target_tid != self._scoped_location_tid:
            self._scoped_location_tid = target_tid
            self._hook_thread.set_location_hook_thread(target_tid)

    def _evaluate_and_sync(self) -> None:
        if self._ctx is None:
            return
        snapshot = self._snapshot_provider(self._own_pid)
        decision = evaluate_fullscreen_state(
            snapshot,
            primary_monitor_only=self._primary_monitor_only,
            bounds_tolerance_px=self._bounds_tolerance_px,
        )

        self._update_location_hook_scope(snapshot, decision.is_fullscreen)

        if decision.is_fullscreen and not self._fullscreen_active:
            self._fullscreen_active = True
            self._active_process = snapshot.process
            self._active_title = snapshot.title
            self._entered_ts = self._clock()
            self._start_watchdog()
            self._ctx.bus.emit_nowait(
                Event(
                    topic="sense.fullscreen.entered",
                    payload={
                        "reason": decision.reason,
                        "quns_state": snapshot.quns_state,
                        "hwnd": snapshot.hwnd,
                        "process": snapshot.process,
                        "title": snapshot.title,
                        "monitor_is_primary": snapshot.monitor_is_primary,
                    },
                    source="fullscreen_guard",
                    priority=Priority.CRITICAL,
                )
            )
        elif not decision.is_fullscreen and self._fullscreen_active:
            prev_process = self._active_process
            prev_title = self._active_title
            entered_ts = self._entered_ts
            duration_s = round(max(0.0, self._clock() - entered_ts), 3) if entered_ts > 0.0 else 0.0
            self._fullscreen_active = False
            self._active_process = ""
            self._active_title = ""
            self._entered_ts = 0.0
            if self._watchdog_task is not None and not self._watchdog_task.done():
                self._watchdog_task.cancel()
            self._watchdog_task = None
            self._ctx.bus.emit_nowait(
                Event(
                    topic="sense.fullscreen.exited",
                    payload={
                        "previous_process": prev_process,
                        "previous_title": prev_title,
                        "duration_s": duration_s,
                        "quns_state": snapshot.quns_state,
                    },
                    source="fullscreen_guard",
                    priority=Priority.HIGH,
                )
            )

    def _start_watchdog(self) -> None:
        if self._loop is None or self._hidden_watchdog_s <= 0:
            return
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        self._watchdog_task = self._loop.create_task(
            self._hidden_watchdog_loop(),
            name="sense:fullscreen_guard:watchdog",
        )

    async def _stop_watchdog(self) -> None:
        if self._watchdog_task is not None and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
        self._watchdog_task = None

    async def _hidden_watchdog_loop(self) -> None:
        """Runs ONLY while hidden so silent D3D/fullscreen exits always restore the overlay."""
        try:
            while self._fullscreen_active:
                await asyncio.sleep(self._hidden_watchdog_s)
                if not self._fullscreen_active:
                    break
                self._evaluate_and_sync()
        except asyncio.CancelledError:
            raise
