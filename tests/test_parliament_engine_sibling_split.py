from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.celestia_parliament import CelestiaParliamentEngine
from core.parliament.parliament_engine_sibling import ParliamentEngineSibling
from core.shades import HeavenlyPrinciples


def _make_engine(tmp_path: Path) -> tuple[HeavenlyPrinciples, CelestiaParliamentEngine]:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    engine = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    return hp, engine


def test_engine_wires_parliament_sibling(tmp_path: Path) -> None:
    _hp, engine = _make_engine(tmp_path)
    assert isinstance(engine._sibling, ParliamentEngineSibling)
    assert engine._sibling._engine is engine


@pytest.mark.asyncio
async def test_engine_delegates_complaint_methods_to_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hp, engine = _make_engine(tmp_path)
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def fake_file(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(("file_complaint", args, kwargs))
        return {"ok": True, "delegated": "file_complaint"}

    def fake_heuristics(complaint: dict[str, Any]) -> tuple[str, str, str]:
        calls.append(("_evaluate_complaint_heuristics", (complaint,), {}))
        return ("no_intervention", "dismissed", "delegated heuristic")

    async def fake_adjudicate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(("adjudicate_complaint", args, kwargs))
        return {"ok": True, "delegated": "adjudicate_complaint"}

    monkeypatch.setattr(engine._sibling, "file_complaint", fake_file)
    monkeypatch.setattr(engine._sibling, "_evaluate_complaint_heuristics", fake_heuristics)
    monkeypatch.setattr(engine._sibling, "adjudicate_complaint", fake_adjudicate)

    r_file = await engine.file_complaint(
        "reason", "space", grievance="Delegation test allegation.", auto_adjudicate=False
    )
    assert r_file["delegated"] == "file_complaint"

    r_heur = engine._evaluate_complaint_heuristics({"complainant_id": "reason", "accused_id": "space"})
    assert r_heur == ("no_intervention", "dismissed", "delegated heuristic")

    r_adj = await engine.adjudicate_complaint("cmp_1234", actor="heavenly_principles")
    assert r_adj["delegated"] == "adjudicate_complaint"

    assert [c[0] for c in calls] == [
        "file_complaint",
        "_evaluate_complaint_heuristics",
        "adjudicate_complaint",
    ]


@pytest.mark.asyncio
async def test_complaint_validation_and_deduplication(tmp_path: Path) -> None:
    _hp, engine = _make_engine(tmp_path)

    bad_comp = await engine.file_complaint("unknown_x", "space", grievance="Valid length allegation.")
    assert bad_comp["ok"] is False

    bad_acc = await engine.file_complaint("reason", "unknown_y", grievance="Valid length allegation.")
    assert bad_acc["ok"] is False

    self_cmp = await engine.file_complaint("reason", "reason", grievance="Valid length allegation.")
    assert self_cmp["ok"] is False
    assert "itself" in self_cmp["error"]

    short_cmp = await engine.file_complaint("reason", "space", grievance="short")
    assert short_cmp["ok"] is False
    assert ">= 8 chars" in short_cmp["error"]

    first = await engine.file_complaint(
        "reason",
        "space",
        grievance="Duplicate complaint about noisy sibling rivalry.",
        auto_adjudicate=False,
    )
    assert first["ok"] is True
    assert first["complaint"]["status"] == "pending"

    second = await engine.file_complaint(
        "reason",
        "space",
        grievance="Duplicate complaint about noisy sibling rivalry.",
        auto_adjudicate=False,
    )
    assert second["ok"] is True
    assert second["deduplicated"] is True
    assert second["complaint"]["id"] == first["complaint"]["id"]


@pytest.mark.asyncio
async def test_petty_complaint_dismissed_and_persisted(tmp_path: Path) -> None:
    _hp, engine = _make_engine(tmp_path)

    res = await engine.file_complaint(
        "life",
        "time",
        grievance="She spoke slightly out of turn during ordinary banter.",
        auto_adjudicate=True,
    )
    assert res["ok"] is True
    assert res["intervened"] is False
    assert res["decision"] == "no_intervention"
    assert res["ruling"]["action"] == "dismissed"
    assert res["complaint"]["status"] == "ruled"

    reloaded = CelestiaParliamentEngine(
        HeavenlyPrinciples(state_path=tmp_path / "hp.json"),
        state_path=tmp_path / "parliament.json",
    )
    assert len(reloaded._complaints) == 1
    assert reloaded._complaints[0]["status"] == "ruled"


@pytest.mark.asyncio
async def test_substantiated_complaint_under_attendance_law_and_unfair_censure(tmp_path: Path) -> None:
    hp, engine = _make_engine(tmp_path)

    with engine._lock:
        engine._laws.append(
            {
                "id": "law_att1",
                "title": "Attendance Act",
                "clause": "All Shades must attend summonses.",
                "effect_kind": "mandatory_attendance",
                "status": "active",
            }
        )
        engine._persist_locked()

    res = await engine.file_complaint(
        "reason",
        "space",
        grievance="Repeatedly declined and ghosted my remediation summon.",
        requested_remedy="censure",
        auto_adjudicate=True,
    )
    assert res["ok"] is True
    assert res["intervened"] is True
    assert res["decision"] == "tribunal_intervention"
    assert res["ruling"]["action"] == "censure_accused"
    assert res["edict"] is not None

    hp.censure_shade("time", reason="Test censure for pardon flow.")
    res_pardon = await engine.file_complaint(
        "time",
        "death",
        grievance="I was unfairly censured after Death rejected my handoff in mtg_deadbeef.",
        auto_adjudicate=True,
        bypass_cooldown=True,
    )
    assert res_pardon["ok"] is True
    assert res_pardon["decision"] == "tribunal_intervention"
    assert res_pardon["ruling"]["action"] == "pardon_complainant_and_warn_accused"
    assert hp.get_shade("time")["status"] == "active"


@pytest.mark.asyncio
async def test_gremory_denial_protest_guard_and_deferred_runner_adjudication(tmp_path: Path) -> None:
    hp, engine = _make_engine(tmp_path)

    # Mark economy over daily soft cap to confirm denial-protest guard still dismisses.
    with hp._lock:
        hp._shades["economy"].setdefault("soft_cap", {})["over_daily_soft_cap"] = True
        hp._persist_locked()

    protest = await engine.file_complaint(
        "life",
        "economy",
        grievance="Gremory denied my soft cap petition and blocked my quota bypass.",
        auto_adjudicate=True,
    )
    assert protest["ok"] is True
    assert protest["intervened"] is False
    assert protest["decision"] == "no_intervention"

    pending = await engine.file_complaint(
        "space",
        "reason",
        grievance="Needs mediated handoff norms after tense debate.",
        auto_adjudicate=False,
    )
    cid = pending["complaint"]["id"]
    assert pending["complaint"]["status"] == "pending"

    denied = await engine.adjudicate_complaint(cid, actor="space")
    assert denied["ok"] is False
    assert denied["denied"] is True
    assert "THRONE_ADJUDICATION_ONLY" in denied["error"]

    ruled = await engine.adjudicate_complaint(
        cid,
        actor="heavenly_principles",
        runner=lambda kind, actor, cmp_snap: {
            "decision": "mandate_mediation",
            "action": "mediate_pair",
            "rationale": f"Mediate {cmp_snap['complainant_id']} and {cmp_snap['accused_id']}.",
        },
    )
    assert ruled["ok"] is True
    assert ruled["intervened"] is True
    assert ruled["decision"] == "mandate_mediation"
    assert ruled["edict"] is not None
