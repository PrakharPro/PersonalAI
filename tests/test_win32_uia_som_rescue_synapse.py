"""Deterministic unit tests for Win32 UIA Semantic Control Tree & SoM rescue synapse."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from core.automations import AutomationEngine
from core.bus import Event
from core.synapses.win32_window_automations_synapse import (
    Win32WindowAutomationsSynapse,
    build_redacted_uia_control_tree,
    classify_blocking_dialog,
    register_ui_a_som_rescue_hook,
)
from core.vision_som import UIAElement, get_last_som_element
from plugins.senses import win32_window
from plugins.senses._win32 import (
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
    WindowInfo,
)
from plugins.senses.win32_window import FullscreenSnapshot, evaluate_fullscreen_state


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self.subs: list[tuple[str, Any]] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)

    async def publish(self, event: Event) -> None:
        self.events.append(event)

    def subscribe(self, topic: str, handler: Any, **_kwargs: Any) -> Any:
        self.subs.append((topic, handler))
        return lambda: None


class _FakeMemory:
    def __init__(self) -> None:
        self._next_id = 1
        self._next_job_id = 1
        self.automations: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []

    def list_automations(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        if enabled_only:
            return [a for a in self.automations if a.get("enabled", True)]
        return list(self.automations)

    def get_automation(self, aid: int) -> dict[str, Any] | None:
        for rec in self.automations:
            if rec["id"] == aid:
                return dict(rec)
        return None

    def enqueue_job(self, kind: str, *, payload: dict[str, Any], priority: str = "now") -> dict[str, Any]:
        job = {"id": self._next_job_id, "kind": kind, "payload": dict(payload), "priority": priority}
        self._next_job_id += 1
        self.jobs.append(job)
        return dict(job)

    def record_automation_run(self, aid: int, *, status: str, output: str) -> None:
        self.runs.append({"automation_id": aid, "status": status, "output": output})

    def create_automation(
        self,
        *,
        name: str,
        trigger_type: str,
        trigger_config: dict[str, Any],
        action_prompt: str,
        enabled: bool = True,
    ) -> dict[str, Any]:
        rec = {
            "id": self._next_id,
            "name": name,
            "trigger_type": trigger_type,
            "trigger_config": dict(trigger_config),
            "action_prompt": action_prompt,
            "enabled": enabled,
        }
        self._next_id += 1
        self.automations.append(rec)
        return dict(rec)

    def update_automation(self, aid: int, **kwargs: Any) -> dict[str, Any] | None:
        for rec in self.automations:
            if rec["id"] == aid:
                rec.update(kwargs)
                return dict(rec)
        return None


def _make_snapshot(
    *,
    hwnd: int = 2002,
    pid: int = 5150,
    process: str = "builder.exe",
    title: str = "Build Error Dialog",
    class_name: str = "#32770",
    quns_state: int = QUNS_ACCEPTS_NOTIFICATIONS,
    is_maximized: bool = False,
    window_rect: Rect | None = Rect(200, 180, 760, 520),
    monitor_rect: Rect | None = Rect(0, 0, 1920, 1080),
    own_pid: int = 9999,
) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=7,
        process=process,
        title=title,
        class_name=class_name,
        is_visible_uncloaked=True,
        is_shell_or_desktop=False,
        is_maximized_with_chrome=is_maximized,
        window_rect=window_rect,
        monitor_rect=monitor_rect,
        monitor_is_primary=True,
        own_pid=own_pid,
    )


def _secret_elements(hwnd: int = 2002) -> list[UIAElement]:
    return [
        UIAElement(
            som_id=1,
            name="OPENAI_API_KEY=sk-proj-1234567890abcdefghijklmnop",
            control_type="Text",
            automation_id="lbl_env",
            x=220,
            y=220,
            width=300,
            height=24,
            value="Authorization: Bearer super_secret_token_987654321",
            hwnd=hwnd,
        ),
        UIAElement(
            som_id=2,
            name="Token",
            control_type="Edit",
            automation_id="txt_jwt",
            x=220,
            y=260,
            width=280,
            height=28,
            value="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456",
            hwnd=hwnd,
        ),
        UIAElement(
            som_id=3,
            name="Password",
            control_type="Edit",
            automation_id="txt_password",
            x=220,
            y=300,
            width=280,
            height=28,
            value="Hunter2SuperSecret!",
            hwnd=hwnd,
        ),
        UIAElement(
            som_id=4,
            name="Format Disk",
            control_type="Button",
            automation_id="btn_format",
            x=240,
            y=440,
            width=120,
            height=34,
            hwnd=hwnd,
        ),
        UIAElement(
            som_id=5,
            name="Retry",
            control_type="Button",
            automation_id="btn_retry",
            x=560,
            y=440,
            width=100,
            height=34,
            hwnd=hwnd,
            focused=True,
        ),
    ]


def test_build_redacted_uia_control_tree_strips_secrets_and_caches_safe_som() -> None:
    snap = _make_snapshot(
        title="Error: postgres://admin:dbpass99@localhost/app DATABASE_URL=postgres://u:pw@db/prod"
    )
    tree = build_redacted_uia_control_tree(snap, _secret_elements(hwnd=snap.hwnd))

    assert tree.is_blocking_dialog is True
    assert tree.dialog_kind == "blocking_dialog"
    assert tree.redaction_count >= 5
    assert "dbpass99" not in tree.title
    assert "sk-proj-1234567890" not in tree.nodes[0].name
    assert "super_secret_token_987654321" not in tree.nodes[0].value
    assert "eyJhbGciOiJIUzI1NiJ9" not in tree.nodes[1].value
    assert "Hunter2SuperSecret!" not in tree.nodes[2].value
    assert tree.nodes[2].value == "[REDACTED:PASSWORD]"
    assert "value" in tree.nodes[2].redacted_fields
    assert tree.primary_som_target is not None
    assert tree.primary_som_target["name"] == "Retry"
    assert tree.primary_som_target["som_id"] == 5

    cached_pw = get_last_som_element(3)
    assert cached_pw is not None
    assert "Hunter2SuperSecret!" not in cached_pw.value
    assert cached_pw.value == "[REDACTED:PASSWORD]"


def test_blocking_dialog_error_toast_normal_and_fullscreen_classification() -> None:
    err_snap = _make_snapshot(title="Connection Lost Toast", class_name="Windows.UI.Core.CoreWindow")
    is_blk, kind, _ = classify_blocking_dialog(err_snap, evaluate_fullscreen_state(err_snap))
    assert (is_blk, kind) == (True, "error_toast")

    normal_snap = _make_snapshot(
        process="chrome.exe",
        title="Documentation - Browser",
        class_name="Chrome_WidgetWin_1",
        is_maximized=True,
        window_rect=Rect(0, 0, 1920, 1040),
    )
    is_blk_n, kind_n, _ = classify_blocking_dialog(normal_snap, evaluate_fullscreen_state(normal_snap))
    assert (is_blk_n, kind_n) == (False, "normal")

    fs_snap = _make_snapshot(quns_state=QUNS_RUNNING_D3D_FULL_SCREEN, window_rect=Rect(0, 0, 1920, 1080))
    is_blk_f, kind_f, _ = classify_blocking_dialog(fs_snap, evaluate_fullscreen_state(fs_snap))
    assert (is_blk_f, kind_f) == (False, "fullscreen_suppressed")


def test_synapse_schedules_som_rescue_respects_cron_and_cooldown() -> None:
    now_mono = [100.0]
    mem = _FakeMemory()
    bus = _FakeBus()
    snap = _make_snapshot(title="Build Failed Error")

    async def _fake_uia(**_kwargs: Any) -> list[UIAElement]:
        return _secret_elements(hwnd=snap.hwnd)

    with pytest.raises(ValueError):
        Win32WindowAutomationsSynapse(cron_guard_expr="not a cron")

    synapse = Win32WindowAutomationsSynapse(
        memory=mem,
        bus=bus,
        uia_enumerator=_fake_uia,
        cron_guard_expr="0-59 9-17 * * *",
        cooldown_s=30.0,
        clock=lambda: now_mono[0],
    )

    outside = asyncio.run(synapse.aprocess_snapshot(snap, now=datetime(2026, 5, 1, 22, 0)))
    assert outside["rescue_scheduled"] is False
    assert outside["reason"] == "outside_cron_window"
    assert mem.automations == []

    inside = asyncio.run(synapse.aprocess_snapshot(snap, now=datetime(2026, 5, 1, 10, 15)))
    assert inside["rescue_scheduled"] is True
    assert inside["reason"] == "scheduled"
    assert len(mem.automations) == 2  # proactive app_event + 1-click manual shortcut
    assert "vision_som" in mem.automations[0]["action_prompt"]
    assert "Retry" in mem.automations[0]["action_prompt"]
    topics = [e.topic for e in bus.events]
    assert "win32.uia.som.control_tree" in topics
    assert "synapse.win32_uia_som.rescue_scheduled" in topics

    # Cooldown prevents duplicate scheduling inside 30s
    now_mono[0] = 110.0
    cooled = asyncio.run(synapse.aprocess_snapshot(snap, now=datetime(2026, 5, 1, 10, 16)))
    assert cooled["rescue_scheduled"] is False
    assert cooled["reason"] == "cooldown_active"

    # Normal window does not schedule
    normal = _make_snapshot(
        hwnd=3003,
        process="code.exe",
        title="Editor",
        class_name="Chrome_WidgetWin_1",
        is_maximized=True,
        window_rect=Rect(0, 0, 1920, 1040),
    )
    norm_res = asyncio.run(synapse.aprocess_snapshot(normal, now=datetime(2026, 5, 1, 10, 17)))
    assert norm_res["rescue_scheduled"] is False
    assert norm_res["reason"] == "normal"


def test_automation_engine_wiring_and_capture_live_snapshot_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mem = _FakeMemory()
    bus = _FakeBus()
    engine = AutomationEngine(memory=mem, bus=bus)
    snap = _make_snapshot(hwnd=4004, title="Fatal Exception Alert")
    seen_hooks: list[FullscreenSnapshot] = []

    async def _run() -> None:
        await engine.start()
        try:
            assert isinstance(engine._uia_som_rescue_hook, Win32WindowAutomationsSynapse)

            monkeypatch.setattr(win32_window, "query_user_notification_state", lambda: QUNS_ACCEPTS_NOTIFICATIONS)
            monkeypatch.setattr(win32_window, "get_foreground_hwnd", lambda: snap.hwnd)
            monkeypatch.setattr(
                win32_window,
                "get_window_info",
                lambda _h: WindowInfo(
                    hwnd=snap.hwnd, pid=snap.pid, tid=snap.tid,
                    process=snap.process, title=snap.title, class_name=snap.class_name,
                ),
            )
            monkeypatch.setattr(win32_window, "get_monitor_info_for_window", lambda _h: (snap.monitor_rect, snap.monitor_rect, True))
            monkeypatch.setattr(win32_window, "is_window_visible_uncloaked", lambda _h: True)
            monkeypatch.setattr(win32_window, "is_shell_or_desktop_window", lambda _h, _c: False)
            monkeypatch.setattr(win32_window, "is_window_maximized_with_chrome", lambda _h: False)
            monkeypatch.setattr(win32_window, "get_window_rect", lambda _h: snap.window_rect)

            unreg = win32_window.register_snapshot_hook(seen_hooks.append)
            try:
                live = win32_window.capture_live_snapshot(9999)
                assert live.hwnd == snap.hwnd
                assert len(seen_hooks) == 1
                assert seen_hooks[0].hwnd == snap.hwnd
            finally:
                unreg()

            async def _fake_uia(**_kwargs: Any) -> list[UIAElement]:
                return _secret_elements(hwnd=snap.hwnd)

            hook = register_ui_a_som_rescue_hook(
                engine,
                snapshot_provider=lambda _pid, hwnd=None: snap,
                uia_enumerator=_fake_uia,
            )
            assert hook is engine._uia_som_rescue_hook
            await engine._on_app_event(
                Event(
                    topic="sense.window.changed",
                    payload={"hwnd": snap.hwnd, "process": snap.process, "title": snap.title},
                    source="win32_window",
                )
            )
            assert len(mem.automations) == 2
            assert any(e.topic == "win32.uia.som.control_tree" for e in bus.events)
            assert any(e.topic == "synapse.win32_uia_som.rescue_scheduled" for e in bus.events)

            await engine._on_system_event(
                Event(topic="sense.system.alert", payload={"kind": "dialog_stall"}, source="vitals")
            )
            assert len(mem.jobs) >= 1
            assert any("vision_som" in j["payload"]["prompt"] for j in mem.jobs)
        finally:
            await engine.stop()
            assert engine._uia_som_rescue_hook is None

    asyncio.run(_run())


def test_capture_live_snapshot_hook_emits_bus_tree_and_dispatches_som_rescue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mem = _FakeMemory()
    bus = _FakeBus()
    engine = AutomationEngine(memory=mem, bus=bus)
    snap = _make_snapshot(hwnd=5005, title="Error: Bearer super_secret_token_987654321")

    async def _fake_uia(**_kwargs: Any) -> list[UIAElement]:
        return _secret_elements(hwnd=snap.hwnd)

    async def _run() -> None:
        await engine.start()
        try:
            synapse = register_ui_a_som_rescue_hook(
                engine,
                snapshot_provider=lambda _pid, hwnd=None: snap,
                uia_enumerator=_fake_uia,
            )
            monkeypatch.setattr(win32_window, "query_user_notification_state", lambda: QUNS_ACCEPTS_NOTIFICATIONS)
            monkeypatch.setattr(win32_window, "get_foreground_hwnd", lambda: snap.hwnd)
            monkeypatch.setattr(
                win32_window,
                "get_window_info",
                lambda _h: WindowInfo(
                    hwnd=snap.hwnd, pid=snap.pid, tid=snap.tid,
                    process=snap.process, title=snap.title, class_name=snap.class_name,
                ),
            )
            monkeypatch.setattr(win32_window, "get_monitor_info_for_window", lambda _h: (snap.monitor_rect, snap.monitor_rect, True))
            monkeypatch.setattr(win32_window, "is_window_visible_uncloaked", lambda _h: True)
            monkeypatch.setattr(win32_window, "is_shell_or_desktop_window", lambda _h, _c: False)
            monkeypatch.setattr(win32_window, "is_window_maximized_with_chrome", lambda _h: False)
            monkeypatch.setattr(win32_window, "get_window_rect", lambda _h: snap.window_rect)

            win32_window.capture_live_snapshot(9999)
            if synapse._pending_tasks:
                await asyncio.gather(*list(synapse._pending_tasks))

            tree_events = [e for e in bus.events if e.topic == "win32.uia.som.control_tree"]
            assert len(tree_events) == 1
            payload = tree_events[0].payload
            assert payload["is_blocking_dialog"] is True
            assert payload["primary_som_target"]["name"] == "Retry"
            assert "super_secret_token_987654321" not in payload["title"]

            cached_retry = get_last_som_element(5)
            assert cached_retry is not None and cached_retry.name == "Retry"
            cached_pw = get_last_som_element(3)
            assert cached_pw is not None and cached_pw.value == "[REDACTED:PASSWORD]"

            assert any(e.topic == "synapse.win32_uia_som.rescue_scheduled" for e in bus.events)
            assert any(e.topic == "automation.run.started" for e in bus.events)
            assert len(mem.jobs) == 1
            assert "vision_som" in mem.jobs[0]["payload"]["prompt"]
        finally:
            await engine.stop()

    asyncio.run(_run())
