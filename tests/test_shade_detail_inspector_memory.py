from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_autonomy import CelestiaBlackboard
from core.celestia_parliament import CelestiaParliamentEngine
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager
from core.shade_dossier import build_shade_dossier
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.web_server import WorkbenchContext, build_workbench_app


def _make_stack(tmp_path: Path):
    bus = EventBus()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(
        hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt
    )
    parliament = CelestiaParliamentEngine(
        hp, state_path=tmp_path / "parliament.json", event_bus=bus
    )
    blackboard = CelestiaBlackboard(tmp_path / "blackboard.json", event_bus=bus)
    autonomy = SimpleNamespace(
        blackboard=blackboard,
        get_status=lambda: {"enabled": False, "open_blackboard_count": blackboard.count_open()},
    )
    return bus, opt, hp, conclave, parliament, autonomy


def test_dossier_alias_resolution_and_unknown_shade(tmp_path: Path) -> None:
    _bus, _opt, hp, conclave, parliament, autonomy = _make_stack(tmp_path)

    d_reason = build_shade_dossier(
        "logos", hp=hp, parliament=parliament, conclave=conclave, autonomy=autonomy
    )
    assert d_reason["ok"] is True
    assert d_reason["shade_id"] == "reason"
    assert d_reason["alias"] == "logos"

    d_death = build_shade_dossier("ronova", hp=hp)
    assert d_death["shade_id"] == "death"

    d_econ = build_shade_dossier("@gremory", hp=hp)
    assert d_econ["shade_id"] == "economy"

    with pytest.raises(ValueError):
        build_shade_dossier("nonexistent_shade", hp=hp)


def test_dossier_memory_highlights_ranking_actors_and_kind_counts(tmp_path: Path) -> None:
    _bus, _opt, hp, _conclave, _parliament, _autonomy = _make_stack(tmp_path)

    with hp._lock:
        hp._shades["reason"]["memories"] = [
            {
                "id": "m_low",
                "ts": "2026-12-01T10:00:00Z",
                "kind": "triumph",
                "weight": 4,
                "pinned": False,
                "count": 1,
                "actors": ["logos"],
                "summary": "Routine check passed.",
            },
            {
                "id": "m_high_unpinned",
                "ts": "2026-12-02T10:00:00Z",
                "kind": "rivalry",
                "weight": 7,
                "pinned": False,
                "count": 3,
                "actors": ["reason", "asmoday"],
                "summary": "Sharp clash over viewport proof.",
            },
            {
                "id": "m_pin_old",
                "ts": "2026-11-20T10:00:00Z",
                "kind": "grievance",
                "weight": 8,
                "pinned": True,
                "count": 1,
                "actors": ["reason", "hp", "ronova"],
                "summary": "Censured after premature premise.",
            },
            {
                "id": "m_pin_top",
                "ts": "2026-12-03T10:00:00Z",
                "kind": "redemption",
                "weight": 9,
                "pinned": True,
                "count": 2,
                "actors": ["reason", "istaroth"],
                "summary": "Passed Redemption Trial with zero errors.",
            },
            {
                "id": "m_low_folded",
                "ts": "2026-12-04T10:00:00Z",
                "kind": "triumph",
                "weight": 4,
                "pinned": False,
                "count": 5,
                "actors": ["reason"],
                "summary": "Completed 5 consecutive clean orders.",
            },
        ]
        hp._persist_locked()

    dossier = build_shade_dossier("reason", hp=hp)
    ids = [m["id"] for m in dossier["memory_highlights"]]
    assert ids == ["m_pin_top", "m_pin_old", "m_high_unpinned", "m_low_folded", "m_low"]
    assert dossier["memory_total"] == 5
    assert dossier["memory_pinned_count"] == 2
    assert dossier["memory_kind_counts"] == {
        "triumph": 2,
        "rivalry": 1,
        "grievance": 1,
        "redemption": 1,
    }
    assert dossier["memory_highlights"][1]["actors"] == [
        "reason",
        "heavenly_principles",
        "death",
    ]
    assert dossier["memory_highlights"][0]["salience_score"] == 20


@pytest.mark.asyncio
async def test_dossier_reciprocal_relationships_asymmetry_authority_theft_covotes_and_complaints(
    tmp_path: Path,
) -> None:
    _bus, _opt, hp, _conclave, parliament, _autonomy = _make_stack(tmp_path)

    # Set asymmetric bonds between life and space (outgoing 40 vs incoming -15 -> asymmetry +55)
    # Set warm mutual ally bond between life and time
    with hp._lock:
        hp._shades["life"]["bonds"]["space"] = 40
        hp._shades["space"]["bonds"]["life"] = -15
        hp._shades["life"]["bonds"]["time"] = 30
        hp._shades["time"]["bonds"]["life"] = 28
        hp._shades["life"]["bonds"]["death"] = -40
        hp._shades["death"]["bonds"]["life"] = -35
        hp._persist_locked()

    # Strip tool_forge from life -> death, and skill_synthesis -> heavenly_principles
    hp.strip_authority("life", "tool_forge", transfer_to="death", reason="audit breach")
    hp.strip_authority(
        "life", "skill_synthesis", transfer_to="heavenly_principles", reason="hold"
    )

    # Two parliamentary bills with known votes
    await parliament.propose_bill(
        "life",
        title="Forge Courtesy Act",
        clause="Require notice before halting forged tools.",
        effect_kind="general_statute",
        preset_votes={
            "life": {"vote": "aye"},
            "time": {"vote": "aye"},
            "reason": {"vote": "aye"},
            "space": {"vote": "nay"},
            "death": {"vote": "nay"},
            "economy": {"vote": "aye"},
        },
        auto_throne_review=False,
    )
    await parliament.propose_bill(
        "death",
        title="Strict Probe Mandate",
        clause="Force red-team probe before every tool forge.",
        effect_kind="general_statute",
        preset_votes={
            "life": {"vote": "nay"},
            "time": {"vote": "aye"},
            "reason": {"vote": "aye"},
            "space": {"vote": "nay"},
            "death": {"vote": "aye"},
            "economy": {"vote": "aye"},
        },
        auto_throne_review=False,
    )

    # File a complaint between life and death
    await parliament.file_complaint(
        "life",
        "death",
        grievance="Ronova aggressively seized tool_forge without proper warning.",
        auto_adjudicate=False,
    )

    dossier = build_shade_dossier("life", hp=hp, parliament=parliament)
    rels = dossier["relationships"]
    peers_by_id = {p["shade_id"]: p for p in rels["peers"]}

    # Note: strip_authority lowers life's bond toward death further; check exact live values
    death_peer = peers_by_id["death"]
    assert death_peer["tier"] == "bitter_rival"
    assert "tool_forge" in death_peer["holds_my_stripped_authorities"]
    assert death_peer["shared_bills"] == 2
    assert death_peer["aligned_votes"] == 0
    assert death_peer["alignment_pct"] == 0.0
    assert death_peer["complaints_filed_by_me"] == 1
    assert death_peer["complaints_filed_against_me"] == 0
    assert death_peer["complaints_total"] == 1

    live_life_to_space = int(hp.get_shade("life")["bonds"]["space"])
    live_space_to_life = int(hp.get_shade("space")["bonds"]["life"])
    space_peer = peers_by_id["space"]
    assert space_peer["outgoing_bond"] == live_life_to_space
    assert space_peer["incoming_bond"] == live_space_to_life
    assert space_peer["asymmetry"] == live_life_to_space - live_space_to_life
    assert space_peer["asymmetry"] > 40
    assert space_peer["shared_bills"] == 2
    assert space_peer["aligned_votes"] == 1
    assert space_peer["alignment_pct"] == 50.0

    time_peer = peers_by_id["time"]
    assert time_peer["tier"] == "trusted_ally"
    assert time_peer["shared_bills"] == 2
    assert time_peer["aligned_votes"] == 1
    assert time_peer["alignment_pct"] == 50.0

    # Authority grudges include both sibling death and heavenly_principles
    grudge_keys = {(g["authority"], g["direction"], g["other_shade_id"]) for g in rels["authority_grudges"]}
    assert ("tool_forge", "stolen_by", "death") in grudge_keys
    assert ("skill_synthesis", "stolen_by", "heavenly_principles") in grudge_keys

    # Also verify reverse side from death's perspective
    death_dossier = build_shade_dossier("death", hp=hp, parliament=parliament)
    life_from_death = {p["shade_id"]: p for p in death_dossier["relationships"]["peers"]}["life"]
    assert "tool_forge" in life_from_death["i_hold_their_stripped_authorities"]
    assert life_from_death["complaints_filed_against_me"] == 1

    ally_ids = [a["shade_id"] for a in rels["trusted_allies"]]
    rival_ids = [r["shade_id"] for r in rels["rivals"]]
    assert "time" in ally_ids
    assert "death" in rival_ids


def test_dossier_faction_ties_blocs_sanctions_and_gremory_dossiers(tmp_path: Path) -> None:
    _bus, _opt, hp, _conclave, parliament, _autonomy = _make_stack(tmp_path)

    # Advisory bloc for Gremory
    econ_d = build_shade_dossier("economy", hp=hp, parliament=parliament)
    assert econ_d["faction"]["bloc"] == "advisory"
    assert econ_d["faction"]["is_advisory"] is True
    assert econ_d["faction"]["archetype"] == "Fiscal Steward"

    # Loyalist baseline for Istaroth
    time_d = build_shade_dossier("time", hp=hp, parliament=parliament)
    assert time_d["faction"]["bloc"] == "loyalist"
    assert time_d["faction"]["preferred_channel"] == "throne_complaint"
    assert time_d["faction"]["credibility"] == 100

    # Impose sanction and file dossier against space -> pushes opposition + sanctions + dossiers
    parliament.impose_treasury_sanction("space", reason="Excessive shell burn")
    parliament.file_black_ledger_dossier("space", evidence="Hoarded compute quota.")
    with hp._lock:
        hp._shades["space"]["resentment"] = 55
        hp._persist_locked()

    space_d = build_shade_dossier("space", hp=hp, parliament=parliament)
    fac = space_d["faction"]
    assert fac["bloc"] == "opposition"
    assert len(fac["active_sanctions"]) == 1
    assert len(fac["gremory_dossiers"]) == 1
    assert fac["cry_wolf_strikes"] >= 1
    assert fac["credibility"] < 100

    # Gremory sees dossiers she issued
    econ_after = build_shade_dossier("economy", hp=hp, parliament=parliament)
    assert len(econ_after["faction"]["gremory_dossiers"]) == 1


@pytest.mark.asyncio
async def test_dossier_recent_interactions_merges_and_sorts_cross_engines(tmp_path: Path) -> None:
    _bus, _opt, hp, conclave, parliament, autonomy = _make_stack(tmp_path)

    # 1. Conclave meeting
    mtg_res = await conclave.call_meeting(
        caller_id="reason",
        invitee_ids=["space", "time"],
        topic="Inspect dossier merge ordering",
        max_rounds=1,
    )
    mtg_id = mtg_res["id"]

    # 2. Edict with transfer_to -> reason
    hp.strip_authority("life", "tool_forge", transfer_to="reason", reason="reassign")

    # 3. Bill & complaint
    await parliament.propose_bill(
        "reason",
        title="Dossier Transparency Act",
        clause="Expose cross-engine ties in inspector.",
        effect_kind="general_statute",
        preset_votes={
            "reason": {"vote": "aye"},
            "time": {"vote": "aye"},
            "space": {"vote": "aye"},
            "life": {"vote": "nay"},
            "death": {"vote": "nay"},
            "economy": {"vote": "aye"},
        },
        auto_throne_review=False,
    )
    await parliament.file_complaint(
        "life",
        "reason",
        grievance="Logos received my transferred tool_forge authority.",
        auto_adjudicate=False,
    )

    # 4. Blackboard item
    autonomy.blackboard.post(
        "time",
        "Memory ranking verified",
        "Top highlights sorted by pinned and weight.",
        kind="handoff",
        target_shade_id="reason",
        related_meeting_id=mtg_id,
    )

    dossier = build_shade_dossier(
        "reason",
        hp=hp,
        parliament=parliament,
        conclave=conclave,
        autonomy=autonomy,
        limit_interactions=12,
    )
    kinds = {it["kind"] for it in dossier["recent_interactions"]}
    assert {"conclave", "edict", "bill", "complaint", "blackboard"}.issubset(kinds)

    # Reverse chronological order
    timestamps = [it["ts"] for it in dossier["recent_interactions"]]
    assert timestamps == sorted(timestamps, reverse=True)

    # Meeting ID preserved on conclave entry
    conclave_entries = [it for it in dossier["recent_interactions"] if it["kind"] == "conclave"]
    assert conclave_entries and conclave_entries[0]["meeting_id"] == mtg_id

    # Respect limit_interactions
    capped = build_shade_dossier(
        "reason",
        hp=hp,
        parliament=parliament,
        conclave=conclave,
        autonomy=autonomy,
        limit_interactions=2,
    )
    assert len(capped["recent_interactions"]) == 2


def test_dossier_graceful_degradation_without_optional_engines(tmp_path: Path) -> None:
    _bus, _opt, hp, _conclave, _parliament, _autonomy = _make_stack(tmp_path)
    dossier = build_shade_dossier("logos", hp=hp, parliament=None, conclave=None, autonomy=None)
    assert dossier["ok"] is True
    assert dossier["shade_id"] == "reason"
    assert len(dossier["relationships"]["peers"]) == 5
    assert dossier["faction"]["archetype"] == "Legalistic Architect"
    assert isinstance(dossier["recent_interactions"], list)


def test_api_shades_dossier_routes_aliases_400_503_and_no_shadowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, opt, hp, conclave, parliament, autonomy = _make_stack(tmp_path)
    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    try:
        state = SimpleNamespace(
            trust_mode="full_auto",
            active_thread_id="default",
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
            celestia_autonomy=autonomy,
        )
        wctx = WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            token_optimizer=opt,
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
            celestia_autonomy=autonomy,
            repo_root=tmp_path,
            web_dist_dir=Path(__file__).resolve().parent.parent / "web" / "dist",
        )
        client = TestClient(build_workbench_app(wctx))

        r_logos = client.get("/api/shades/logos/dossier")
        assert r_logos.status_code == 200
        j_logos = r_logos.json()
        assert j_logos["ok"] is True
        assert j_logos["shade_id"] == "reason"
        assert "memory_highlights" in j_logos
        assert "faction" in j_logos
        assert "relationships" in j_logos
        assert "recent_interactions" in j_logos

        r_ronova = client.get("/api/shades/ronova/dossier?limit_interactions=4")
        assert r_ronova.status_code == 200
        assert r_ronova.json()["shade_id"] == "death"
        assert len(r_ronova.json()["recent_interactions"]) <= 4

        r_bad = client.get("/api/shades/unknown_id/dossier")
        assert r_bad.status_code == 400
        assert r_bad.json()["ok"] is False

        # Ensure static /api/shades/* routes are not shadowed
        assert client.get("/api/shades/status").status_code == 200
        assert client.get("/api/shades/chronicle").status_code == 200
        assert client.get("/api/shades/parliament").status_code == 200

        # 503 when HeavenlyPrinciples is unavailable
        import core.web_server as ws_mod

        monkeypatch.setattr(ws_mod, "_get_heavenly_principles", lambda _wctx: None)
        r_503 = client.get("/api/shades/logos/dossier")
        assert r_503.status_code == 503
        assert r_503.json()["ok"] is False
    finally:
        mem.close()
