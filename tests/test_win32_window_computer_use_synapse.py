from __future__ import annotations

import asyncio
from typing import Any

import pytest

from core.bus import EventBus
from core.computer_use import ComputerUseAgent
from core.synapses.win32_window_computer_use_synapse import (
    FullscreenActionGuardResult,
    Win32WindowComputerUseSynapse,
)
from core.tools.gui_tools import reset_gui_abort
from plugins.senses._win32 import (
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_BUSY,
    QUNS_PRESENTATION_MODE,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
)
from plugins.senses.win32_window import FullscreenSnapshot


def _make_snapshot(
    *,
    quns_state: int = QUNS_ACCEPTS_NOTIFICATIONS,
    hwnd: int = 1001,
    pid: int = 4242,
    own_pid: int = 9999,
    process: str = "notepad.exe",
    title: str = "Notes",
    class_name: str = "Notepad",
    is_visible_uncloaked: bool = True,
    is_shell_or_desktop: bool = False,
    is_maximized_with_chrome: bool = False,
    window_rect: Rect | None = None,
    monitor_rect: Rect | None = None,
    monitor_is_primary: bool = True,
) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=7,
        process=process,
        title=title,
        class_name=class_name,
        is_visible_uncloaked=is_visible_uncloaked,
        is_shell_or_desktop=is_shell_or_desktop,
        is_maximized_with_chrome=is_maximized_with_chrome,
        window_rect=window_rect if window_rect is not None else Rect(100, 100, 900, 700),
        monitor_rect=monitor_rect if monitor_rect is not None else Rect(0, 0, 1920, 1080),
        monitor_is_primary=monitor_is_primary,
        own_pid=own_pid,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quns_state", "expected_reason"),
    [
        (QUNS_RUNNING_D3D_FULL_SCREEN, "quns_d3d"),
        (QUNS_PRESENTATION_MODE, "quns_presentation"),
        (QUNS_BUSY, "quns_busy"),
    ],
)
async def test_fullscreen_states_block_desktop_actions_and_emit_event(
    quns_state: int, expected_reason: str
) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[dict[str, Any]] = []
    bus.subscribe(
        "synapse.win32_window_computer_use.fullscreen_guard",
        lambda ev: events.append(dict(ev.payload)),
    )

    snap = _make_snapshot(
        quns_state=quns_state,
        hwnd=5555,
        process="game.exe",
        title="Full Game",
        window_rect=Rect(0, 0, 1920, 1080),
    )
    synapse = Win32WindowComputerUseSynapse(snapshot_provider=lambda _own_pid: snap)

    for action in ("click", "type", "hotkey"):
        res = synapse.evaluate_fullscreen_before_action(
            {"action": action, "x": 400, "y": 300},
            {"hwnd": 1234},
            bus=bus,
        )
        assert isinstance(res, FullscreenActionGuardResult)
        assert res.allowed is False
        assert res.policy == "block_fullscreen"
        assert res.is_fullscreen is True
        assert res.decision_reason == expected_reason
        assert res.target_matches_foreground is False
        assert "game.exe" in res.rescue_hint
        assert "target_hwnd=1234" in res.rescue_hint

    await bus.drain()
    stats = synapse.stats()
    assert stats["total_evaluations"] == 3
    assert stats["total_blocked"] == 3
    assert stats["total_allowed"] == 0
    assert stats["total_fullscreen_detected"] == 3
    assert len(events) == 3
    assert all(e["policy"] == "block_fullscreen" for e in events)
    await bus.shutdown()


def test_borderless_bounds_policy_and_explicit_override() -> None:
    borderless = _make_snapshot(
        quns_state=QUNS_ACCEPTS_NOTIFICATIONS,
        hwnd=2020,
        process="editor.exe",
        title="Zen Editor",
        window_rect=Rect(0, 0, 1920, 1080),
        monitor_rect=Rect(0, 0, 1920, 1080),
    )

    strict = Win32WindowComputerUseSynapse(snapshot_provider=lambda _own_pid: borderless)
    blocked = strict.evaluate_fullscreen_before_action({"action": "click", "x": 50, "y": 50}, {"hwnd": 2020})
    assert blocked.allowed is False
    assert blocked.decision_reason == "bounds"
    assert blocked.policy == "block_fullscreen"

    overridden = strict.evaluate_fullscreen_before_action(
        {"action": "click", "x": 50, "y": 50, "allow_fullscreen": True},
        {"hwnd": 2020},
    )
    assert overridden.allowed is True
    assert overridden.policy == "allow_override"
    assert overridden.is_fullscreen is True

    same_win_ok = Win32WindowComputerUseSynapse(
        snapshot_provider=lambda _own_pid: borderless,
        allow_same_window_fullscreen=True,
    )
    allowed_same = same_win_ok.evaluate_fullscreen_before_action({"action": "click"}, {"hwnd": 2020})
    assert allowed_same.allowed is True
    assert allowed_same.policy == "allow_same_window_borderless"

    diff_win = same_win_ok.evaluate_fullscreen_before_action({"action": "click"}, {"hwnd": 9999})
    assert diff_win.allowed is False
    assert diff_win.policy == "block_fullscreen"


def test_normal_coords_passthrough_and_browser_rpc_policies() -> None:
    normal = _make_snapshot(hwnd=1001, window_rect=Rect(100, 100, 900, 700))
    synapse = Win32WindowComputerUseSynapse(snapshot_provider=lambda _own_pid: normal)

    inside = synapse.evaluate_fullscreen_before_action({"action": "click", "x": 200, "y": 200}, {"hwnd": 1001})
    assert inside.allowed is True
    assert inside.policy == "allow"
    assert inside.coords_in_foreground_window is True
    assert inside.rescue_hint == ""

    outside = synapse.evaluate_fullscreen_before_action({"action": "click", "x": 1500, "y": 900}, {"hwnd": 1001})
    assert outside.allowed is True
    assert outside.policy == "allow"
    assert outside.coords_in_foreground_window is False
    assert "outside foreground window" in outside.rescue_hint

    fs_snap = _make_snapshot(quns_state=QUNS_RUNNING_D3D_FULL_SCREEN, process="movie.exe")
    fs_synapse = Win32WindowComputerUseSynapse(snapshot_provider=lambda _own_pid: fs_snap)

    for action in ("wait", "done"):
        res = fs_synapse.evaluate_fullscreen_before_action({"action": action})
        assert res.allowed is True
        assert res.policy == "passthrough"

    br = fs_synapse.evaluate_fullscreen_before_action({"action": "browser_click"})
    assert br.allowed is True
    assert br.policy == "browser_rpc"
    assert "browser RPC" in br.rescue_hint


def test_snapshot_provider_error_degrades_gracefully() -> None:
    def _boom(_own_pid: int) -> FullscreenSnapshot:
        raise RuntimeError("win32 offline")

    synapse = Win32WindowComputerUseSynapse(snapshot_provider=_boom)
    res = synapse.evaluate_fullscreen_before_action({"action": "click"})
    assert res.allowed is True
    assert res.policy == "snapshot_unavailable"
    assert res.decision_reason == "snapshot_unavailable"
    assert res.is_fullscreen is False
    assert synapse.stats()["total_snapshot_errors"] == 1


@pytest.mark.asyncio
async def test_agent_execute_invokes_synapse_before_act_and_respects_attach() -> None:
    state = {"fullscreen": True}
    call_order: list[str] = []

    def _provider(_own_pid: int) -> FullscreenSnapshot:
        call_order.append("snapshot")
        return _make_snapshot(
            quns_state=QUNS_RUNNING_D3D_FULL_SCREEN if state["fullscreen"] else QUNS_ACCEPTS_NOTIFICATIONS,
            hwnd=3001,
            process="game.exe" if state["fullscreen"] else "code.exe",
        )

    synapse = Win32WindowComputerUseSynapse(snapshot_provider=_provider)
    agent = ComputerUseAgent(post_act_delay_s=0.0)
    assert synapse.attach_to_agent(agent) is agent

    async def _act(_plan: dict[str, Any], _obs: dict[str, Any]) -> dict[str, Any]:
        call_order.append("act")
        return {"ok": True, "action": "click"}

    blocked = await agent.execute({"action": "click", "x": 100, "y": 100}, {"hwnd": 3001}, act_fn=_act)
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert blocked["method"] == "fullscreen_guard"
    assert call_order == ["snapshot"]

    state["fullscreen"] = False
    allowed = await agent.execute({"action": "click", "x": 200, "y": 200}, {"hwnd": 3001}, act_fn=_act)
    assert allowed["ok"] is True
    assert allowed["fullscreen_guard"]["policy"] == "allow"
    assert call_order == ["snapshot", "snapshot", "act"]


@pytest.mark.asyncio
async def test_run_task_propagates_fullscreen_rescue_hint_to_next_step() -> None:
    reset_gui_abort()
    state = {"fullscreen": True, "changed": False}
    seen_hints: list[str | None] = []
    seen_payloads: list[dict[str, Any]] = []
    seen_obs: list[dict[str, Any]] = []

    def _provider(_own_pid: int) -> FullscreenSnapshot:
        return _make_snapshot(
            quns_state=QUNS_PRESENTATION_MODE if state["fullscreen"] else QUNS_ACCEPTS_NOTIFICATIONS,
            hwnd=4001,
            process="deck.exe" if state["fullscreen"] else "app.exe",
        )

    synapse = Win32WindowComputerUseSynapse(snapshot_provider=_provider)
    agent = ComputerUseAgent(post_act_delay_s=0.0, fullscreen_synapse=synapse)

    async def _observe(step: int, hwnd: int | None) -> dict[str, Any]:
        return {
            "step": step,
            "hwnd": hwnd or 4001,
            "title": "App",
            "elements": [],
            "ocr_text": "Done" if state["changed"] else "Ready",
            "state_hash": "after" if state["changed"] else "before",
        }

    async def _act(_plan: dict[str, Any], _obs: dict[str, Any]) -> dict[str, Any]:
        state["changed"] = True
        return {"ok": True}

    class _Planner:
        def __init__(self) -> None:
            self.calls = 0

        async def plan_step(self, payload: dict[str, Any], obs: dict[str, Any]) -> dict[str, Any]:
            self.calls += 1
            seen_hints.append(payload.get("recovery_hint"))
            seen_payloads.append(dict(payload))
            seen_obs.append(dict(obs))
            if self.calls == 1:
                return {"thought": "Click button", "action": "click", "target": "OK", "done": False}
            if self.calls == 2:
                state["fullscreen"] = False
                return {"thought": "Retry after exit", "action": "click", "target": "OK", "done": False}
            return {"thought": "Completed", "action": "done", "done": True, "summary": "Finished after fullscreen exit."}

    res = await agent.run_task(
        "Click OK safely",
        max_steps=4,
        brain=_Planner(),
        observe_fn=_observe,
        act_fn=_act,
    )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert seen_hints[0] is None
    assert seen_hints[1] and "Blocked 'click' while fullscreen is active" in seen_hints[1]
    assert "Blocked 'click' while fullscreen is active" in seen_obs[1]["rescue_hint"]
    assert seen_obs[1]["fullscreen_guard"]["policy"] == "block_fullscreen"
    assert seen_obs[1]["fullscreen_guard"]["is_fullscreen"] is True
    assert seen_payloads[1]["rescue_hint"] == seen_obs[1]["rescue_hint"]
    assert seen_payloads[1]["fullscreen_guard"]["policy"] == "block_fullscreen"
    assert seen_payloads[1]["recent_steps"][-1]["blocked"] is True
    assert res["steps"][0]["ok"] is False
    assert res["steps"][0]["blocked"] is True
    assert res["steps"][0]["fullscreen_guard"]["policy"] == "block_fullscreen"
    assert res["steps"][1]["ok"] is True
    assert res["steps"][1]["fullscreen_guard"]["policy"] == "allow"
