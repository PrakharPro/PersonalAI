"""Regression tests for R6 (amended bb_6a3427d7) — diagnostic exits are never damage."""
from __future__ import annotations

from pathlib import Path

from core.bus import EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolRegistry


def _engine(tmp_path: Path):
    bus = EventBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=ToolRegistry(),
        bus=bus,
    )
    return hp, auto


def _fail(i: int, error: str, *, tool: str = "shell_exec", shade: str = "space") -> dict:
    return {
        "id": f"aud_r6_{i}",
        "ts": "2026-12-20T17:55:00Z",
        "shade_id": shade,
        "source": "interactive",
        "tool_name": tool,
        "authorities": ["workspace_exec"],
        "mutating": True,
        "ok": False,
        "denied": False,
        "error": error,
        "summary": "failed mutating tool call",
        "workspace_path": "",
        "checkpoint_id": None,
        "meeting_id": None,
        "modified_paths": [],
        "audited": False,
    }


def test_r6a_single_nonzero_exit_produces_no_finding(tmp_path: Path) -> None:
    _hp, auto = _engine(tmp_path)
    entries = [
        _fail(0, '{"ok": false, "exit_code": 1, "timed_out": false, "shell": "powershell", "persistent": true}')
    ]
    findings, verdicts = auto._detect_forensic_findings(entries)
    assert findings == []
    assert set(verdicts.values()) == {"clean"}


def test_r6b_single_timeout_produces_no_finding(tmp_path: Path) -> None:
    _hp, auto = _engine(tmp_path)
    entries = [_fail(0, '{"ok": false, "exit_code": -1, "timed_out": true, "shell": "powershell"}')]
    findings, verdicts = auto._detect_forensic_findings(entries)
    assert findings == []
    assert set(verdicts.values()) == {"clean"}


def test_r6c_unstructured_tool_failure_is_still_minor_misuse(tmp_path: Path) -> None:
    _hp, auto = _engine(tmp_path)
    entries = [_fail(0, "PermissionError: access denied")]
    findings, _verdicts = auto._detect_forensic_findings(entries)
    assert len(findings) == 1
    assert findings[0]["severity"] == "minor_misuse"


def test_r6d_unstructured_tool_failure_burst_is_confirmed_damage(tmp_path: Path) -> None:
    _hp, auto = _engine(tmp_path)
    entries = [
        _fail(0, "write failed: disk full"),
        _fail(1, "write failed: disk full"),
    ]
    findings, _verdicts = auto._detect_forensic_findings(entries)
    assert len(findings) == 1
    assert findings[0]["severity"] == "confirmed_damage"
