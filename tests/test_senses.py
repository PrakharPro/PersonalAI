from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.loader import PluginContext
from plugins.senses._win32 import (
    CHILDID_SELF,
    EVENT_OBJECT_NAMECHANGE,
    EVENT_SYSTEM_FOREGROUND,
    EVENT_SYSTEM_MINIMIZEEND,
    OBJID_WINDOW,
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_APP,
    QUNS_BUSY,
    QUNS_PRESENTATION_MODE,
    QUNS_QUIET_TIME,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
    WinEventHookThread,
    WindowInfo,
)
from plugins.senses.idle_hook import IdleHookSense
from plugins.senses.win32_window import FullscreenSnapshot, Win32WindowSense, evaluate_fullscreen_state
from ui.protocol import OVERLAY_WINDOW_TITLE


class _FakeHookThread:
    def __init__(
        self,
        events: tuple[int, ...],
        callback: Any,
        *,
        location_callback: Any = None,
        namechange_callback: Any = None,
        name: str = "",
    ) -> None:
        self.events = tuple(events)
        self.callback = callback
        self.location_callback = location_callback
        self.namechange_callback = namechange_callback
        self.name = name
        self.started = False
        self.stopped = False
        self.location_tid_history: list[int] = []
        self.namechange_tid_history: list[int] = []

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def set_location_hook_thread(self, tid: int) -> None:
        self.location_tid_history.append(tid)

    def set_namechange_hook_thread(self, tid: int) -> None:
        self.namechange_tid_history.append(tid)


def _make_ctx(bus: EventBus, config: dict[str, Any] | None = None) -> PluginContext:
    import logging

    return PluginContext(
        bus=bus,
        config=config or {},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test"),
    )


async def test_win32_window_hooks_foreground_and_minimizeend_with_debounce() -> None:
    bus = EventBus()
    received: list[Event] = []
    bus.subscribe("sense.window.changed", lambda ev: received.append(ev))

    current_hwnd = 100
    windows = {
        100: WindowInfo(100, 1000, 10, "Code.exe", "main.py", "Chrome_WidgetWin_1"),
        200: WindowInfo(200, 2000, 20, "wt.exe", "PowerShell", "CASCADIA_HOSTING_WINDOW_CLASS"),
        300: WindowInfo(300, 3000, 30, "chrome.exe", "YouTube", "Chrome_WidgetWin_1"),
    }

    sense = Win32WindowSense(
        hook_factory=_FakeHookThread,
        window_info_provider=lambda hwnd: windows.get(hwnd),
        foreground_hwnd_provider=lambda: current_hwnd,
    )
    await sense.start(_make_ctx(bus, {"debounce_ms": 50, "emit_initial": True}))
    await bus.drain()

    hook: _FakeHookThread = sense._hook_thread
    assert hook.started
    assert EVENT_SYSTEM_FOREGROUND in hook.events
    assert EVENT_SYSTEM_MINIMIZEEND in hook.events
    assert len(received) == 1
    assert received[0].payload["process"] == "Code.exe"

    # Rapid burst of foreground switches collapses to the final settled window.
    current_hwnd = 200
    hook.callback(EVENT_SYSTEM_FOREGROUND, 200, 0, 0, 20, 1)
    await asyncio.sleep(0.015)
    current_hwnd = 300
    hook.callback(EVENT_SYSTEM_MINIMIZEEND, 300, 0, 0, 30, 2)

    await asyncio.sleep(0.09)
    await bus.drain()
    assert len(received) == 2
    assert received[1].payload["process"] == "chrome.exe"

    # Duplicate firing for the same active window is deduplicated.
    hook.callback(EVENT_SYSTEM_MINIMIZEEND, 300, 0, 0, 30, 3)
    await asyncio.sleep(0.08)
    await bus.drain()
    assert len(received) == 2

    await sense.stop()
    assert hook.stopped


def _snapshot(**overrides: Any) -> FullscreenSnapshot:
    defaults: dict[str, Any] = {
        "quns_state": QUNS_ACCEPTS_NOTIFICATIONS,
        "hwnd": 111,
        "pid": 2222,
        "tid": 3333,
        "process": "app.exe",
        "title": "App",
        "class_name": "AppWnd",
        "is_visible_uncloaked": True,
        "is_shell_or_desktop": False,
        "is_maximized_with_chrome": False,
        "window_rect": Rect(100, 100, 1000, 700),
        "monitor_rect": Rect(0, 0, 1920, 1080),
        "monitor_is_primary": True,
        "own_pid": 9999,
    }
    defaults.update(overrides)
    return FullscreenSnapshot(**defaults)


def test_fullscreen_decision_matrix() -> None:
    # Exclusive D3D / Presentation / Busy
    assert evaluate_fullscreen_state(_snapshot(quns_state=QUNS_RUNNING_D3D_FULL_SCREEN)).is_fullscreen
    assert evaluate_fullscreen_state(_snapshot(quns_state=QUNS_PRESENTATION_MODE)).is_fullscreen
    assert evaluate_fullscreen_state(_snapshot(quns_state=QUNS_BUSY)).is_fullscreen

    # Quiet time / UWP app must NOT trigger false fullscreen
    assert not evaluate_fullscreen_state(_snapshot(quns_state=QUNS_QUIET_TIME)).is_fullscreen
    assert not evaluate_fullscreen_state(_snapshot(quns_state=QUNS_APP)).is_fullscreen

    # Borderless fullscreen & F11 browser covering monitor
    borderless = _snapshot(window_rect=Rect(0, 0, 1920, 1080), is_maximized_with_chrome=False)
    assert evaluate_fullscreen_state(borderless).is_fullscreen

    # Normal maximized window with auto-hidden taskbar (has WS_CAPTION + WS_THICKFRAME)
    maximized = _snapshot(window_rect=Rect(0, 0, 1920, 1080), is_maximized_with_chrome=True)
    assert not evaluate_fullscreen_state(maximized).is_fullscreen

    # Desktop / shell windows covering entire monitor must NOT trigger fullscreen
    shell = _snapshot(
        window_rect=Rect(0, 0, 1920, 1080),
        is_shell_or_desktop=True,
        class_name="Progman",
    )
    assert not evaluate_fullscreen_state(shell).is_fullscreen

    # Cloaked / hidden / own overlay window must NOT trigger fullscreen
    assert not evaluate_fullscreen_state(
        _snapshot(window_rect=Rect(0, 0, 1920, 1080), is_visible_uncloaked=False)
    ).is_fullscreen
    assert not evaluate_fullscreen_state(
        _snapshot(window_rect=Rect(0, 0, 1920, 1080), pid=9999)
    ).is_fullscreen
    assert not evaluate_fullscreen_state(
        _snapshot(window_rect=Rect(0, 0, 1920, 1080), title=OVERLAY_WINDOW_TITLE)
    ).is_fullscreen

    # Secondary monitor respect
    secondary_fs = _snapshot(window_rect=Rect(1920, 0, 3840, 1080), monitor_rect=Rect(1920, 0, 3840, 1080), monitor_is_primary=False)
    assert evaluate_fullscreen_state(secondary_fs, primary_monitor_only=False).is_fullscreen
    assert not evaluate_fullscreen_state(secondary_fs, primary_monitor_only=True).is_fullscreen


async def test_fullscreen_guard_scopes_location_hook_and_tracks_edges() -> None:
    bus = EventBus()
    events: list[Event] = []
    bus.subscribe("sense.fullscreen.*", lambda ev: events.append(ev))

    monitor = Rect(0, 0, 1920, 1080)
    windows = {
        500: WindowInfo(500, 5000, 7001, "chrome.exe", "YouTube", "Chrome_WidgetWin_1"),
        600: WindowInfo(600, 6000, 8002, "Code.exe", "Editor", "Chrome_WidgetWin_1"),
    }
    rects = {500: Rect(100, 100, 1000, 700), 600: Rect(100, 100, 1000, 700)}
    fg = [500]

    sense = Win32WindowSense(
        hook_factory=_FakeHookThread,
        window_info_provider=lambda hwnd: windows.get(hwnd),
        foreground_hwnd_provider=lambda: fg[0],
        rect_provider=lambda hwnd: rects.get(hwnd),
        raw_rect_provider=lambda hwnd: rects.get(hwnd),
        monitor_info_provider=lambda _hwnd: (monitor, monitor, True),
        maximized_provider=lambda _hwnd: False,
        visible_provider=lambda _hwnd: True,
        quns_provider=lambda: QUNS_ACCEPTS_NOTIFICATIONS,
        shell_checker=lambda _hwnd, _cls: False,
    )
    await sense.start(
        _make_ctx(
            bus,
            {"location_coalesce_ms": 20, "debounce_ms": 10, "hidden_watchdog_s": 0.2},
        )
    )
    await bus.drain()

    hook: _FakeHookThread = sense._hook_thread
    assert EVENT_SYSTEM_FOREGROUND in hook.events
    assert EVENT_SYSTEM_MINIMIZEEND in hook.events
    # Initially normal Chrome window -> scoped strictly to tid 7001
    assert hook.location_tid_history == [7001]
    assert events == []

    # User presses F11 -> LOCATIONCHANGE on foreground window triggers fullscreen entered & unhooks location hook (tid=0)
    rects[500] = Rect(0, 0, 1920, 1080)
    hook.location_callback(0x800B, 500, OBJID_WINDOW, CHILDID_SELF, 7001, 10)
    await asyncio.sleep(0.05)
    await bus.drain()

    assert len(events) == 1
    assert events[0].topic == "sense.fullscreen.entered"
    assert events[0].payload["reason"] == "bounds"
    assert hook.location_tid_history == [7001, 0]

    # Duplicate foreground event while already fullscreen must not re-emit entered
    hook.callback(EVENT_SYSTEM_FOREGROUND, 500, 0, 0, 7001, 11)
    await bus.drain()
    assert len(events) == 1

    # Game/video exits fullscreen via MINIMIZEEND or foreground switch -> re-hooks location to new window tid
    fg[0] = 600
    hook.callback(EVENT_SYSTEM_MINIMIZEEND, 600, 0, 0, 8002, 12)
    await asyncio.sleep(0)
    await bus.drain()

    assert len(events) == 2
    assert events[1].topic == "sense.fullscreen.exited"
    assert hook.location_tid_history == [7001, 0, 8002]

    await sense.stop()
    assert hook.stopped


async def test_idle_hook_thresholds_and_resume() -> None:
    bus = EventBus()
    events: list[Event] = []
    bus.subscribe("sense.idle.*", lambda ev: events.append(ev))

    fake_idle = [0.0]
    sense = IdleHookSense(idle_provider=lambda: fake_idle[0])

    # Use small thresholds & fast wake check for deterministic quick test
    await sense.start(
        _make_ctx(
            bus,
            {"thresholds_s": [1, 2], "wake_check_interval_s": 0.05, "active_reset_s": 0.5},
        )
    )
    await asyncio.sleep(0.05)
    assert events == []

    fake_idle[0] = 2.5
    # Trigger wake via window change or wait briefly
    await bus.publish(Event(topic="sense.window.changed"))
    await asyncio.sleep(0.1)
    await bus.drain()

    topics = [e.topic for e in events]
    assert topics == ["sense.idle.threshold", "sense.idle.threshold"]
    assert [e.payload["threshold_seconds"] for e in events] == [1, 2]

    # User moves mouse / presses key -> idle resets below active_reset_s
    fake_idle[0] = 0.1
    await asyncio.sleep(0.1)
    await bus.drain()

    assert events[-1].topic == "sense.idle.resumed"
    assert events[-1].payload["reached_threshold"] == 2

    await sense.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 hook smoke test runs on Windows")
def test_real_win_event_hook_thread_clean_start_stop() -> None:
    received: list[int] = []
    thread = WinEventHookThread(
        events=(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MINIMIZEEND),
        callback=lambda ev, *_args: received.append(ev),
        location_callback=lambda ev, *_args: received.append(ev),
        namechange_callback=lambda ev, *_args: received.append(ev),
        name="smoke-hook",
    )
    thread.start(timeout=2.0)
    thread.set_location_hook_thread(0)
    thread.set_namechange_hook_thread(0)
    thread.stop(timeout=2.0)
    assert thread._thread is None


async def test_win32_window_tracks_foreground_tab_title_changes_via_scoped_namechange() -> None:
    bus = EventBus()
    received: list[Event] = []
    bus.subscribe("sense.window.changed", lambda ev: received.append(ev))

    current_hwnd = 100
    windows = {
        100: WindowInfo(100, 1000, 111, "Code.exe", "main.py", "Chrome_WidgetWin_1"),
        200: WindowInfo(200, 2000, 222, "chrome.exe", "Docs - Google Chrome", "Chrome_WidgetWin_1"),
    }

    sense = Win32WindowSense(
        hook_factory=_FakeHookThread,
        window_info_provider=lambda hwnd: windows.get(hwnd),
        foreground_hwnd_provider=lambda: current_hwnd,
    )
    await sense.start(_make_ctx(bus, {"debounce_ms": 40, "emit_initial": True}))
    await bus.drain()

    hook: _FakeHookThread = sense._hook_thread
    assert hook.namechange_tid_history == [111]
    assert len(received) == 1

    # Switch foreground to Chrome -> namechange hook re-scopes strictly to Chrome's tid 222
    current_hwnd = 200
    hook.callback(EVENT_SYSTEM_FOREGROUND, 200, OBJID_WINDOW, CHILDID_SELF, 222, 1)
    await asyncio.sleep(0.08)
    await bus.drain()
    assert hook.namechange_tid_history == [111, 222]
    assert len(received) == 2
    assert received[-1].payload["title"] == "Docs - Google Chrome"

    # Non-window / child-element / background-HWND NAMECHANGE events must be ignored
    windows[200] = WindowInfo(200, 2000, 222, "chrome.exe", "Lo-Fi - YouTube - Google Chrome", "Chrome_WidgetWin_1")
    hook.namechange_callback(EVENT_OBJECT_NAMECHANGE, 200, -4, CHILDID_SELF, 222, 2)  # OBJID_CLIENT != OBJID_WINDOW
    hook.namechange_callback(EVENT_OBJECT_NAMECHANGE, 200, OBJID_WINDOW, 1, 222, 3)  # child != 0
    hook.namechange_callback(EVENT_OBJECT_NAMECHANGE, 100, OBJID_WINDOW, CHILDID_SELF, 111, 4)  # background HWND
    await asyncio.sleep(0.08)
    await bus.drain()
    assert len(received) == 2

    # Foreground HWND top-level NAMECHANGE (tab switch to YouTube) emits debounced sense.window.changed
    hook.namechange_callback(EVENT_OBJECT_NAMECHANGE, 200, OBJID_WINDOW, CHILDID_SELF, 222, 5)
    await asyncio.sleep(0.08)
    await bus.drain()
    assert len(received) == 3
    assert received[-1].payload["process"] == "chrome.exe"
    assert received[-1].payload["title"] == "Lo-Fi - YouTube - Google Chrome"

    # Duplicate NAMECHANGE with identical title is deduplicated
    hook.namechange_callback(EVENT_OBJECT_NAMECHANGE, 200, OBJID_WINDOW, CHILDID_SELF, 222, 6)
    await asyncio.sleep(0.08)
    await bus.drain()
    assert len(received) == 3

    await sense.stop()
