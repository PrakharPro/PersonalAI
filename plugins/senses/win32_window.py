from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses._win32 import (
    CHILDID_SELF,
    EVENT_SYSTEM_FOREGROUND,
    EVENT_SYSTEM_MINIMIZEEND,
    OBJID_WINDOW,
    WinEventHookThread,
    WindowInfo,
    get_foreground_hwnd,
    get_window_info,
)
from ui.protocol import COMPANION_WINDOW_TITLES

logger = logging.getLogger(__name__)


@sense("win32_window", description="Debounced foreground & minimize-restore window switcher sense")
class Win32WindowSense:
    """Publishes sense.window.changed when the foreground window switches or restores."""

    def __init__(
        self,
        *,
        hook_factory: Callable[..., Any] | None = None,
        window_info_provider: Callable[[int], WindowInfo | None] = get_window_info,
        foreground_hwnd_provider: Callable[[], int] = get_foreground_hwnd,
    ) -> None:
        self._hook_factory = hook_factory or WinEventHookThread
        self._window_info_provider = window_info_provider
        self._foreground_hwnd_provider = foreground_hwnd_provider
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hook_thread: Any = None
        self._debounce_ms: int = 120
        self._emit_initial: bool = True
        self._debounce_handle: asyncio.TimerHandle | None = None
        self._last_emitted: tuple[int, str, str] | None = None
        self._scoped_namechange_tid: int = -1
        self._own_pid: int = os.getpid()

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        self._debounce_ms = int(ctx.config.get("debounce_ms", 120))
        self._emit_initial = bool(ctx.config.get("emit_initial", True))
        self._last_emitted = None
        self._scoped_namechange_tid = -1

        self._hook_thread = self._hook_factory(
            events=(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MINIMIZEEND),
            callback=self._on_win_event,
            namechange_callback=self._on_name_change_event,
            name="sense-win32-window",
        )
        self._hook_thread.start()

        hwnd = self._foreground_hwnd_provider()
        if hwnd:
            if self._emit_initial:
                self._emit_window(hwnd)
            else:
                info = self._window_info_provider(hwnd)
                if info is not None and info.pid != self._own_pid and info.title not in COMPANION_WINDOW_TITLES:
                    self._set_namechange_tid(info.tid)
                else:
                    self._set_namechange_tid(0)

    async def stop(self) -> None:
        if self._debounce_handle is not None:
            self._debounce_handle.cancel()
            self._debounce_handle = None
        self._scoped_namechange_tid = -1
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

    def _emit_window(self, hwnd: int) -> None:
        self._debounce_handle = None
        if self._ctx is None:
            return
        target_hwnd = self._foreground_hwnd_provider() or hwnd
        if not target_hwnd:
            self._set_namechange_tid(0)
            return
        info = self._window_info_provider(target_hwnd)
        if info is None:
            self._set_namechange_tid(0)
            return
        if info.pid == self._own_pid or info.title in COMPANION_WINDOW_TITLES:
            self._set_namechange_tid(0)
            return

        self._set_namechange_tid(info.tid)

        fingerprint = (info.hwnd, info.process, info.title)
        if fingerprint == self._last_emitted:
            return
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
                },
                source="win32_window",
                priority=Priority.NORMAL,
            )
        )
