from __future__ import annotations

import asyncio
import inspect
import logging
import os
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import (
    CHILDID_SELF,
    EVENT_OBJECT_LOCATIONCHANGE,
    EVENT_SYSTEM_FOREGROUND,
    EVENT_SYSTEM_MINIMIZEEND,
    OBJID_WINDOW,
    Rect,
    WinEventHookThread,
    WindowInfo,
    get_extended_frame_bounds,
    get_foreground_hwnd,
    get_monitor_info_for_window,
    get_window_info,
    is_shell_or_desktop_window,
    is_window_maximized_with_chrome,
)
from ui.protocol import COMPANION_WINDOW_TITLES

logger = logging.getLogger(__name__)


@sense("win32_window", description="Debounced foreground, minimize-restore & DWM window geometry sense")
class Win32WindowSense:
    """Publishes sense.window.changed and coalesced sense.window.geometry events."""

    def __init__(
        self,
        *,
        hook_factory: Callable[..., Any] | None = None,
        window_info_provider: Callable[[int], WindowInfo | None] = get_window_info,
        foreground_hwnd_provider: Callable[[], int] = get_foreground_hwnd,
        rect_provider: Callable[[int], Rect | None] = get_extended_frame_bounds,
        monitor_info_provider: Callable[[int], tuple[Rect, Rect, bool] | None] = get_monitor_info_for_window,
        maximized_provider: Callable[[int], bool] = is_window_maximized_with_chrome,
        shell_checker: Callable[[int, str], bool] = is_shell_or_desktop_window,
    ) -> None:
        self._hook_factory = hook_factory or WinEventHookThread
        self._window_info_provider = window_info_provider
        self._foreground_hwnd_provider = foreground_hwnd_provider
        self._rect_provider = rect_provider
        self._monitor_info_provider = monitor_info_provider
        self._maximized_provider = maximized_provider
        self._shell_checker = shell_checker
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hook_thread: Any = None
        self._debounce_ms: int = 120
        self._location_coalesce_ms: int = 40
        self._emit_initial: bool = True
        self._debounce_handle: asyncio.TimerHandle | None = None
        self._location_coalesce_handle: asyncio.TimerHandle | None = None
        self._location_pending_hwnd: int = 0
        self._last_emitted: tuple[int, str, str] | None = None
        self._last_geometry: tuple[int, int, int, int, int, bool, bool] | None = None
        self._scoped_namechange_tid: int = -1
        self._scoped_location_tid: int = -1
        self._own_pid: int = os.getpid()

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        self._debounce_ms = int(ctx.config.get("debounce_ms", 120))
        self._location_coalesce_ms = max(10, int(ctx.config.get("location_coalesce_ms", 40)))
        self._emit_initial = bool(ctx.config.get("emit_initial", True))
        self._last_emitted = None
        self._last_geometry = None
        self._scoped_namechange_tid = -1
        self._scoped_location_tid = -1

        hook_kwargs: dict[str, Any] = {
            "events": (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MINIMIZEEND),
            "callback": self._on_win_event,
            "namechange_callback": self._on_name_change_event,
            "name": "sense-win32-window",
        }
        try:
            sig = inspect.signature(self._hook_factory)
            params = sig.parameters
            if "location_callback" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                hook_kwargs["location_callback"] = self._on_location_change_event
        except (TypeError, ValueError):
            hook_kwargs["location_callback"] = self._on_location_change_event

        self._hook_thread = self._hook_factory(**hook_kwargs)
        self._hook_thread.start()

        hwnd = self._foreground_hwnd_provider()
        if hwnd:
            if self._emit_initial:
                self._emit_window(hwnd)
            else:
                info = self._window_info_provider(hwnd)
                if info is not None and info.pid != self._own_pid and info.title not in COMPANION_WINDOW_TITLES:
                    is_shell = bool(self._shell_checker(info.hwnd, info.class_name))
                    self._set_namechange_tid(info.tid)
                    self._set_location_tid(0 if is_shell else info.tid)
                else:
                    self._set_namechange_tid(0)
                    self._set_location_tid(0)

    async def stop(self) -> None:
        if self._debounce_handle is not None:
            self._debounce_handle.cancel()
            self._debounce_handle = None
        if self._location_coalesce_handle is not None:
            self._location_coalesce_handle.cancel()
            self._location_coalesce_handle = None
        self._location_pending_hwnd = 0
        self._scoped_namechange_tid = -1
        self._scoped_location_tid = -1
        self._last_geometry = None
        if self._hook_thread is not None:
            self._hook_thread.stop()
            self._hook_thread = None

    def _set_namechange_tid(self, target_tid: int) -> None:
        if self._hook_thread is None:
            return
        tid = max(0, int(target_tid))
        if tid != self._scoped_namechange_tid:
            self._scoped_namechange_tid = tid
            setter = getattr(self._hook_thread, "set_namechange_hook_thread", None)
            if callable(setter):
                setter(tid)

    def _set_location_tid(self, target_tid: int) -> None:
        if self._hook_thread is None:
            return
        tid = max(0, int(target_tid))
        if tid != self._scoped_location_tid:
            self._scoped_location_tid = tid
            setter = getattr(self._hook_thread, "set_location_hook_thread", None)
            if callable(setter):
                setter(tid)

    def _on_win_event(
        self,
        event: int,
        hwnd: int,
        id_object: int,
        id_child: int,
        thread_id: int,
        event_time: int,
    ) -> None:
        del event, id_object, id_child, thread_id, event_time
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_debounced, int(hwnd))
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
            loop.call_soon_threadsafe(self._schedule_location_coalesced, int(hwnd))
        except RuntimeError:
            pass

    def _on_name_change_event(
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
            loop.call_soon_threadsafe(self._schedule_debounced, int(hwnd))
        except RuntimeError:
            pass

    def _schedule_debounced(self, hwnd: int) -> None:
        if self._debounce_handle is not None:
            self._debounce_handle.cancel()
            self._debounce_handle = None
        if self._loop is None:
            return
        delay = max(0.0, self._debounce_ms / 1000.0)
        self._debounce_handle = self._loop.call_later(delay, self._emit_window, hwnd)

    def _schedule_location_coalesced(self, hwnd: int) -> None:
        self._location_pending_hwnd = int(hwnd)
        if self._location_coalesce_handle is not None:
            return
        if self._loop is None:
            return
        delay = max(0.0, self._location_coalesce_ms / 1000.0)
        self._location_coalesce_handle = self._loop.call_later(delay, self._run_coalesced_geometry)

    def _run_coalesced_geometry(self) -> None:
        self._location_coalesce_handle = None
        target_hwnd = self._location_pending_hwnd
        self._location_pending_hwnd = 0
        self._emit_geometry(target_hwnd)

    def _emit_geometry(
        self,
        hwnd: int,
        *,
        info: WindowInfo | None = None,
        is_shell: bool | None = None,
    ) -> None:
        if self._ctx is None:
            return
        target_hwnd = self._foreground_hwnd_provider() or hwnd
        if not target_hwnd:
            self._set_location_tid(0)
            return
        win_info = info or self._window_info_provider(target_hwnd)
        if win_info is None:
            self._set_location_tid(0)
            return
        if win_info.pid == self._own_pid or win_info.title in COMPANION_WINDOW_TITLES:
            self._set_location_tid(0)
            return

        is_shell_val = (
            bool(self._shell_checker(win_info.hwnd, win_info.class_name))
            if is_shell is None
            else bool(is_shell)
        )
        self._set_location_tid(0 if is_shell_val else win_info.tid)

        mon = self._monitor_info_provider(win_info.hwnd)
        rect = self._rect_provider(win_info.hwnd)
        if rect is None:
            if is_shell_val and mon is not None:
                rect = mon[0]
            else:
                return
        mon_rc = mon[0] if mon is not None else rect
        is_max = False if is_shell_val else bool(self._maximized_provider(win_info.hwnd))

        if self._last_geometry is not None:
            prev_hwnd, pl, pt, pr, pb, prev_max, prev_shell = self._last_geometry
            if (prev_hwnd, prev_max, prev_shell) == (win_info.hwnd, is_max, is_shell_val):
                delta = max(
                    abs(rect.left - pl),
                    abs(rect.top - pt),
                    abs(rect.right - pr),
                    abs(rect.bottom - pb),
                )
                if delta < 2:
                    return

        self._last_geometry = (
            win_info.hwnd,
            rect.left,
            rect.top,
            rect.right,
            rect.bottom,
            is_max,
            is_shell_val,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="sense.window.geometry",
                payload={
                    "hwnd": win_info.hwnd,
                    "rect_phys": [rect.left, rect.top, rect.right, rect.bottom],
                    "mon_rc_phys": [mon_rc.left, mon_rc.top, mon_rc.right, mon_rc.bottom],
                    "is_maximized": is_max,
                    "is_shell": is_shell_val,
                    "provenance": "external_untrusted",
                },
                source="win32_window",
                priority=Priority.NORMAL,
            )
        )

    def _emit_window(self, hwnd: int) -> None:
        self._debounce_handle = None
        if self._ctx is None:
            return
        target_hwnd = self._foreground_hwnd_provider() or hwnd
        if not target_hwnd:
            self._set_namechange_tid(0)
            self._set_location_tid(0)
            return
        info = self._window_info_provider(target_hwnd)
        if info is None:
            self._set_namechange_tid(0)
            self._set_location_tid(0)
            return
        if info.pid == self._own_pid or info.title in COMPANION_WINDOW_TITLES:
            self._set_namechange_tid(0)
            self._set_location_tid(0)
            return

        is_shell = bool(self._shell_checker(info.hwnd, info.class_name))
        self._set_namechange_tid(info.tid)
        self._set_location_tid(0 if is_shell else info.tid)

        fingerprint = (info.hwnd, info.process, info.title)
        if fingerprint != self._last_emitted:
            self._last_emitted = fingerprint
            self._ctx.bus.emit_nowait(
                Event(
                    topic="sense.window.changed",
                    payload={
                        "hwnd": info.hwnd,
                        "pid": info.pid,
                        "process": info.process,
                        "title": info.title,
                        "class_name": info.class_name,
                        "provenance": "external_untrusted",
                    },
                    source="win32_window",
                    priority=Priority.NORMAL,
                )
            )

        self._emit_geometry(info.hwnd, info=info, is_shell=is_shell)
