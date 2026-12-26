"""Deterministic unit tests for Win32 Window -> Steward SoM rescue synapse."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.steward import StewardEngine, format_ronova_undo_dialog, register_steward_tools, resolve_ronova_drama_tier
from core.tools.registry import ToolContext, ToolRegistry
from core.synapses import win32_window_steward_synapse
from core.synapses.win32_window_steward_synapse import (
    Win32WindowStewardSynapse,
    attach_som_rescue_hooks,
    select_som_rescue_targets,
)
from core.vision_som import UIAElement
from plugins.senses._win32 import (
    QUNS_ACCEPTS_NOTIFICATIONS,
    QUNS_RUNNING_D3D_FULL_SCREEN,
    Rect,
)
from plugins.senses.win32_window import FullscreenSnapshot


def _make_snapshot(
    *,
    quns_state: int = QUNS_ACCEPTS_NOTIFICATIONS,
    hwnd: int = 1001,
    pid: int = 4242,
    process: str = "app.exe",
    title: str = "Build Error Dialog",
    window_rect: Rect | None = Rect(100, 100, 700, 500),
    monitor_rect: Rect | None = Rect(0, 0, 1920, 1080),
    own_pid: int = 9999,
) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=12,
        process=process,
        title=title,
        class_name="#32770",
        is_visible_uncloaked=True,
        is_shell_or_desktop=False,
        is_maximized_with_chrome=False,
        window_rect=window_rect,
        monitor_rect=monitor_rect,
        monitor_is_primary=True,
        own_pid=own_pid,
    )


def _sample_elements(hwnd: int = 1001) -> list[UIAElement]:
    return [
        UIAElement(
            som_id=1,
            name="Format Disk",
            control_type="Button",
            automation_id="btn_format",
            x=150,
            y=400,
            width=120,
            height=36,
            hwnd=hwnd,
        ),
        UIAElement(
            som_id=2,
            name="Cancel",
            control_type="Button",
            automation_id="btn_cancel",
            x=420,
            y=400,
            width=90,
            height=36,
            hwnd=hwnd,
        ),
        UIAElement(
            som_id=3,
            name="Retry",
            control_type="Button",
            automation_id="btn_retry",
            x=520,
            y=400,
            width=100,
            height=36,
            hwnd=hwnd,
            focused=True,
        ),
        UIAElement(
            som_id=4,
            name="Reload Elsewhere",
            control_type="Button",
            automation_id="btn_outside",
            x=1500,
            y=900,
            width=120,
            height=36,
            hwnd=hwnd,
        ),
    ]


def test_select_som_rescue_targets_ranks_and_filters_destructive() -> None:
    snap = _make_snapshot()
    targets = select_som_rescue_targets(
        _sample_elements(hwnd=snap.hwnd),
        snapshot=snap,
        diagnosis="Connection dropped; retry the build request.",
        window_title=snap.title,
    )
    names = [t.name for t in targets]
    assert "Format Disk" not in names
    assert targets[0].name == "Retry"
    assert targets[0].som_id == 3
    assert targets[0].center_x == 570
    assert targets[0].center_y == 418
    assert targets[0].score > targets[1].score
    # In-window Cancel beats out-of-window Reload Elsewhere
    assert names.index("Cancel") < names.index("Reload Elsewhere")


def test_fullscreen_guard_suppresses_collection_and_execution() -> None:
    fs_snap = _make_snapshot(
        quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
        window_rect=Rect(0, 0, 1920, 1080),
    )
    clicks: list[tuple[int, int, str]] = []

    async def _fake_uia(**_kwargs: Any) -> list[UIAElement]:
        return _sample_elements(hwnd=fs_snap.hwnd)

    synapse = Win32WindowStewardSynapse(
        snapshot_provider=lambda _own_pid, hwnd=None: fs_snap,
        uia_enumerator=_fake_uia,
        click_executor=lambda x, y, act: (clicks.append((x, y, act)) or (True, "ok")),
        drama_tier_resolver=resolve_ronova_drama_tier,
        undo_dialog_formatter=format_ronova_undo_dialog,
    )

    ctx = asyncio.run(
        synapse.collect_som_rescue_context(
            target_hwnd=fs_snap.hwnd,
            diagnosis="error dialog",
        )
    )
    assert ctx["grounded"] is False
    assert ctx["suppressed"] is True
    assert ctx["reason"] == "fullscreen_guard:quns_d3d"
    assert ctx["one_click_action"] is None
    assert ctx["drama_tier"] in ("surgical", "imperious", "final_verdict")
    assert "Ronova" in ctx["undo_dialog"]

    exec_res = asyncio.run(
        synapse.execute_rescue_target(
            {"one_click_action": {"action": "click", "som_id": 3, "x": 570, "y": 418, "hwnd": fs_snap.hwnd, "label": "Retry"}},
            snapshot=fs_snap,
        )
    )
    assert exec_res["ok"] is False
    assert exec_res["clicked"] is False
    assert exec_res["error"] == "fullscreen_guard:quns_d3d"
    assert clicks == []


def test_steward_debug_spiral_and_one_click_approval_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = _make_snapshot()
    clicks: list[tuple[int, int, str]] = []

    async def _fake_uia(**_kwargs: Any) -> list[UIAElement]:
        return _sample_elements(hwnd=snap.hwnd)

    def _fake_click(x: int, y: int, act: str) -> tuple[bool, str]:
        clicks.append((x, y, act))
        return True, f"mock_click:{x},{y}"

    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
        visual_struggle_enabled=True,
        visual_cooldown_s=30.0,
        clock=lambda: 1000.0,
    )
    attach_som_rescue_hooks(
        steward,
        snapshot_provider=lambda _own_pid, hwnd=None: snap,
        uia_enumerator=_fake_uia,
        click_executor=_fake_click,
    )

    async def _fake_capture(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "privacy_blocked": False,
            "window_title": snap.title,
            "process": snap.process,
            "image_b64": "ZmFrZV9pbWFnZQ==",
            "ocr_text": "",
            "error_context": {"has_error": False},
        }

    async def _fake_llm(_prompt: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "text": "Modal connection error dialog is blocking progress. Click Retry to recover.",
            "model": "mock-vl",
        }

    monkeypatch.setattr("core.vision.capture_error_screen_context", _fake_capture)
    monkeypatch.setattr(steward, "_call_subconscious_llm", _fake_llm)
    monkeypatch.setattr(steward, "_bridge_diagnostic_miniapp", lambda **_kwargs: None)

    diag_res = asyncio.run(steward.on_debug_spiral_event({"workspace_path": str(tmp_path), "target_hwnd": snap.hwnd}))
    assert diag_res["ok"] is True
    prop = diag_res["proposal"]
    som_prop = diag_res["som_proposal"]
    assert som_prop is not None
    assert som_prop["kind"] == "som_desktop_rescue"
    som_rescue = prop["payload"]["som_rescue"]
    assert som_rescue["grounded"] is True
    assert som_rescue["primary_target"]["som_id"] == 3
    assert som_rescue["one_click_action"]["label"] == "Retry"
    assert "Ronova" in som_rescue["undo_dialog"]

    # Approve staged som_desktop_rescue proposal -> executes 1-click grounded SoM rescue
    app_res = asyncio.run(steward.approve_proposal(som_prop["id"]))
    assert app_res["ok"] is True
    assert app_res["result"]["clicked"] is True
    assert app_res["result"]["som_id"] == 3
    assert clicks == [(570, 418, "click")]
    assert steward._stats["som_rescues_executed"] == 1
    assert any(item.get("kind") == "som_desktop_rescue" for item in steward._ledger)


def test_steward_act_tool_stages_and_approves_som_desktop_rescue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snap = _make_snapshot()
    clicks: list[tuple[int, int, str]] = []
    diag_calls: list[dict[str, Any]] = []

    async def _fake_uia(**_kwargs: Any) -> list[UIAElement]:
        return _sample_elements(hwnd=snap.hwnd)

    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
    )
    attach_som_rescue_hooks(
        steward,
        snapshot_provider=lambda _own_pid, hwnd=None: snap,
        uia_enumerator=_fake_uia,
        click_executor=lambda x, y, act: (clicks.append((x, y, act)) or (True, f"clicked:{x},{y}")),
    )
    monkeypatch.setattr(steward, "_bridge_diagnostic_miniapp", lambda **kw: (diag_calls.append(kw) or {"url": "/api/apps/diag_som"}))

    reg = ToolRegistry()
    register_steward_tools(reg, steward)
    spec = reg.get("steward_act")
    assert spec is not None
    assert "som_desktop_rescue" in spec.parameters["properties"]["action"]["enum"]
    ctx = ToolContext()

    import json

    stage_res = asyncio.run(spec.handler({"action": "som_desktop_rescue", "target_hwnd": snap.hwnd, "diagnosis": "Click Retry"}, ctx))
    assert stage_res.ok is True
    payload = json.loads(stage_res.output)
    prop = payload["proposal"]
    assert prop["kind"] == "som_desktop_rescue"
    assert diag_calls and diag_calls[0]["friction_kind"] == "som_desktop_rescue"
    assert diag_calls[0]["proposal"]["id"] == prop["id"]

    approve_res = asyncio.run(spec.handler({"action": "approve", "id": prop["id"]}, ctx))
    assert approve_res.ok is True
    assert clicks == [(570, 418, "click")]
    assert steward._stats["som_rescues_executed"] == 1


def test_propose_som_desktop_rescue_respects_fullscreen_decision(tmp_path: Path) -> None:
    fs_snap = _make_snapshot(quns_state=QUNS_RUNNING_D3D_FULL_SCREEN, window_rect=Rect(0, 0, 1920, 1080))
    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
    )
    attach_som_rescue_hooks(steward, snapshot_provider=lambda _own_pid, hwnd=None: fs_snap)
    res = asyncio.run(steward.propose_som_desktop_rescue(target_hwnd=fs_snap.hwnd, diagnosis="error"))
    assert res["ok"] is True
    assert res["grounded"] is False
    assert res["suppressed"] is True
    assert res["reason"] == "fullscreen_guard:quns_d3d"
    assert res["proposal"] is None
    assert steward._proposals == []


def test_visual_diagnosis_without_som_rescue_stays_acknowledged(tmp_path: Path) -> None:
    steward = StewardEngine(
        state_path=tmp_path / "steward_state.json",
        quarantine_dir=tmp_path / "quarantine",
    )
    prop, _ = steward._stage_proposal(
        kind="visual_diagnosis",
        dedupe_key="vis:legacy",
        title="Legacy Visual Diagnosis",
        summary="No SoM target attached.",
        payload={"diagnosis": "Check logs"},
    )
    res = asyncio.run(steward.approve_proposal(prop["id"]))
    assert res["ok"] is True
    assert res["result"] == {"ok": True, "acknowledged": True, "kind": "visual_diagnosis"}
    # Ensure reusing default hook returns the existing instance
    s1 = win32_window_steward_synapse.attach_som_rescue_hooks(steward)
    s2 = win32_window_steward_synapse.attach_som_rescue_hooks(steward)
    assert s1 is s2
    assert isinstance(s1.stats(), dict)
