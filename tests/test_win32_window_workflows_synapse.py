from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event
from core.synapses import win32_window_workflows_synapse as ww_synapse
from core.workflows import WorkflowEngine, WorkflowNode
from plugins.senses import win32_window
from plugins.senses._win32 import QUNS_NOT_PRESENT, QUNS_RUNNING_D3D_FULL_SCREEN, Rect
from plugins.senses.win32_window import FullscreenSnapshot


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_snapshot(
    *,
    hwnd: int = 101,
    pid: int = 4200,
    process: str = "eldenring.exe",
    title: str = "ELDEN RING",
    class_name: str = "GameWindow",
    quns_state: int = QUNS_NOT_PRESENT,
    is_visible_uncloaked: bool = True,
    is_shell_or_desktop: bool = False,
    is_maximized_with_chrome: bool = False,
    window_rect: Rect | None = None,
    monitor_rect: Rect | None = None,
    monitor_is_primary: bool = True,
    own_pid: int = 9999,
) -> FullscreenSnapshot:
    return FullscreenSnapshot(
        quns_state=quns_state,
        hwnd=hwnd,
        pid=pid,
        tid=pid + 1,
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


def _make_engine(tmp_path: Path, bus: _FakeBus, prompts: list[str] | None = None) -> WorkflowEngine:
    async def _prompt_runner(prompt: str, _cfg: dict[str, Any]) -> str:
        if prompts is not None:
            prompts.append(prompt)
        return f"ACK:{prompt}"

    return WorkflowEngine(
        workflows_path=tmp_path / "workflows.json",
        runs_path=tmp_path / "workflow_runs.json",
        bus=bus,
        prompt_runner=_prompt_runner,
    )


@pytest.mark.asyncio
async def test_fullscreen_snapshot_triggers_registered_workflow_node(tmp_path: Path) -> None:
    bus = _FakeBus()
    prompts: list[str] = []
    engine = _make_engine(tmp_path, bus, prompts)
    try:
        engine.register_window_trigger(
            trigger_id="fs_game_guard",
            event_kind="fullscreen_enter",
            process_pattern="eldenring",
            node=WorkflowNode(
                id="notify_fs",
                label="Notify Fullscreen",
                kind="prompt",
                config={"prompt": "Detected {trigger}: {{input}}"},
            ),
            cooldown_s=0.0,
        )

        # Bind current running event loop via live synapse hook.
        syn = engine._win32_window_synapse
        assert syn is not None
        syn.bind_loop(asyncio.get_running_loop())

        snap = _make_snapshot(
            quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
            process="eldenring.exe",
            title="ELDEN RING",
        )
        res = await syn.aprocess_snapshot(snap)
        assert res["ok"] is True
        assert res["transition"] == "fullscreen_enter"
        assert res["matched"] == 1
        assert len(prompts) == 1
        assert "eldenring.exe" in prompts[0]
        assert "quns_d3d" in prompts[0]

        topics = [ev.topic for ev in bus.events]
        assert "workflow.run.finished" in topics
        assert "synapse.win32_window_workflows.triggered" in topics
        assert len(engine.list_runs(limit=10)) == 1
    finally:
        engine.detach_window_snapshot_hook()


@pytest.mark.asyncio
async def test_notify_snapshot_hooks_dispatches_end_to_end(tmp_path: Path) -> None:
    bus = _FakeBus()
    engine = _make_engine(tmp_path, bus)
    try:
        engine.register_window_trigger(
            trigger_id="fs_live_hook",
            event_kind="fullscreen_enter",
            input_template="{process}|{title}|{fullscreen_reason}",
            node={
                "id": "notify_live",
                "label": "Live Notify",
                "kind": "notify",
                "config": {"title": "Fullscreen", "message": "{{input}}"},
            },
            cooldown_s=0.0,
        )
        engine._win32_window_synapse.bind_loop(asyncio.get_running_loop())

        snap = _make_snapshot(
            process="vlc.exe",
            title="Concert - VLC",
            window_rect=Rect(0, 0, 1920, 1080),
            monitor_rect=Rect(0, 0, 1920, 1080),
        )
        win32_window._notify_snapshot_hooks(snap)

        # Yield to allow the scheduled asyncio task to finish cleanly.
        pending = list(engine._win32_window_synapse._pending_tasks)
        assert len(pending) == 1
        await asyncio.gather(*pending)

        notify_events = [ev for ev in bus.events if ev.topic == "workflow.notify"]
        assert len(notify_events) == 1
        assert notify_events[0].payload["message"] == "vlc.exe|Concert - VLC|bounds"
    finally:
        engine.detach_window_snapshot_hook()


@pytest.mark.asyncio
async def test_transition_edges_enter_active_exit(tmp_path: Path) -> None:
    bus = _FakeBus()
    prompts: list[str] = []
    engine = _make_engine(tmp_path, bus, prompts)
    try:
        engine.register_window_trigger(
            trigger_id="on_enter",
            event_kind="fullscreen_enter",
            node=WorkflowNode(id="n1", label="Enter", kind="prompt", config={"prompt": "ENTER:{{input}}"}),
            cooldown_s=0.0,
        )
        engine.register_window_trigger(
            trigger_id="on_exit",
            event_kind="fullscreen_exit",
            node=WorkflowNode(id="n2", label="Exit", kind="prompt", config={"prompt": "EXIT:{{input}}"}),
            cooldown_s=0.0,
        )
        syn = engine._win32_window_synapse

        fs_snap = _make_snapshot(quns_state=QUNS_RUNNING_D3D_FULL_SCREEN, process="game.exe")
        r1 = await syn.aprocess_snapshot(fs_snap)
        r2 = await syn.aprocess_snapshot(fs_snap)
        assert r1["transition"] == "fullscreen_enter"
        assert r1["matched"] == 1
        assert r2["transition"] == "fullscreen_active"
        assert r2["matched"] == 0

        # Exiting fullscreen to the desktop/shell must still emit fullscreen_exit.
        shell_snap = _make_snapshot(
            hwnd=202,
            pid=100,
            process="explorer.exe",
            title="",
            class_name="Progman",
            is_shell_or_desktop=True,
        )
        r3 = await syn.aprocess_snapshot(shell_snap)
        assert r3["transition"] == "fullscreen_exit"
        assert r3["matched"] == 1
        assert len(prompts) == 2
        assert prompts[0].startswith("ENTER:")
        assert prompts[1].startswith("EXIT:")
    finally:
        engine.detach_window_snapshot_hook()


@pytest.mark.asyncio
async def test_patterns_primary_monitor_and_cooldown(tmp_path: Path) -> None:
    bus = _FakeBus()
    prompts: list[str] = []
    clock = _FakeClock(10.0)
    engine = _make_engine(tmp_path, bus, prompts)
    try:
        # Replace synapse with one using our deterministic clock.
        engine.detach_window_snapshot_hook()
        syn = ww_synapse.register_snapshot_hook(engine, bus=bus, clock=clock, default_cooldown_s=5.0)
        engine._win32_window_synapse = syn

        engine.register_window_trigger(
            trigger_id="ide_focus",
            event_kind="window_focus",
            process_pattern="re:code|cursor",
            title_pattern="pull request",
            primary_monitor_only=True,
            cooldown_s=5.0,
            node=WorkflowNode(id="ide", label="IDE Focus", kind="prompt", config={"prompt": "{{input}}"}),
        )

        # Secondary monitor ignored.
        sec = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=1, process="Code.exe", title="Pull Request #42", monitor_is_primary=False)
        )
        assert sec["matched"] == 0

        # Own PID ignored.
        own = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=2, pid=9999, own_pid=9999, process="Code.exe", title="Pull Request #42")
        )
        assert own["matched"] == 0

        # Matching snapshot fires.
        hit1 = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=3, process="Code.exe", title="Pull Request #42")
        )
        assert hit1["matched"] == 1

        # Second matching focus within cooldown is skipped.
        clock.advance(2.0)
        hit2 = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=4, process="Cursor.exe", title="Pull Request #43")
        )
        assert hit2["matched"] == 0
        assert hit2["cooldown_skipped"] == 1

        # After cooldown elapses, it fires again.
        clock.advance(4.0)
        hit3 = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=5, process="Cursor.exe", title="Pull Request #44")
        )
        assert hit3["matched"] == 1
        assert syn.stats()["cooldown_skipped"] == 1
        assert syn.stats()["workflows_triggered"] == 2
    finally:
        engine.detach_window_snapshot_hook()


@pytest.mark.asyncio
async def test_declarative_workflow_discovery_and_detach(tmp_path: Path) -> None:
    bus = _FakeBus()
    prompts: list[str] = []
    engine = _make_engine(tmp_path, bus, prompts)
    try:
        engine.save_workflow(
            {
                "id": "wf_vlc_fs",
                "name": "VLC Fullscreen Mode",
                "tags": ["trigger:fullscreen_enter", "trigger:process:vlc.exe"],
                "nodes": [
                    {"id": "step1", "label": "Ack", "kind": "prompt", "config": {"prompt": "VLC:{{input}}"}},
                ],
            }
        )
        engine.save_workflow(
            {
                "id": "wf_pr_focus",
                "name": "PR Focus Helper",
                "nodes": [
                    {
                        "id": "step_pr",
                        "label": "PR",
                        "kind": "prompt",
                        "config": {
                            "prompt": "PR:{{input}}",
                            "window_trigger": {
                                "event_kind": "window_focus",
                                "title_pattern": "PR Review",
                                "single_node": True,
                                "cooldown_s": 0.0,
                            },
                        },
                    }
                ],
            }
        )
        syn = engine._win32_window_synapse
        assert syn is not None

        res_fs = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=50, process="vlc.exe", quns_state=QUNS_RUNNING_D3D_FULL_SCREEN)
        )
        assert res_fs["matched"] == 1
        assert json.loads(prompts[0].removeprefix("VLC:"))["process"] == "vlc.exe"

        # Exit fullscreen first so the next foreground switch classifies as window_focus.
        res_exit = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=50, process="vlc.exe", title="VLC")
        )
        assert res_exit["transition"] == "fullscreen_exit"

        res_focus = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=51, process="chrome.exe", title="PR Review - GitHub")
        )
        assert res_focus["matched"] == 1
        assert prompts[1].startswith("PR:")

        # Detach unregisters from win32_window._SNAPSHOT_HOOKS.
        cb = syn.on_snapshot_captured
        assert cb in win32_window._SNAPSHOT_HOOKS
        engine.detach_window_snapshot_hook()
        assert cb not in win32_window._SNAPSHOT_HOOKS
    finally:
        engine.detach_window_snapshot_hook()


@pytest.mark.asyncio
async def test_register_snapshot_hook_on_match_callback(tmp_path: Path) -> None:
    bus = _FakeBus()
    engine = _make_engine(tmp_path, bus)
    standalone_syn = None
    try:
        assert engine._win32_window_synapse._on_match == engine._dispatch_window_match

        received: list[tuple[ww_synapse.WindowTriggerMatch, Any]] = []

        async def _custom_on_match(
            match: ww_synapse.WindowTriggerMatch, bound_node: Any
        ) -> dict[str, Any]:
            received.append((match, bound_node))
            return {"ok": True, "id": "custom_run_1", "status": "completed"}

        standalone_syn = ww_synapse.register_snapshot_hook(bus=bus, on_match=_custom_on_match)
        standalone_syn.register_trigger(
            ww_synapse.WindowTriggerSpec(
                trigger_id="custom_fs",
                workflow_id="wf_custom",
                event_kind="fullscreen_enter",
                process_pattern="mpv",
                input_template="{process}:{title}:{fullscreen_reason}",
                cooldown_s=0.0,
            )
        )
        standalone_syn.bind_loop(asyncio.get_running_loop())

        snap = _make_snapshot(
            hwnd=77,
            process="mpv.exe",
            title="Demo.mkv",
            quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
        )
        win32_window._notify_snapshot_hooks(snap)
        pending = list(standalone_syn._pending_tasks)
        assert len(pending) == 1
        await asyncio.gather(*pending)

        assert len(received) == 1
        assert received[0][0].rendered_input == "mpv.exe:Demo.mkv:quns_d3d"
        triggered = [ev for ev in bus.events if ev.topic == "synapse.win32_window_workflows.triggered" and ev.payload.get("run_id") == "custom_run_1"]
        assert len(triggered) == 1
    finally:
        if standalone_syn is not None:
            standalone_syn.detach()
        engine.detach_window_snapshot_hook()
