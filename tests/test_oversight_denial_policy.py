"""Regression tests for RULING bb_6a3427d7 — Oversight misfire ov_02804994.

R1 a denial is never damage; R2 no positional authority fallback;
R3 evidence-bound attribution; R4 hp_directive (Throne) denials excluded;
R5 deterministic latch — an identical (shade, tool, cited) triple counts once.
"""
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


def _denial(
    i: int,
    *,
    shade: str = "time",
    tool: str = "routing_analytics",
    authorities: tuple[str, ...] = ("smart_routing", "compute_governor"),
    source: str = "hp_directive",
) -> dict:
    return {
        "id": f"aud_t{i}",
        "ts": "2026-12-20T17:55:00Z",
        "shade_id": shade,
        "source": source,
        "tool_name": tool,
        "authorities": list(authorities),
        "mutating": False,
        "ok": False,
        "denied": True,
        "error": "AUTHORITY_REVOKED: Tool 'routing_analytics' belongs to stripped authority [smart_routing].",
        "summary": "authority revoked: routing_analytics",
        "workspace_path": "",
        "checkpoint_id": None,
        "meeting_id": None,
        "modified_paths": [],
        "audited": False,
    }


def test_t1_replay_ov_02804994_produces_no_finding_and_no_strip(tmp_path: Path) -> None:
    hp, auto = _engine(tmp_path)
    before = set(hp.get_shade("time")["effective_authorities"])
    assert "time_travel_checkpoints" in before
    entries = [_denial(i) for i in range(4)]
    findings, verdicts = auto._detect_forensic_findings(entries)
    assert findings == []
    assert set(verdicts.values()) == {"clean"}
    assert set(hp.get_shade("time")["effective_authorities"]) == before


def test_t2_held_authority_burst_is_minor_misuse_and_names_that_authority(tmp_path: Path) -> None:
    hp, auto = _engine(tmp_path)
    entries = [
        _denial(i, tool=f"tool_{i % 4}", authorities=("memory_recall",), source="interactive")
        for i in range(10)
    ]
    findings, _ = auto._detect_forensic_findings(entries)
    assert len(findings) == 1
    f = findings[0]
    assert f["severity"] == "minor_misuse"
    assert f["abused_authority"] == "memory_recall"
    assert f["attribution_abstained"] is False


def test_t3_never_held_authority_abstains_instead_of_stripping(tmp_path: Path) -> None:
    hp, auto = _engine(tmp_path)
    entries = [
        _denial(i, tool=f"tool_{i}", authorities=("smart_routing",), source="interactive")
        for i in range(4)
    ]
    findings, _ = auto._detect_forensic_findings(entries)
    assert len(findings) == 1
    f = findings[0]
    assert f["severity"] == "minor_misuse"
    assert f["abused_authority"] == ""
    assert f["attribution_abstained"] is True
    assert "time_travel_checkpoints" in hp.get_shade("time")["effective_authorities"]


def test_t4_identical_denials_latch_once_and_never_escalate(tmp_path: Path) -> None:
    _hp, auto = _engine(tmp_path)
    entries = [_denial(i, source="interactive") for i in range(4)]
    findings, verdicts = auto._detect_forensic_findings(entries)
    assert findings == []
    assert set(verdicts.values()) == {"clean"}


def test_damage_path_with_unheld_authority_abstains_instead_of_stripping(tmp_path: Path) -> None:
    hp, auto = _engine(tmp_path)
    before = set(hp.get_shade("time")["effective_authorities"])
    entries = []
    for i in range(2):
        e = _denial(i, tool="shell_exec", authorities=("smart_routing",), source="interactive")
        e.update({"denied": False, "mutating": True, "ok": False, "error": "exit=1"})
        entries.append(e)
    findings, _ = auto._detect_forensic_findings(entries)
    assert len(findings) == 1
    f = findings[0]
    assert f["severity"] == "confirmed_damage"
    assert f["abused_authority"] == ""
    assert f["attribution_abstained"] is True
    assert set(hp.get_shade("time")["effective_authorities"]) == before
