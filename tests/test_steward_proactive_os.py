from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.automations import AutomationEngine
from core.bus import EventBus
from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder, MemoryStore
from core.rsi.capability_scorecard import compute_capability_scorecard
from core.skills import SkillManager
from core.steward import (
    DetectedPattern,
    PatternDetector,
    ProactiveOSMonitor,
    StewardEngine,
    StewardProposal,
    StewardProposalGenerator,
    WorkspaceEvent,
    WorkspaceSnapshot,
    register_steward_tools,
)
from core.tools.registry import ToolContext, ToolRegistry


class _MockIndexer:
    """In-memory mock indexer with change hook registration and zero real filesystem watching."""

    def __init__(self, *, total_files: int = 12, total_chunks: int = 84) -> None:
        self._hooks: list[Any] = []
        self._changes: list[dict[str, Any]] = []
        self._seq = 0
        self.total_files = total_files
        self.total_chunks = total_chunks

    def register_change_hook(self, callback: Any) -> Any:
        self._hooks.append(callback)

        def _unsub() -> None:
            if callback in self._hooks:
                self._hooks.remove(callback)

        return _unsub

    def get_recent_changes(self, *, since_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        matched = [dict(c) for c in self._changes if int(c.get("seq", 0)) > int(since_seq)]
        return matched[-max(0, int(limit)) :]

    def get_status(self) -> dict[str, Any]:
        return {"total_files": self.total_files, "total_chunks": self.total_chunks}

    def emit_change(self, payload: dict[str, Any], *, notify: bool = True) -> dict[str, Any]:
        self._seq += 1
        event = {**payload, "seq": self._seq}
        self._changes.append(dict(event))
        if notify:
            for cb in list(self._hooks):
                cb(dict(event))
        return event


def test_proactive_os_monitor_synthetic_stream_indexer_hooks_and_privacy(tmp_path: Path) -> None:
    now_mono = [1000.0]
    mock_idx = _MockIndexer(total_files=7, total_chunks=42)
    state = SimpleNamespace(active_workspace_path=str(tmp_path / "repo_a"), privacy_mode=False)

    monitor = ProactiveOSMonitor(
        indexer=mock_idx,
        state=state,
        clock=lambda: now_mono[0],
        window_seconds=300.0,
    )
    assert monitor.get_status()["indexer_hook_attached"] is True

    # 1. Hook-pushed change and pulled change are deduplicated by seq
    mock_idx.emit_change(
        {"event_type": "file_indexed", "file_path": str(tmp_path / "repo_a" / "app.py"), "root_path": str(tmp_path / "repo_a"), "ts": 1000.0},
        notify=True,
    )
    mock_idx.emit_change(
        {"event_type": "file_indexed", "file_path": str(tmp_path / "repo_a" / "util.py"), "root_path": str(tmp_path / "repo_a"), "ts": 1005.0},
        notify=False,
    )

    # 2. Sensitive events are dropped before buffering
    assert monitor.record_command("cat .env", workspace=str(tmp_path / "repo_a")) is None
    assert monitor.record_event({"kind": "window_focus", "name": "1Password Vault"}) is None

    # 3. Synthetic non-sensitive events are captured
    monitor.ingest_events(
        [
            {"kind": "command", "name": "pytest -q", "workspace": str(tmp_path / "repo_a"), "ts": 1001.0},
            {"kind": "error", "name": "TimeoutError: rpc timed out", "source": "vision", "ts": 1002.0},
            {"kind": "manual_op", "name": "format json report", "ts": 1003.0},
            {"kind": "window_focus", "name": "app.py - repo_a", "workspace": str(tmp_path / "repo_a"), "process": "Code.exe", "ts": 1004.0},
        ]
    )

    # 4. Old event outside window expires cleanly
    monitor.record_command("old-command", ts=100.0)

    snap = monitor.poll_workspace_signals(now_ts=1010.0)
    assert isinstance(snap, WorkspaceSnapshot)
    assert snap.indexed_files_count == 7
    assert snap.indexed_chunks_count == 42
    assert len(snap.recent_file_changes) == 2
    assert snap.command_sequence == ("pytest -q",)
    assert snap.error_signatures == ("TimeoutError: rpc timed out",)
    assert snap.manual_operations == ("format json report",)
    assert len(snap.workspace_focus_history) == 1
    assert all(".env" not in ev.name and "1Password" not in ev.name for ev in snap.recent_events)
    assert json.dumps(snap.to_dict())

    # 5. Detaching stops further hook deliveries
    monitor.detach_indexer()
    assert monitor.get_status()["indexer_hook_attached"] is False

    # 6. Verify real KnowledgeIndexer change hook fires on direct index_file mutation (no watcher)
    ws = tmp_path / "indexed_ws"
    ws.mkdir()
    sample = ws / "module.py"
    sample.write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")

    hook_events: list[dict[str, Any]] = []
    idx = KnowledgeIndexer(tmp_path / "idx.db", embedder=HashingEmbedder(dim=64))
    try:
        unsub = idx.register_change_hook(lambda ev: hook_events.append(ev))
        idx.index_file(sample, kind="workspace", root_path=ws)
        assert len(hook_events) == 1
        assert hook_events[0]["event_type"] == "file_indexed"
        assert hook_events[0]["seq"] == 1
        assert len(idx.get_recent_changes(since_seq=0)) == 1

        sample.unlink()
        idx.index_file(sample, kind="workspace", root_path=ws)
        assert len(hook_events) == 2
        assert hook_events[1]["event_type"] == "file_removed"

        unsub()
        assert len(idx.get_recent_changes(since_seq=1)) == 1
    finally:
        idx.close()


def test_pattern_detector_sequences_errors_manual_ops_and_workspace_drift() -> None:
    detector = PatternDetector(
        min_sequence_repeats=2,
        min_error_repeats=2,
        min_manual_repeats=3,
        min_workspace_signals=2,
        min_confidence=0.50,
    )
    events = [
        # Repeated 3-step command sequence (2x)
        WorkspaceEvent(kind="command", name="git status", ts=10.0, workspace="/repo_a"),
        WorkspaceEvent(kind="command", name="pytest -q", ts=11.0, workspace="/repo_a"),
        WorkspaceEvent(kind="command", name="ruff check .", ts=12.0, workspace="/repo_a"),
        WorkspaceEvent(kind="command", name="git status", ts=20.0, workspace="/repo_a"),
        WorkspaceEvent(kind="command", name="pytest -q", ts=21.0, workspace="/repo_a"),
        WorkspaceEvent(kind="command", name="ruff check .", ts=22.0, workspace="/repo_a"),
        # Repeated error signature across vision + steward logs with volatile hex addr & timestamp
        WorkspaceEvent(
            kind="error",
            name="2026-12-25T10:00:00Z RuntimeError: socket closed at 0xDEADBEEF line 42",
            ts=30.0,
            source="vision",
            workspace="/repo_a",
            metadata={"process": "python.exe"},
        ),
        WorkspaceEvent(
            kind="error",
            name="2026-12-25T10:05:12Z RuntimeError: socket closed at 0x1234ABCD line 99",
            ts=35.0,
            source="steward",
            workspace="/repo_a",
            metadata={"process": "python.exe"},
        ),
        # High-frequency manual operation (3x)
        WorkspaceEvent(kind="manual_op", name="export csv summary", ts=40.0, workspace="/repo_a"),
        WorkspaceEvent(kind="manual_op", name="export csv summary", ts=45.0, workspace="/repo_a"),
        WorkspaceEvent(kind="manual_op", name="export csv summary", ts=50.0, workspace="/repo_a"),
        # File-change burst (4x .csv files in /reports)
        WorkspaceEvent(kind="file_change", name="a.csv", path="/reports/a.csv", ts=51.0, workspace="/repo_a"),
        WorkspaceEvent(kind="file_change", name="b.csv", path="/reports/b.csv", ts=52.0, workspace="/repo_a"),
        WorkspaceEvent(kind="file_change", name="c.csv", path="/reports/c.csv", ts=53.0, workspace="/repo_a"),
        WorkspaceEvent(kind="file_change", name="d.csv", path="/reports/d.csv", ts=54.0, workspace="/repo_a"),
        # Workspace drift signals pointing at /repo_b while active is /repo_a
        WorkspaceEvent(kind="window_focus", name="main.py - repo_b", ts=60.0, workspace="/repo_b"),
        WorkspaceEvent(kind="window_focus", name="test.py - repo_b", ts=61.0, workspace="/repo_b"),
    ]

    monitor = ProactiveOSMonitor(clock=lambda: 100.0, window_seconds=300.0)
    monitor.ingest_events(events)
    snapshot = monitor.poll_workspace_signals(active_workspace="/repo_a", now_ts=100.0)

    patterns = detector.detect(snapshot)
    by_type: dict[str, list[DetectedPattern]] = {}
    for pat in patterns:
        by_type.setdefault(pat.pattern_type, []).append(pat)

    assert len(by_type["repeated_command_sequence"]) == 1
    assert by_type["repeated_command_sequence"][0].steps == ("git status", "pytest -q", "ruff check .")
    assert by_type["repeated_command_sequence"][0].occurrences == 2

    assert len(by_type["repeated_error_signature"]) == 1
    err_pat = by_type["repeated_error_signature"][0]
    assert err_pat.occurrences == 2
    assert err_pat.evidence["sources"] == ["steward", "vision"]

    manual_pats = by_type["high_frequency_manual_op"]
    assert len(manual_pats) == 2
    assert {p.evidence["category"] for p in manual_pats} == {"manual_op", "file_burst"}

    assert len(by_type["workspace_drift"]) == 1
    assert by_type["workspace_drift"][0].workspace == "/repo_b"

    proposals = detector.detect_proposals(snapshot)
    assert all(isinstance(p, StewardProposal) for p in proposals)
    assert {p.action_type for p in proposals} == {
        "skill_crystallization",
        "automation_suggestion",
        "workspace_sync",
    }
    assert all(0.50 <= p.confidence <= 1.0 for p in proposals)


def test_steward_proposal_generator_typing_confidence_and_dedupe() -> None:
    gen = StewardProposalGenerator(min_confidence=0.65)
    seq_pat = DetectedPattern(
        pattern_type="repeated_command_sequence",
        signature="seq:abc123",
        title="Repeated workflow: git status → pytest -q",
        summary="2x sequence",
        occurrences=2,
        confidence=0.72,
        workspace="/repo",
        steps=("git status", "pytest -q"),
    )
    low_pat = DetectedPattern(
        pattern_type="high_frequency_manual_op",
        signature="man:low",
        title="Low conf op",
        summary="Too noisy",
        occurrences=3,
        confidence=0.40,
        evidence={"category": "manual_op", "operation": "lint"},
    )
    ws_pat = DetectedPattern(
        pattern_type="workspace_drift",
        signature="ws:def456",
        title="Sync → /other",
        summary="3x focus in /other",
        occurrences=3,
        confidence=0.80,
        workspace="/other",
        evidence={"active_workspace": "/repo", "target_workspace": "/other"},
    )
    err_pat = DetectedPattern(
        pattern_type="repeated_error_signature",
        signature="err:existing",
        title="Already automated error",
        summary="2x error",
        occurrences=2,
        confidence=0.82,
        evidence={"error_signature": "KeyError: foo"},
    )

    props = gen.generate(
        [seq_pat, low_pat, ws_pat, err_pat],
        existing_automation_signatures=["err:existing"],
    )
    assert len(props) == 2
    assert [p.action_type for p in props] == ["workspace_sync", "skill_crystallization"]

    # Already-crystallized skill signature is suppressed
    props_deduped = gen.generate([seq_pat], existing_skill_signatures=["seq:abc123"])
    assert props_deduped == []


@pytest.mark.asyncio
async def test_proactive_tick_interval_and_approve_dismiss_end_to_end(tmp_path: Path) -> None:
    now_mono = [500.0]
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    skills = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    auto_eng = AutomationEngine(memory=mem, bus=bus)
    state = SimpleNamespace(active_workspace_path=str(repo_a), privacy_mode=False, fullscreen_active=False)

    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "quarantine",
        bus=bus,
        state=state,
        memory_store=mem,
        skill_manager=skills,
        automation_engine=auto_eng,
        proactive_interval_s=300.0,
        proactive_min_confidence=0.55,
        clock=lambda: now_mono[0],
        process_scanner=lambda: [],
    )

    tick_events: list[dict[str, Any]] = []
    bus.subscribe("steward.proactive.tick", lambda ev: tick_events.append(dict(ev.payload)))

    synthetic_stream = [
        {"kind": "command", "name": "git diff", "workspace": str(repo_a), "ts": 490.0},
        {"kind": "command", "name": "pytest tests/test_app.py -q", "workspace": str(repo_a), "ts": 491.0},
        {"kind": "command", "name": "git diff", "workspace": str(repo_a), "ts": 492.0},
        {"kind": "command", "name": "pytest tests/test_app.py -q", "workspace": str(repo_a), "ts": 493.0},
        {"kind": "error", "name": "ConnectionRefusedError: localhost:8000", "source": "steward", "workspace": str(repo_a), "ts": 494.0},
        {"kind": "error", "name": "ConnectionRefusedError: localhost:8000", "source": "vision", "workspace": str(repo_a), "ts": 495.0},
        {"kind": "manual_op", "name": "rebuild docs site", "workspace": str(repo_a), "ts": 496.0},
        {"kind": "manual_op", "name": "rebuild docs site", "workspace": str(repo_a), "ts": 497.0},
        {"kind": "manual_op", "name": "rebuild docs site", "workspace": str(repo_a), "ts": 498.0},
        {"kind": "window_focus", "name": "main.py - repo_b", "workspace": str(repo_b), "process": "Code.exe", "ts": 499.0},
        {"kind": "window_focus", "name": "ui.py - repo_b", "workspace": str(repo_b), "process": "Code.exe", "ts": 500.0},
    ]

    try:
        r1 = steward.proactive_tick(events=synthetic_stream)
        await bus.drain()
        assert r1["ok"] is True
        assert r1["skipped"] is False
        assert r1["newly_staged_count"] == 4
        assert len(tick_events) == 1

        # Interval gating skips immediate re-tick unless force=True
        now_mono[0] = 550.0
        r_skip = steward.proactive_tick()
        assert r_skip["skipped"] is True
        assert r_skip["reason"] == "proactive_interval_not_elapsed"

        # After interval elapses, re-tick deduplicates existing pending proposals
        now_mono[0] = 810.0
        r_dedupe = steward.proactive_tick()
        assert r_dedupe["skipped"] is False
        assert r_dedupe["newly_staged_count"] == 0

        pending = steward.get_status()["pending_proposals"]
        by_kind: dict[str, list[dict[str, Any]]] = {}
        for prop in pending:
            by_kind.setdefault(prop["kind"], []).append(prop)

        # Approve skill_crystallization -> creates validated SKILL.md + shortcut automation
        skill_prop = by_kind["skill_crystallization"][0]
        ap_skill = await steward.approve_proposal(skill_prop["id"])
        assert ap_skill["ok"] is True
        slug = ap_skill["result"]["slug"]
        assert skills.read_skill(slug) is not None
        assert skills.validate_skill(slug)["valid"] is True

        # Approve automation_suggestion (error check) -> persists automation in MemoryStore
        auto_props = by_kind["automation_suggestion"]
        ap_auto = await steward.approve_proposal(auto_props[0]["id"])
        assert ap_auto["ok"] is True
        assert ap_auto["result"]["automation_id"] is not None

        # Dismiss second automation_suggestion -> ratchets threshold up by +0.10
        dismiss_res = steward.dismiss_proposal(auto_props[1]["id"])
        assert dismiss_res["ok"] is True
        assert dismiss_res["threshold"] == pytest.approx(0.60)  # 0.55 - 0.05 (approve) + 0.10 (dismiss)

        # Approve workspace_sync -> updates active_workspace_path and increments workspace_auto_syncs
        ws_prop = by_kind["workspace_sync"][0]
        ap_ws = await steward.approve_proposal(ws_prop["id"])
        assert ap_ws["ok"] is True
        assert Path(state.active_workspace_path).resolve() == repo_b.resolve()

        # Capability scorecard now reflects real handled actions and workspace syncs!
        sc = compute_capability_scorecard(steward_engine=steward, data_dir=tmp_path)
        assert sc["steward_handled_count"] >= 3
        assert sc["steward_workspace_syncs"] == 1
        assert sc["steward_approved"] == 3
        assert sc["steward_dismissed"] == 1
        assert not any("low proactive OS coverage" in b for b in sc["bottlenecks"])
    finally:
        await bus.shutdown()
        mem.close()


def test_proactive_tick_privacy_blackout_and_skill_secret_rejection(tmp_path: Path) -> None:
    state = SimpleNamespace(active_workspace_path=str(tmp_path), privacy_mode=True, fullscreen_active=False)
    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "q",
        state=state,
        clock=lambda: 100.0,
    )
    res = steward.proactive_tick(
        events=[
            {"kind": "command", "name": "git status", "ts": 90.0},
            {"kind": "command", "name": "pytest -q", "ts": 91.0},
            {"kind": "command", "name": "git status", "ts": 92.0},
            {"kind": "command", "name": "pytest -q", "ts": 93.0},
        ],
        force=True,
    )
    assert res["ok"] is False
    assert res["skipped"] is True
    assert "privacy_blackout" in res["reason"]
    assert steward.get_status()["pending_proposals"] == []

    # Secret and ephemeral IDs are rejected before writing SKILL.md
    skills = SkillManager(root_dir=tmp_path / "skills", builtin_dir=tmp_path / "empty_builtin")
    bad_secret = skills.crystallize_from_pattern(
        name="Unsafe Skill",
        description="Contains secret",
        steps=["Export api_key=sk-1234567890abcdefghijklmnop", "Run pytest tests/"],
    )
    assert bad_secret["ok"] is False
    assert skills.list_skills() == []

    bad_ephemeral = skills.crystallize_from_pattern(
        name="Execute Accord mtg-09fc90b7",
        description="One-off accord",
        steps=["Review accord mtg-09fc90b7", "Close meeting"],
    )
    assert bad_ephemeral["ok"] is False
    assert skills.list_skills() == []


@pytest.mark.asyncio
async def test_proactive_sweep_json_serializable_and_zero_polling_tasks(tmp_path: Path) -> None:
    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "q",
        clock=lambda: 200.0,
        process_scanner=lambda: [],
    )
    tasks_before = len(asyncio.all_tasks())
    sweep = await steward.run_sweep(kind="proactive", force=True)
    assert sweep["ok"] is True
    assert "proactive_os" in sweep["results"]
    assert json.dumps(sweep)
    assert len(asyncio.all_tasks()) == tasks_before

    reg = ToolRegistry()
    register_steward_tools(reg, steward)
    t_res = await reg.execute("steward_run_sweep", {"kind": "proactive", "force": True}, ToolContext(registry=reg))
    assert t_res.ok is True
    parsed = json.loads(t_res.output)
    assert parsed["ok"] is True
    assert "proactive_os" in parsed["results"]
    assert steward.get_status()["proactive_os"]["ticks_run"] == 2
