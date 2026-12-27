from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from dataclasses import dataclass
import threading
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from plugins.senses import win32_uia_semantic_sense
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
    WindowInfo,
    get_extended_frame_bounds,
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


_SNAPSHOT_HOOKS_LOCK = threading.RLock()
_SNAPSHOT_HOOKS: list[Callable[[FullscreenSnapshot], Any]] = []
_LAST_SNAPSHOT: FullscreenSnapshot | None = None


def register_snapshot_hook(
    callback: Callable[[FullscreenSnapshot], Any],
    *,
    replay_last: bool = False,
) -> Callable[[], None]:
    """Idempotently register an event-driven hook invoked after live snapshot capture."""
    with _SNAPSHOT_HOOKS_LOCK:
        if callback not in _SNAPSHOT_HOOKS:
            _SNAPSHOT_HOOKS.append(callback)
        last = _LAST_SNAPSHOT if replay_last else None
    if last is not None:
        try:
            callback(last)
        except Exception:
            logger.debug("Snapshot hook replay failed", exc_info=True)
    return lambda: unregister_snapshot_hook(callback)


def unregister_snapshot_hook(callback: Callable[[FullscreenSnapshot], Any]) -> None:
    """Remove a previously registered snapshot hook if present."""
    with _SNAPSHOT_HOOKS_LOCK:
        try:
            _SNAPSHOT_HOOKS.remove(callback)
        except ValueError:
            pass


def get_last_snapshot() -> FullscreenSnapshot | None:
    """Return the most recently captured FullscreenSnapshot without polling Win32."""
    with _SNAPSHOT_HOOKS_LOCK:
        return _LAST_SNAPSHOT


def _notify_snapshot_hooks(snapshot: FullscreenSnapshot) -> None:
    with _SNAPSHOT_HOOKS_LOCK:
        global _LAST_SNAPSHOT
        _LAST_SNAPSHOT = snapshot
        hooks = tuple(_SNAPSHOT_HOOKS)
    for hook in hooks:
        try:
            hook(snapshot)
        except Exception:
            logger.debug("Snapshot hook failed", exc_info=True)


def capture_live_snapshot(
    own_pid: int,
    *,
    hwnd: int | None = None,
    info: WindowInfo | None = None,
) -> FullscreenSnapshot:
    """Read live Windows state into a FullscreenSnapshot."""
    quns = query_user_notification_state()
    fg_hwnd = get_foreground_hwnd() if hwnd is None else int(hwnd)
    if not fg_hwnd:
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

    win_info = info or get_window_info(fg_hwnd)
    class_name = win_info.class_name if win_info else ""
    pid = win_info.pid if win_info else 0
    tid = win_info.tid if win_info else 0
    process = win_info.process if win_info else ""
    title = win_info.title if win_info else ""

    mon = get_monitor_info_for_window(fg_hwnd)
    mon_rect = mon[0] if mon else None
    mon_primary = mon[2] if mon else True

    snap = FullscreenSnapshot(
        quns_state=quns,
        hwnd=fg_hwnd,
        pid=pid,
        tid=tid,
        process=process,
        title=title,
        class_name=class_name,
        is_visible_uncloaked=is_window_visible_uncloaked(fg_hwnd),
        is_shell_or_desktop=is_shell_or_desktop_window(fg_hwnd, class_name),
        is_maximized_with_chrome=is_window_maximized_with_chrome(fg_hwnd),
        window_rect=get_window_rect(fg_hwnd),
        monitor_rect=mon_rect,
        monitor_is_primary=mon_primary,
        own_pid=own_pid,
    )
    _notify_snapshot_hooks(snap)
    return snap


@sense("win32_window", description="Unified foreground window, DWM geometry & zero-polling fullscreen detector")
class Win32WindowSense:
    """Single WinEventHookThread publishing sense.window.changed, sense.window.geometry & sense.fullscreen.*."""

    def __init__(
        self,
        *,
        hook_factory: Callable[..., Any] | None = None,
        window_info_provider: Callable[[int], WindowInfo | None] = get_window_info,
        foreground_hwnd_provider: Callable[[], int] = get_foreground_hwnd,
        rect_provider: Callable[[int], Rect | None] = get_extended_frame_bounds,
        raw_rect_provider: Callable[[int], Rect | None] = get_window_rect,
        monitor_info_provider: Callable[[int], tuple[Rect, Rect, bool] | None] = get_monitor_info_for_window,
        maximized_provider: Callable[[int], bool] = is_window_maximized_with_chrome,
        visible_provider: Callable[[int], bool] = is_window_visible_uncloaked,
        quns_provider: Callable[[], int] = query_user_notification_state,
        shell_checker: Callable[[int, str], bool] = is_shell_or_desktop_window,
        uia_elements_provider: Callable[[int], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hook_factory = hook_factory or WinEventHookThread
        self._window_info_provider = window_info_provider
        self._foreground_hwnd_provider = foreground_hwnd_provider
        self._rect_provider = rect_provider
        self._raw_rect_provider = raw_rect_provider
        self._monitor_info_provider = monitor_info_provider
        self._maximized_provider = maximized_provider
        self._visible_provider = visible_provider
        self._quns_provider = quns_provider
        self._shell_checker = shell_checker
        self._uia_elements_provider = uia_elements_provider
        self._clock = clock

        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hook_thread: Any = None
        self._debounce_ms: int = 120
        self._location_coalesce_ms: int = 40
        self._emit_initial: bool = True
        self._primary_monitor_only: bool = False
        self._hidden_watchdog_s: float = 1.0
        self._bounds_tolerance_px: int = 2

        self._debounce_handle: asyncio.TimerHandle | None = None
        self._location_coalesce_handle: asyncio.TimerHandle | None = None
        self._watchdog_task: asyncio.Task[Any] | None = None
        self._location_pending_hwnd: int = 0
        self._last_emitted: tuple[int, str, str] | None = None
        self._last_geometry: tuple[int, int, int, int, int, bool, bool] | None = None
        self._scoped_namechange_tid: int = -1
        self._scoped_location_tid: int = -1
        self._own_pid: int = os.getpid()

        self._fullscreen_active: bool = False
        self._fs_active_process: str = ""
        self._fs_active_title: str = ""
        self._fs_entered_ts: float = 0.0
        self._last_uia_semantic_sig: tuple[int, str, str] | None = None
        self._last_uia_tree: win32_uia_semantic_sense.UIASemanticTree | None = None
        self._plan_fanout_synapse: Any = None

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        cfg = ctx.config
        global_senses = ctx.global_config.get("senses", {}) if isinstance(ctx.global_config, dict) else {}
        fs_cfg = global_senses.get("fullscreen_guard", {}) if isinstance(global_senses, dict) else {}

        self._debounce_ms = int(cfg.get("debounce_ms", 120))
        self._location_coalesce_ms = max(10, int(cfg.get("location_coalesce_ms", 40)))
        self._emit_initial = bool(cfg.get("emit_initial", True))
        self._primary_monitor_only = bool(cfg.get("primary_monitor_only", fs_cfg.get("primary_monitor_only", False)))
        self._hidden_watchdog_s = float(cfg.get("hidden_watchdog_s", fs_cfg.get("hidden_watchdog_s", 1.0)))
        self._bounds_tolerance_px = int(cfg.get("bounds_tolerance_px", fs_cfg.get("bounds_tolerance_px", 2)))

        self._last_emitted = None
        self._last_geometry = None
        self._scoped_namechange_tid = -1
        self._scoped_location_tid = -1
        self._fullscreen_active = False
        self._fs_active_process = ""
        self._fs_active_title = ""
        self._fs_entered_ts = 0.0
        self._last_uia_semantic_sig = None
        self._last_uia_tree = None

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

        from core.synapses.win32_window_plan_fanout_synapse import bootstrap_win32_plan_fanout_synapse

        self._plan_fanout_synapse = bootstrap_win32_plan_fanout_synapse(
            bus=ctx.bus,
            loop=self._loop,
            primary_monitor_only=self._primary_monitor_only,
            bounds_tolerance_px=self._bounds_tolerance_px,
        )

        self._evaluate_fullscreen()
        hwnd = self._foreground_hwnd_provider()
        if hwnd:
            if self._emit_initial:
                self._emit_window(hwnd)
            else:
                info = self._window_info_provider(hwnd)
                if info is not None and info.pid != self._own_pid and info.title not in COMPANION_WINDOW_TITLES:
                    is_shell = bool(self._shell_checker(info.hwnd, info.class_name))
                    self._set_namechange_tid(info.tid)
                    self._set_location_tid(0 if (is_shell or self._fullscreen_active) else info.tid)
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
        await self._stop_watchdog()
        self._location_pending_hwnd = 0
        self._scoped_namechange_tid = -1
        self._scoped_location_tid = -1
        self._last_geometry = None
        if self._plan_fanout_synapse is not None:
            self._plan_fanout_synapse.detach()
            self._plan_fanout_synapse = None
        if self._hook_thread is not None:
            self._hook_thread.stop()
            self._hook_thread = None
        self._ctx = None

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

    def _build_fullscreen_snapshot(
        self,
        *,
        hwnd: int | None = None,
        info: WindowInfo | None = None,
        mon: tuple[Rect, Rect, bool] | None = None,
        is_shell: bool | None = None,
        is_max: bool | None = None,
    ) -> FullscreenSnapshot:
        quns = self._quns_provider()
        fg_hwnd = self._foreground_hwnd_provider() if hwnd is None else int(hwnd)
        if not fg_hwnd:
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
                own_pid=self._own_pid,
            )
        win_info = info or self._window_info_provider(fg_hwnd)
        class_name = win_info.class_name if win_info else ""
        mon_data = mon if mon is not None else self._monitor_info_provider(fg_hwnd)
        shell_val = (
            bool(self._shell_checker(fg_hwnd, class_name))
            if is_shell is None
            else bool(is_shell)
        )
        max_val = (
            False
            if shell_val
            else (bool(self._maximized_provider(fg_hwnd)) if is_max is None else bool(is_max))
        )
        return FullscreenSnapshot(
            quns_state=quns,
            hwnd=fg_hwnd,
            pid=win_info.pid if win_info else 0,
            tid=win_info.tid if win_info else 0,
            process=win_info.process if win_info else "",
            title=win_info.title if win_info else "",
            class_name=class_name,
            is_visible_uncloaked=bool(self._visible_provider(fg_hwnd)),
            is_shell_or_desktop=shell_val,
            is_maximized_with_chrome=max_val,
            window_rect=self._raw_rect_provider(fg_hwnd),
            monitor_rect=mon_data[0] if mon_data else None,
            monitor_is_primary=mon_data[2] if mon_data else True,
            own_pid=self._own_pid,
        )

    def _evaluate_fullscreen(
        self,
        *,
        hwnd: int | None = None,
        info: WindowInfo | None = None,
        mon: tuple[Rect, Rect, bool] | None = None,
        is_shell: bool | None = None,
        is_max: bool | None = None,
    ) -> bool:
        if self._ctx is None:
            return False
        snapshot = self._build_fullscreen_snapshot(
            hwnd=hwnd,
            info=info,
            mon=mon,
            is_shell=is_shell,
            is_max=is_max,
        )
        decision = evaluate_fullscreen_state(
            snapshot,
            primary_monitor_only=self._primary_monitor_only,
            bounds_tolerance_px=self._bounds_tolerance_px,
        )
        elements: Any = ()
        if (
            self._uia_elements_provider is not None
            and not decision.is_fullscreen
            and snapshot.hwnd
            and not snapshot.is_shell_or_desktop
        ):
            try:
                elements = self._uia_elements_provider(snapshot.hwnd) or ()
            except Exception:
                logger.debug("UIA elements provider failed", exc_info=True)
                elements = ()
        uia_tree = win32_uia_semantic_sense.collect_uia_semantic_tree(
            snapshot,
            elements=elements,
            decision=decision,
            cache_som=bool(elements),
        )
        self._last_uia_tree = uia_tree
        if uia_tree.is_blocking_dialog:
            sig = (uia_tree.hwnd, uia_tree.dialog_kind, uia_tree.title)
            if sig != self._last_uia_semantic_sig:
                self._last_uia_semantic_sig = sig
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="sense.window.uia_semantic",
                        payload=uia_tree.to_dict(),
                        source="win32_window",
                        priority=Priority.HIGH,
                    )
                )
        else:
            self._last_uia_semantic_sig = None
        if decision.is_fullscreen and not self._fullscreen_active:
            self._fullscreen_active = True
            self._fs_active_process = snapshot.process
            self._fs_active_title = snapshot.title
            self._fs_entered_ts = self._clock()
            self._set_location_tid(0)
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
                    source="win32_window",
                    priority=Priority.CRITICAL,
                )
            )
            _notify_snapshot_hooks(snapshot)
        elif not decision.is_fullscreen and self._fullscreen_active:
            prev_process = self._fs_active_process
            prev_title = self._fs_active_title
            entered_ts = self._fs_entered_ts
            duration_s = round(max(0.0, self._clock() - entered_ts), 3) if entered_ts > 0.0 else 0.0
            self._fullscreen_active = False
            self._fs_active_process = ""
            self._fs_active_title = ""
            self._fs_entered_ts = 0.0
            if self._watchdog_task is not None and not self._watchdog_task.done():
                self._watchdog_task.cancel()
            self._watchdog_task = None
            if (
                snapshot.hwnd
                and not snapshot.is_shell_or_desktop
                and snapshot.pid != self._own_pid
                and snapshot.title not in COMPANION_WINDOW_TITLES
            ):
                self._set_location_tid(snapshot.tid)
            self._ctx.bus.emit_nowait(
                Event(
                    topic="sense.fullscreen.exited",
                    payload={
                        "previous_process": prev_process,
                        "previous_title": prev_title,
                        "duration_s": duration_s,
                        "quns_state": snapshot.quns_state,
                    },
                    source="win32_window",
                    priority=Priority.HIGH,
                )
            )
            _notify_snapshot_hooks(snapshot)
        return self._fullscreen_active

    def _start_watchdog(self) -> None:
        if self._loop is None or self._hidden_watchdog_s <= 0:
            return
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        self._watchdog_task = self._loop.create_task(
            self._hidden_watchdog_loop(),
            name="sense:win32_window:fs_watchdog",
        )

    async def _stop_watchdog(self) -> None:
        if self._watchdog_task is not None and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
        self._watchdog_task = None

    async def _hidden_watchdog_loop(self) -> None:
        """Runs ONLY while fullscreen is active so silent D3D exits always restore visibility."""
        try:
            while self._fullscreen_active:
                await asyncio.sleep(self._hidden_watchdog_s)
                if not self._fullscreen_active:
                    break
                self._evaluate_fullscreen()
        except asyncio.CancelledError:
            raise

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
            # 0ms instant fullscreen evaluation for immediate game hiding + debounced window emit
            loop.call_soon_threadsafe(self._on_foreground_immediate, int(hwnd))
        except RuntimeError:
            pass

    def _on_foreground_immediate(self, hwnd: int) -> None:
        self._evaluate_fullscreen()
        self._schedule_debounced(hwnd)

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
            self._evaluate_fullscreen(hwnd=0)
            self._set_location_tid(0)
            return
        win_info = info or self._window_info_provider(target_hwnd)
        if win_info is None:
            self._evaluate_fullscreen(hwnd=target_hwnd)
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
        mon = self._monitor_info_provider(win_info.hwnd)
        is_max = False if is_shell_val else bool(self._maximized_provider(win_info.hwnd))
        fs_now = self._evaluate_fullscreen(
            hwnd=win_info.hwnd,
            info=win_info,
            mon=mon,
            is_shell=is_shell_val,
            is_max=is_max,
        )
        self._set_location_tid(0 if (is_shell_val or fs_now) else win_info.tid)

        rect = self._rect_provider(win_info.hwnd)
        if rect is None:
            if is_shell_val and mon is not None:
                rect = mon[0]
            else:
                return
        mon_rc = mon[0] if mon is not None else rect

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
            self._evaluate_fullscreen(hwnd=0)
            self._set_namechange_tid(0)
            self._set_location_tid(0)
            return
        info = self._window_info_provider(target_hwnd)
        if info is None:
            self._evaluate_fullscreen(hwnd=target_hwnd)
            self._set_namechange_tid(0)
            self._set_location_tid(0)
            return
        if info.pid == self._own_pid or info.title in COMPANION_WINDOW_TITLES:
            self._set_namechange_tid(0)
            self._set_location_tid(0)
            return

        is_shell = bool(self._shell_checker(info.hwnd, info.class_name))
        self._set_namechange_tid(info.tid)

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
                    },
                    source="win32_window",
                    priority=Priority.NORMAL,
                )
            )
            if _SNAPSHOT_HOOKS:
                _notify_snapshot_hooks(
                    self._build_fullscreen_snapshot(hwnd=info.hwnd, info=info, is_shell=is_shell)
                )

        self._emit_geometry(info.hwnd, info=info, is_shell=is_shell)
