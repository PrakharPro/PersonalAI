from __future__ import annotations

import asyncio
from typing import Any

import pytest

from core.belief_graph import BeliefGraph
from core.bus import Event
from core.cognition.plan_fanout_executor import partition_dependency_waves
from core.synapses import win32_window_plan_fanout_synapse as pf_synapse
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


def test_partition_dependency_waves_registers_hook_idempotently() -> None:
    try:
        pf_synapse._reset_default_synapse()
        waves1 = partition_dependency_waves([{"id": "a"}, {"id": "b", "depends_on": ["a"]}])
        syn = pf_synapse.get_active_synapse()
        assert syn is not None
        assert [[s["id"] for s in w] for w in waves1] == [["a"], ["b"]]
        assert win32_window._SNAPSHOT_HOOKS.count(syn.on_snapshot_captured) == 1

        # Calling again must not duplicate the snapshot hook callback.
        partition_dependency_waves([{"id": "c"}])
        assert pf_synapse.get_active_synapse() is syn
        assert win32_window._SNAPSHOT_HOOKS.count(syn.on_snapshot_captured) == 1
    finally:
        pf_synapse._reset_default_synapse()


@pytest.mark.asyncio
async def test_notify_snapshot_hooks_fires_dependent_branch_waves() -> None:
    bus = _FakeBus()
    bg = BeliefGraph()
    executed: list[tuple[str, str]] = []

    async def _runner(step: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        proc = step["window_context"]["process"]
        executed.append((step["id"], proc))
        return {"id": step["id"], "ok": True, "output": f"ran:{step['id']}:{proc}"}

    syn = pf_synapse.register_snapshot_hook(runner=_runner, belief_graph=bg, bus=bus, set_default=True)
    try:
        syn.register_trigger(
            pf_synapse.WindowPlanTriggerSpec(
                trigger_id="fs_branch_plan",
                topic="fs_hypotheses",
                event_kind="fullscreen_enter",
                process_pattern="eldenring",
                cooldown_s=0.0,
                steps=(
                    {"id": "probe_gpu", "title": "Probe GPU", "depends_on": []},
                    {"id": "mute_toast", "title": "Mute Toasts", "depends_on": []},
                    {"id": "merge_mode", "title": "Merge Mode", "depends_on": ["probe_gpu", "mute_toast"]},
                ),
            )
        )
        syn.bind_loop(asyncio.get_running_loop())

        snap = _make_snapshot(
            process="eldenring.exe",
            title="ELDEN RING",
            quns_state=QUNS_RUNNING_D3D_FULL_SCREEN,
        )
        win32_window._notify_snapshot_hooks(snap)
        pending = list(syn._pending_tasks)
        assert len(pending) == 1
        await asyncio.gather(*pending)

        assert {sid for sid, _ in executed[:2]} == {"probe_gpu", "mute_toast"}
        assert executed[2] == ("merge_mode", "eldenring.exe")
        assert syn.stats()["waves_executed"] == 2
        assert syn.stats()["branches_succeeded"] == 3

        ranked = bg.rank_hypotheses("fs_hypotheses")
        assert len(ranked) == 3

        events = [ev for ev in bus.events if ev.topic == "synapse.win32_window_plan_fanout.triggered"]
        assert len(events) == 1
        assert events[0].payload["ok"] is True
        assert events[0].payload["wave_count"] == 2
        assert events[0].payload["succeeded_ids"] == ["probe_gpu", "mute_toast", "merge_mode"]
    finally:
        syn.detach()
        pf_synapse._reset_default_synapse()


@pytest.mark.asyncio
async def test_fullscreen_step_filtering_and_partition_respect_window_state() -> None:
    syn = pf_synapse.register_snapshot_hook(set_default=True)
    try:
        steps = [
            {"id": "ui_banner", "when_fullscreen": "suppress"},
            {"id": "headless_plan", "when_fullscreen": "require"},
            {"id": "restore_ui", "when_fullscreen": "only_on_exit"},
            {"id": "always_step"},
        ]
        fs_snap = _make_snapshot(process="game.exe", quns_state=QUNS_RUNNING_D3D_FULL_SCREEN)
        waves_fs = partition_dependency_waves(steps, respect_window_state=True, window_snapshot=fs_snap)
        assert [s["id"] for s in waves_fs[0]] == ["headless_plan", "always_step"]

        # Triggered on fullscreen_exit keeps only_on_exit + suppress + always_step.
        seen_waves: list[list[str]] = []

        def _on_waves(_match: pf_synapse.WindowPlanTriggerMatch, waves: list[list[Any]]) -> dict[str, Any]:
            seen_waves.append([s["id"] for w in waves for s in w])
            return {"ok": True}

        syn2 = pf_synapse.register_snapshot_hook(on_waves=_on_waves)
        try:
            syn2.register_trigger(
                pf_synapse.WindowPlanTriggerSpec(
                    trigger_id="exit_plan",
                    event_kind="fullscreen_exit",
                    cooldown_s=0.0,
                    steps=tuple(steps),
                )
            )
            await syn2.aprocess_snapshot(fs_snap)
            shell_snap = _make_snapshot(hwnd=202, pid=100, process="explorer.exe", title="", class_name="Progman", is_shell_or_desktop=True)
            res = await syn2.aprocess_snapshot(shell_snap)
            assert res["transition"] == "fullscreen_exit"
            assert res["matched"] == 1
            assert seen_waves == [["ui_banner", "restore_ui", "always_step"]]
        finally:
            syn2.detach()
    finally:
        syn.detach()
        pf_synapse._reset_default_synapse()


@pytest.mark.asyncio
async def test_transitions_patterns_primary_monitor_cooldown_and_detach() -> None:
    clock = _FakeClock(10.0)
    syn = pf_synapse.register_snapshot_hook(clock=clock, default_cooldown_s=5.0, set_default=True)
    try:
        syn.register_trigger(
            pf_synapse.WindowPlanTriggerSpec(
                trigger_id="ide_focus",
                event_kind="window_focus",
                process_pattern="re:code|cursor",
                title_pattern="pull request",
                primary_monitor_only=True,
                cooldown_s=5.0,
                steps=({"id": "prep_review"},),
            )
        )

        # Secondary monitor ignored.
        sec = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=1, process="Code.exe", title="Pull Request #1", monitor_is_primary=False)
        )
        assert sec["matched"] == 0

        # Own PID ignored.
        own = await syn.aprocess_snapshot(
            _make_snapshot(hwnd=2, pid=9999, own_pid=9999, process="Code.exe", title="Pull Request #1")
        )
        assert own["matched"] == 0

        # First matching focus succeeds in planned_only mode.
        hit1 = await syn.aprocess_snapshot(_make_snapshot(hwnd=3, process="Code.exe", title="Pull Request #1"))
        assert hit1["matched"] == 1
        assert hit1["dispatched"][0]["result"]["planned_only"] is True

        # Within cooldown window -> skipped.
        clock.advance(2.0)
        hit2 = await syn.aprocess_snapshot(_make_snapshot(hwnd=4, process="Cursor.exe", title="Pull Request #2"))
        assert hit2["matched"] == 0
        assert hit2["cooldown_skipped"] == 1

        # After cooldown elapses -> fires again.
        clock.advance(4.0)
        hit3 = await syn.aprocess_snapshot(_make_snapshot(hwnd=5, process="Cursor.exe", title="Pull Request #3"))
        assert hit3["matched"] == 1
        assert syn.stats()["cooldown_skipped"] == 1
        assert syn.stats()["waves_planned"] == 2

        cb = syn.on_snapshot_captured
        assert cb in win32_window._SNAPSHOT_HOOKS
        syn.detach()
        assert cb not in win32_window._SNAPSHOT_HOOKS
    finally:
        syn.detach()
        pf_synapse._reset_default_synapse()
