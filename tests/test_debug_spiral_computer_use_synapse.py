"""Behavioral tests for Debug Spiral -> read-only Computer-Use recovery synapse."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from typing import Any

import pytest
from PIL import Image

from core.bus import Event, EventBus
from core.computer_use import ComputerUseAgent, extract_diagnostic_error_signals
from core.loader import PluginContext
from core.state import CompanionState, WindowTransition
from core.synapses.debug_spiral_computer_use_synapse import (
    DebugSpiralComputerUseSynapse,
    build_step_previewed_recovery_plan,
    trigger_debug_spiral_recovery,
)
from core.tools.gui_tools import abort_active_gui, reset_gui_abort
from plugins.rules.debug_spiral import DebugSpiralRule


def _tiny_jpeg_b64(rgb: tuple[int, int, int] = (24, 30, 48)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color=rgb).save(buf, format="JPEG", quality=75)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_spiral_history(
    pairs: int,
    *,
    now: float = 200.0,
    dev_proc: str = "Code.exe",
    dev_title: str = "app_service.py - VS Code",
    dev_hwnd: int = 1042,
    browser_proc: str = "chrome.exe",
    browser_title: str = "KeyError troubleshooting - Docs",
) -> list[WindowTransition]:
    entries: list[WindowTransition] = []
    start_ts = now - (pairs * 2 * 4.0)
    idx = 0
    for _ in range(pairs):
        entries.append(
            WindowTransition(
                hwnd=dev_hwnd, pid=111, process=dev_proc, title=dev_title, class_name="Chrome_WidgetWin_1", ts=start_ts + idx * 4.0
            )
        )
        idx += 1
        entries.append(
            WindowTransition(
                hwnd=2088, pid=222, process=browser_proc, title=browser_title, class_name="Chrome_WidgetWin_1", ts=start_ts + idx * 4.0
            )
        )
        idx += 1
    entries.append(
        WindowTransition(
            hwnd=dev_hwnd, pid=111, process=dev_proc, title=dev_title, class_name="Chrome_WidgetWin_1", ts=now - 1.0
        )
    )
    return entries


def _make_ctx(bus: EventBus, *, config: dict[str, Any], state: CompanionState) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config,
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.debug_spiral_synapse"),
        state=state,
    )


def test_extract_diagnostic_error_signals_filters_and_dedups() -> None:
    ocr = "\n".join([
        "File Explorer",
        "Traceback (most recent call last):",
        "KeyError: 'session_id'",
        "keyerror: 'session_id'",
        "Some normal status bar text",
        "FAILED tests/test_auth.py::test_login",
        "HTTP 500 Internal Server Error",
    ])
    signals = extract_diagnostic_error_signals(ocr, max_signals=5)
    assert len(signals) == 4
    assert signals[0] == "Traceback (most recent call last):"
    assert signals[1] == "KeyError: 'session_id'"
    assert signals[2].startswith("FAILED tests/test_auth.py")
    assert "HTTP 500" in signals[3]


@pytest.mark.asyncio
async def test_capture_diagnostic_preview_is_read_only_and_emits_event(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_gui_abort()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    diag_events: list[dict[str, Any]] = []
    bus.subscribe("computer_use.diagnostic_capture", lambda ev: diag_events.append(dict(ev.payload)))

    act_called = False

    async def _forbid_act(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal act_called
        act_called = True
        return {"ok": True}

    monkeypatch.setattr("core.computer_use._default_act", _forbid_act)

    async def _fake_observe(step: int, hwnd: int | None) -> dict[str, Any]:
        return {
            "step": step,
            "hwnd": hwnd or 555,
            "process": "Code.exe",
            "title": "auth.py - Visual Studio Code",
            "width": 1280,
            "height": 720,
            "image_b64": _tiny_jpeg_b64((15, 25, 45)),
            "elements": [
                {"som_id": 1, "name": "Problems", "control_type": "TabItem", "center": [120, 680], "focused": False},
                {"som_id": 2, "name": "Format Disk", "control_type": "Button", "center": [300, 680]},
            ],
            "ocr_text": "Terminal\nModuleNotFoundError: No module named 'missing_pkg'\nExit code 1",
        }

    agent = ComputerUseAgent(post_act_delay_s=0.0)
    res = await agent.capture_diagnostic_preview(
        "Diagnose spiral", target_hwnd=555, observe_fn=_fake_observe, bus=bus
    )
    await bus.drain()

    assert res["ok"] is True
    assert res["status"] == "captured"
    assert res["read_only"] is True
    assert res["mutating"] is False
    assert res["actions_executed"] == 0
    assert act_called is False
    assert res["state_hash"]
    assert res["thumb_b64"]
    assert any("ModuleNotFoundError" in s for s in res["error_signals"])
    assert len(res["interactive_elements"]) == 2
    assert len(diag_events) == 1
    assert diag_events[0]["read_only"] is True
    assert "image_b64" not in diag_events[0]
    await bus.shutdown()


@pytest.mark.asyncio
async def test_capture_diagnostic_preview_respects_kill_switch_and_handles_errors() -> None:
    agent = ComputerUseAgent(post_act_delay_s=0.0)
    called = False

    async def _boom(_step: int, _hwnd: int | None) -> dict[str, Any]:
        nonlocal called
        called = True
        raise RuntimeError("screen capture locked")

    abort_active_gui()
    try:
        aborted = await agent.capture_diagnostic_preview("Diagnose", observe_fn=_boom)
        assert aborted["ok"] is False
        assert aborted["status"] == "aborted"
        assert aborted["read_only"] is True
        assert aborted["actions_executed"] == 0
        assert called is False
    finally:
        reset_gui_abort()

    degraded = await agent.capture_diagnostic_preview("Diagnose", observe_fn=_boom)
    assert degraded["ok"] is False
    assert degraded["status"] == "capture_unavailable"
    assert degraded["read_only"] is True
    assert degraded["mutating"] is False
    assert degraded["actions_executed"] == 0
    assert "RuntimeError" in degraded["error"]


@pytest.mark.asyncio
async def test_synapse_below_threshold_skips_capture() -> None:
    reset_gui_abort()
    synapse = DebugSpiralComputerUseSynapse()
    history = _make_spiral_history(2, now=200.0)
    observed = False

    async def _fake_observe(_step: int, _hwnd: int | None) -> dict[str, Any]:
        nonlocal observed
        observed = True
        return {}

    res = await synapse.handle_debug_spiral(history, now=200.0, min_alternations=10, observe_fn=_fake_observe)
    assert res["ok"] is True
    assert res["triggered"] is False
    assert res["recovery_plan"] is None
    assert res["read_only"] is True
    assert res["mutating"] is False
    assert res["actions_executed"] == 0
    assert observed is False


@pytest.mark.asyncio
async def test_synapse_produces_input_dependent_plan_and_filters_destructive_controls() -> None:
    reset_gui_abort()
    synapse = DebugSpiralComputerUseSynapse()

    history_a = _make_spiral_history(
        5, now=200.0, dev_title="payments.py - VS Code", browser_title="TypeError noneType - MDN"
    )
    history_b = _make_spiral_history(
        5, now=200.0, dev_title="router.ts - Cursor", browser_title="HTTP 502 Nginx - Docs"
    )

    async def _obs_a(_step: int, hwnd: int | None) -> dict[str, Any]:
        return {
            "hwnd": hwnd or 1042,
            "process": "Code.exe",
            "title": "payments.py - VS Code",
            "image_b64": _tiny_jpeg_b64((10, 10, 30)),
            "ocr_text": "TypeError: unsupported operand type(s) for +",
            "elements": [
                {"som_id": 10, "name": "Format Disk", "control_type": "Button"},
                {"som_id": 11, "name": "Delete All Logs", "control_type": "Button"},
                {"som_id": 12, "name": "Problems", "control_type": "TabItem"},
            ],
        }

    async def _obs_b(_step: int, hwnd: int | None) -> dict[str, Any]:
        return {
            "hwnd": hwnd or 2042,
            "process": "cursor.exe",
            "title": "router.ts - Cursor",
            "image_b64": _tiny_jpeg_b64((30, 10, 10)),
            "ocr_text": "HTTP 502 Bad Gateway",
            "elements": [
                {"som_id": 21, "name": "Retry", "control_type": "Button"},
            ],
        }

    res_a = await synapse.handle_debug_spiral(history_a, now=200.0, min_alternations=8, observe_fn=_obs_a)
    res_b = await synapse.handle_debug_spiral(history_b, now=200.0, min_alternations=8, observe_fn=_obs_b)

    for res in (res_a, res_b):
        assert res["ok"] is True
        assert res["triggered"] is True
        assert res["read_only"] is True
        assert res["mutating"] is False
        assert res["actions_executed"] == 0

    plan_a = res_a["recovery_plan"]
    plan_b = res_b["recovery_plan"]
    assert plan_a["steps"] != plan_b["steps"]
    assert "TypeError" in plan_a["steps"][0]["preview_target"]
    assert "HTTP 502" in plan_b["steps"][0]["preview_target"]

    safe_names_a = [c["name"] for c in plan_a["safe_controls"]]
    assert "Problems" in safe_names_a
    assert "Format Disk" not in safe_names_a
    assert "Delete All Logs" not in safe_names_a
    assert "som#12" in plan_a["steps"][1]["preview_target"]
    assert "som#21" in plan_b["steps"][1]["preview_target"]
    assert synapse.stats()["total_triggers"] == 2
    assert synapse.stats()["total_captures_ok"] == 2


def test_build_step_previewed_recovery_plan_sparse_context_minimum_steps() -> None:
    plan = build_step_previewed_recovery_plan(
        alternations=14,
        window_s=120.0,
        severity="elevated",
        dev_contexts=[],
        browser_contexts=[],
        error_signals=[],
        interactive_elements=[],
        focus_keywords=[],
        capture_status="capture_unavailable",
    )
    assert plan["read_only"] is True
    assert plan["step_count"] >= 2
    assert len(plan["steps"]) == plan["step_count"]


@pytest.mark.asyncio
async def test_debug_spiral_rule_invokes_bridge_hook_and_degrades_gracefully() -> None:
    reset_gui_abort()
    now = [100.0]
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState(clock=lambda: now[0])
    state.attach(bus)

    spiral_events: list[Event] = []
    synapse_events: list[Event] = []
    surfaced_events: list[Event] = []
    bus.subscribe("sense.work.debug_spiral", lambda ev: spiral_events.append(ev))
    bus.subscribe("synapse.debug_spiral_computer_use.recovery_ready", lambda ev: synapse_events.append(ev))
    bus.subscribe("copilot.recovery_plan.surfaced", lambda ev: surfaced_events.append(ev))

    async def _fake_observe(_step: int, hwnd: int | None) -> dict[str, Any]:
        return {
            "hwnd": hwnd or 777,
            "process": "Code.exe",
            "title": "solver.py - VS Code",
            "image_b64": _tiny_jpeg_b64((20, 40, 20)),
            "ocr_text": "AssertionError: expected 200 got 404",
            "elements": [{"som_id": 7, "name": "Output", "control_type": "TabItem"}],
        }

    rule = DebugSpiralRule(clock=lambda: now[0], observe_fn=_fake_observe)
    await rule.start(_make_ctx(bus, config={"window_s": 120.0, "min_alternations": 6, "cooldown_s": 600.0}, state=state))
    bus.subscribe("sense.window.changed", rule.on_event)
    bus.subscribe("computer_use.diagnostic_capture", rule.on_event)
    bus.subscribe("synapse.debug_spiral_computer_use.recovery_ready", rule.on_event)

    try:
        seq = [
            ("Code.exe", "solver.py"),
            ("chrome.exe", "FastAPI 404 docs"),
            ("windowsterminal.exe", "pytest"),
            ("msedge.exe", "StackOverflow 404"),
            ("Code.exe", "solver.py"),
            ("chrome.exe", "MDN Fetch"),
            ("Code.exe", "solver.py"),
        ]
        for proc, title in seq:
            now[0] += 4.0
            await bus.publish(Event(topic="sense.window.changed", payload={"process": proc, "title": title, "hwnd": 777}))
        await bus.drain()

        assert len(spiral_events) == 1
        assert len(synapse_events) == 1
        assert len(surfaced_events) == 1
        assert surfaced_events[0].payload["steps_preview"]
        assert state.has_fact("copilot.last_diagnostic_capture")
        assert state.has_fact("copilot.recovery_preview_ready")
        suggested = state.get_fact("copilot.suggested_actions")
        assert any(a.get("id") == "preview_recovery" for a in suggested)
        payload = spiral_events[0].payload
        assert payload["diagnostic_capture_status"] == "captured"
        assert payload["recovery_plan"]["read_only"] is True
        assert state.has_fact("copilot.debug_spiral_recovery")
        rec = state.get_fact("copilot.debug_spiral_recovery")
        assert rec["actions_executed"] == 0
        assert any("AssertionError" in s["preview_target"] for s in rec["recovery_plan"]["steps"])

        # Cooldown suppresses repeat trigger
        now[0] += 4.0
        await bus.publish(Event(topic="sense.window.changed", payload={"process": "chrome.exe", "title": "Another tab"}))
        await bus.drain()
        assert len(spiral_events) == 1
    finally:
        await rule.stop()
        state.detach()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_computer_use_agent_trigger_debug_spiral_recovery_delegates() -> None:
    reset_gui_abort()
    history = _make_spiral_history(5, now=200.0)
    agent = ComputerUseAgent(post_act_delay_s=0.0)

    async def _fake_observe(_step: int, hwnd: int | None) -> dict[str, Any]:
        return {
            "hwnd": hwnd or 900,
            "process": "Code.exe",
            "title": "engine.py - VS Code",
            "image_b64": _tiny_jpeg_b64((18, 22, 36)),
            "ocr_text": "ValueError: invalid state",
            "elements": [{"som_id": 3, "name": "Problems", "control_type": "TabItem"}],
        }

    res = await agent.trigger_debug_spiral_recovery(
        history, now=200.0, min_alternations=6, observe_fn=_fake_observe
    )
    assert res["ok"] is True
    assert res["triggered"] is True
    assert res["read_only"] is True
    assert res["mutating"] is False
    assert res["actions_executed"] == 0
    assert any("ValueError" in s["preview_target"] for s in res["recovery_plan"]["steps"])


@pytest.mark.asyncio
async def test_trigger_debug_spiral_recovery_degrades_on_observe_failure() -> None:
    reset_gui_abort()
    history = _make_spiral_history(5, now=200.0)

    async def _failing_observe(_step: int, _hwnd: int | None) -> dict[str, Any]:
        raise OSError("desktop unavailable")

    res = await trigger_debug_spiral_recovery(
        history, now=200.0, min_alternations=6, observe_fn=_failing_observe
    )
    assert res["ok"] is True
    assert res["triggered"] is True
    assert res["read_only"] is True
    assert res["mutating"] is False
    assert res["actions_executed"] == 0
    assert res["diagnostic_capture"]["status"] == "capture_unavailable"
    assert res["recovery_plan"]["step_count"] >= 2
