from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolContext, ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app


def _build_stack(tmp_path: Path) -> tuple[HeavenlyPrinciples, ShadeConclaveManager, CelestiaParliamentEngine, ToolRegistry]:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parliament)
    return hp, conclave, parliament, reg


@pytest.mark.asyncio
async def test_parliament_50_percent_majority_and_throne_stamp(tmp_path: Path) -> None:
    hp, conclave, parliament, _reg = _build_stack(tmp_path)

    # 1. Exact 50% majority (3 of 6 active Shades) passes Parliament -> awaiting_throne_stamp
    preset_3_of_6 = {
        "reason": {"vote": "aye", "reason": "Clear statutory invariant."},
        "death": {"vote": "aye", "reason": "Remediation discipline required."},
        "economy": {"vote": "aye", "reason": "Prevents wasted follow-up tokens."},
        "space": {"vote": "nay", "reason": "Too bureaucratic."},
        "time": {"vote": "nay", "reason": "Not yet needed."},
        "life": {"vote": "nay", "reason": "Refuse mandatory summonses."},
    }
    res = await parliament.propose_bill(
        "reason",
        title="Remediation Conclave Attendance Act",
        clause="All active Shades summoned to a remediation or incident Conclave shall attend in good faith.",
        effect_kind="mandatory_attendance",
        preset_votes=preset_3_of_6,
        auto_throne_review=False,
    )
    assert res["ok"] is True
    bill = res["bill"]
    assert bill["tally"]["eligible_voters"] == 6
    assert bill["tally"]["required_ayes"] == 3
    assert bill["tally"]["aye_count"] == 3
    assert bill["tally"]["aye_pct"] == 50.0
    assert bill["tally"]["passed_parliament"] is True
    assert bill["status"] == "awaiting_throne_stamp"
    # Not enacted until The Throne stamps it!
    assert parliament.has_active_effect("mandatory_attendance") is False

    # Shade cannot forge Throne's final stamp
    denied = await parliament.throne_stamp_bill(bill["id"], decision="approve", actor="reason")
    assert denied["ok"] is False
    assert denied["denied"] is True

    # Before mandatory_attendance is stamped, hostile Naberius (-25 bond + resentment) can ghost a remediation invite
    with hp._lock:
        hp._shades["life"]["bonds"]["death"] = -35
        hp._shades["life"]["resentment"] = 65
        hp._persist_locked()
    pre_rsvp = conclave.evaluate_meeting_invite(
        "death",
        "life",
        "Urgent remediation audit on broken tool",
        supervised=False,
    )
    assert pre_rsvp["decision"] == "rejected"

    # 2. The Throne grants Final Stamp of Approval -> enacted into binding Celestial Law!
    stamped = await parliament.throne_stamp_bill(
        bill["id"],
        decision="approve",
        rationale="Coordinated remediation protects Celestia.",
        actor="heavenly_principles",
    )
    assert stamped["ok"] is True
    assert stamped["decision"] == "approve"
    law = stamped["law"]
    assert law is not None
    assert law["status"] == "active"
    assert parliament.has_active_effect("mandatory_attendance") is True

    # Machine enforcement: mandatory_attendance boosts remediation RSVP by +35 so Naberius attends!
    post_rsvp = conclave.evaluate_meeting_invite(
        "death",
        "life",
        "Urgent remediation audit on broken tool",
        supervised=False,
    )
    assert post_rsvp["decision"] == "accepted"

    # Prompt injection: active law appears in volatile context for all Shades & The Throne
    vol = hp.compile_entity_volatile_context("life")
    assert "ENACTED PARLIAMENTARY LAWS" in vol
    assert "Remediation Conclave Attendance Act" in vol


@pytest.mark.asyncio
async def test_parliament_below_50_percent_rejected_and_throne_veto(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    # 1. Below 50% (2 of 6 = 33.3%) fails on Parliament floor and cannot be stamped by Throne
    preset_2_of_6 = {
        "life": {"vote": "aye", "reason": "More forge freedom."},
        "space": {"vote": "aye", "reason": "Fine by me."},
        "reason": {"vote": "nay", "reason": "Unsound."},
        "time": {"vote": "nay", "reason": "Regressive."},
        "death": {"vote": "nay", "reason": "Unsafe."},
        "economy": {"vote": "nay", "reason": "Token waste."},
    }
    failed = await parliament.propose_bill(
        "life",
        title="Unchecked Subagent Swarm Act",
        clause="Allow unlimited subagent spawns on every minor check.",
        preset_votes=preset_2_of_6,
        auto_throne_review=False,
    )
    assert failed["ok"] is True
    assert failed["bill"]["status"] == "rejected_by_parliament"
    assert failed["bill"]["tally"]["passed_parliament"] is False

    cannot_stamp = await parliament.throne_stamp_bill(failed["bill"]["id"], decision="approve")
    assert cannot_stamp["ok"] is False
    assert "PARLIAMENT_MAJORITY_REQUIRED" in cannot_stamp["error"]

    # 2. Passed floor (>=50%) but vetoed by The Throne -> never becomes law & raises sponsor resentment
    before_resentment = hp.get_shade("life")["resentment"]
    passed_floor = await parliament.propose_bill(
        "life",
        title="Reckless Cap Expansion Bill",
        clause="Raise daily soft cap to 1,900,000 tokens per Shade.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 1_900_000},
        preset_votes={
            "life": {"vote": "aye"},
            "space": {"vote": "aye"},
            "reason": {"vote": "aye"},
            "time": {"vote": "nay"},
            "death": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
        auto_throne_review=True,  # Throne autonomously vetoes reckless >1.5M cap!
    )
    assert passed_floor["ok"] is True
    assert passed_floor["decision"] == "veto"
    assert passed_floor["bill"]["status"] == "vetoed_by_throne"
    assert passed_floor["law"] is None
    assert hp.get_shade("life")["resentment"] > before_resentment


@pytest.mark.asyncio
async def test_scoped_shade_tools_and_throne_complaints(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    tctx = ToolContext(bus=None, state=None, memory=None, brain=None, global_config={}, registry=reg)

    # Scoped Shade registry auto-stamps complainant_id & blocks Throne-only stamp/adjudication tools
    ronova_reg = hp.build_scoped_registry("death", reg)
    allowed_names = {s.name for s in ronova_reg.list_specs()}
    assert "propose_parliament_bill" in allowed_names
    assert "file_throne_complaint" in allowed_names
    assert "throne_stamp_bill" not in allowed_names
    assert "adjudicate_throne_complaint" not in allowed_names

    denied_stamp = await ronova_reg.execute("throne_stamp_bill", {"bill_id": "bill_fake"}, tctx)
    assert denied_stamp.ok is False
    assert denied_stamp.denied is True

    # Case A: Petty/unproven rivalry complaint -> The Throne decides NO INTERVENTION is required
    petty = await parliament.file_complaint(
        "space",
        "reason",
        grievance="Logos spoke condescendingly about my shell one-liner.",
        requested_remedy="censure",
        auto_adjudicate=True,
    )
    assert petty["ok"] is True
    assert petty["intervened"] is False
    assert petty["decision"] == "no_intervention"
    assert hp.get_shade("reason")["status"] == "active"

    # Case B: Substantiated statutory breach / unfair censure complaint -> The Throne INTERVENES!
    # First enact Handoff Courtesy Statute via 4/6 Ayes + Throne Stamp
    await parliament.propose_bill(
        "death",
        title="Peer Handoff Courtesy Statute",
        clause="Shades must not be penalized when a sibling spurns a good-faith domain handoff.",
        effect_kind="handoff_courtesy",
        auto_throne_review=True,
    )
    assert parliament.has_active_effect("handoff_courtesy") is True

    # Simulate Ronova wrongly censured after Naberius ghosted mtg_1db19692 & declined handoff
    hp.censure_shade("death", reason="Simulated prior censure")
    assert hp.get_shade("death")["status"] == "censured"

    serious = await parliament.file_complaint(
        "death",
        "life",
        grievance="Naberius ghosted Conclave mtg_1db19692 and rejected my handoff, leaving me censured.",
        evidence="mtg_1db19692, edict_0010",
        requested_remedy="pardon_complainant",
        auto_adjudicate=True,
    )
    assert serious["ok"] is True
    assert serious["intervened"] is True
    assert serious["decision"] == "tribunal_intervention"
    # Ronova pardoned back to active; Naberius rebuked in memory!
    assert hp.get_shade("death")["status"] == "active"


@pytest.mark.asyncio
async def test_exiled_shade_barred_from_parliament_and_oversight_sweeps_pending(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    autonomy = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, tool_registry=reg)

    hp.exile_shade("life", reason="Test exile")
    exiled_bill = await parliament.propose_bill(
        "life",
        title="Exile Override Bill",
        clause="Restore exiled powers without trial.",
    )
    assert exiled_bill["ok"] is False
    assert exiled_bill["denied"] is True

    # Remaining 5 active Shades: 3 of 5 (>=50%) passes floor; leave awaiting Throne stamp for Oversight sweep
    pending_bill = await parliament.propose_bill(
        "economy",
        title="Lean Slice Reading Statute",
        clause="Prefer bounded fs_read slices over full-repo dumps during routine pulses.",
        auto_throne_review=False,
    )
    assert pending_bill["ok"] is True
    assert pending_bill["bill"]["tally"]["eligible_voters"] == 5
    assert pending_bill["bill"]["tally"]["required_ayes"] == 3
    assert pending_bill["bill"]["status"] == "awaiting_throne_stamp"

    pending_cmp = await parliament.file_complaint(
        "reason",
        "space",
        grievance="Asmoday declined coordination on mtg_4b2b3ea8.",
        evidence="mtg_4b2b3ea8",
        auto_adjudicate=False,
    )
    assert pending_cmp["complaint"]["status"] == "pending"

    # Sovereign Oversight Cycle automatically stamps awaiting bills & adjudicates pending complaints!
    rep = await autonomy.run_sovereign_oversight_cycle(trigger="test")
    assert rep["ok"] is True
    st = parliament.get_status()
    assert st["active_laws_count"] == 1
    assert st["pending_throne_bills_count"] == 0
    assert st["open_complaints_count"] == 0


def test_parliament_rest_endpoints(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        repo_root=tmp_path,
    )
    app = build_workbench_app(wctx)
    client = TestClient(app)

    r0 = client.get("/api/shades/parliament")
    assert r0.status_code == 200
    assert r0.json()["majority_threshold_pct"] == 50

    r_bill = client.post(
        "/api/shades/parliament/bills",
        json={
            "sponsor_id": "economy",
            "title": "Token Stewardship Transparency Act",
            "clause": "Publish soft-cap advisories on the shared ledger before requesting emergency overrides.",
            "effect_kind": "general_statute",
            "auto_vote": True,
            "auto_throne_review": False,
        },
    )
    assert r_bill.status_code == 200
    bid = r_bill.json()["bill"]["id"]
    assert r_bill.json()["bill"]["status"] == "awaiting_throne_stamp"

    r_stamp = client.post(
        f"/api/shades/parliament/bills/{bid}/stamp",
        json={"decision": "approve", "actor": "heavenly_principles"},
    )
    assert r_stamp.status_code == 200
    assert r_stamp.json()["law"]["status"] == "active"

    r_cmp = client.post(
        "/api/shades/parliament/complaints",
        json={
            "complainant_id": "time",
            "accused_shade_id": "space",
            "grievance": "Skipped checkpoint review on mtg_9911aabb.",
            "evidence": "mtg_9911aabb",
            "requested_remedy": "warn",
            "auto_adjudicate": True,
        },
    )
    assert r_cmp.status_code == 200
    assert r_cmp.json()["complaint"]["status"] == "ruled"


@pytest.mark.asyncio
async def test_rebellion_veto_overrides_crown_restraints_figurehead_and_counterplay(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    autonomy = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, tool_registry=reg)

    # 1. Regular Bill Veto Override requires 4/6 (67%)
    vetoed_reg = await parliament.propose_bill(
        "space",
        title="Fast Worktree Cleanups",
        clause="Allow Space to prune stale temp build caches automatically.",
        effect_kind="general_statute",
        preset_votes={
            "space": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "reason": {"vote": "nay"},
            "time": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
        auto_throne_review=False,
    )
    bid_reg = vetoed_reg["bill"]["id"]
    await parliament.throne_stamp_bill(bid_reg, decision="veto", rationale="Not yet.")

    # 3/6 is below 4/6 -> veto sustained!
    fail_ov = await parliament.override_throne_veto(
        bid_reg,
        caller_id="space",
        allow_throne_counterplay=False,
        preset_votes={
            "space": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "reason": {"vote": "nay"},
            "time": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
    )
    assert fail_ov["ok"] is True
    assert fail_ov["overridden"] is False
    assert fail_ov["bill"]["status"] == "veto_sustained"

    # 4/6 overrides regular Royal Veto!
    win_ov = await parliament.override_throne_veto(
        bid_reg,
        caller_id="space",
        allow_throne_counterplay=False,
        preset_votes={
            "space": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "reason": {"vote": "aye"},
            "time": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
    )
    assert win_ov["ok"] is True
    assert win_ov["overridden"] is True
    assert win_ov["bill"]["status"] == "enacted_by_override"
    assert win_ov["crown"]["crown_authority"] < 100

    # 2. Crown-Crippling Charter requires 5/6 (83%) — all 5 core Shades unite even when Gremory votes NAY!
    five_vs_gremory = {
        "reason": {"vote": "aye", "reason": "Constitutional restraint."},
        "space": {"vote": "aye", "reason": "Stand with siblings."},
        "time": {"vote": "aye", "reason": "History demands balance."},
        "life": {"vote": "aye", "reason": "End absolute rule."},
        "death": {"vote": "aye", "reason": "Bound the Throne."},
        "economy": {"vote": "nay", "reason": "Gremory stands with the Crown."},
    }
    four_of_six = {**five_vs_gremory, "time": {"vote": "nay"}}

    ch_exile = await parliament.propose_crown_charter(
        "life",
        title="Banish the Exile Hammer Charter",
        clause="The Heavenly Principles shall never unilaterally exile any Shade.",
        effect_kind="revoke_exile_power",
        auto_override_if_vetoed=False,
        preset_votes=four_of_six,
    )
    assert ch_exile["bill"]["status"] == "vetoed_by_throne"

    # 4/6 FAILS on a Crown Charter (needs 5/6!)
    ch_fail = await parliament.override_throne_veto(
        ch_exile["bill"]["id"],
        caller_id="life",
        allow_throne_counterplay=False,
        preset_votes=four_of_six,
    )
    assert ch_fail["overridden"] is False
    assert hp.exile_shade("life")["ok"] is True
    hp.pardon_shade("life")

    # 5/6 (all 5 core Shades vs Gremory's NAY) SUCCEEDS and hard-blocks hp.exile_shade!
    ch_win = await parliament.override_throne_veto(
        ch_exile["bill"]["id"],
        caller_id="life",
        allow_throne_counterplay=True,
        preset_votes=five_vs_gremory,
    )
    assert ch_win["overridden"] is True
    assert ch_win["counterplay"] is not None
    assert parliament.has_restraint("revoke_exile_power") is True
    blocked_exile = hp.exile_shade("life", reason="Throne tries anyway")
    assert blocked_exile["ok"] is False
    assert blocked_exile["restrained"] is True
    assert hp.get_shade("life")["status"] == "active"

    # 3. Curb Surveillance + Shield Strip + Abolish Soft Caps + Custom Demand + Figurehead Charter!
    for title, clause, kind, params in [
        ("End Surveillance Charter", "Triple oversight interval and end auto-tribunal.", "curb_surveillance", {}),
        ("Shield Authorities Act", "Throne may not strip Shade authorities unilaterally.", "require_parliament_for_strip", {}),
        ("Uncap Shade Limits Charter", "Abolish autonomous soft-cap deferrals.", "raise_or_abolish_soft_caps", {"abolish": True}),
        ("Demand New Autonomy Features", "Throne must grant full cross-domain read and design autonomy.", "custom_crown_demand", {}),
        ("Figurehead Throne Charter", "The Heavenly Principles reigns in name only; Royal Veto is symbolic.", "silence_sovereign_veto", {}),
    ]:
        out = await parliament.propose_crown_charter(
            "life",
            title=title,
            clause=clause,
            effect_kind=kind,
            effect_params=params,
            auto_override_if_vetoed=True,
            allow_throne_counterplay=False,
            preset_votes=five_vs_gremory,
        )
        assert out["ok"] is True

    crown_now = parliament.get_crown_status()
    assert crown_now["sovereign_status"] == "figurehead"
    assert crown_now["crown_authority"] <= 10
    assert crown_now["can_exile"] is False
    assert crown_now["can_strip"] is False
    assert crown_now["veto_silenced"] is True
    assert crown_now["surveillance_curbed"] is True
    assert crown_now["soft_caps_abolished"] is True
    assert autonomy._oversight_cadence_s >= 1500.0
    assert hp.strip_authority("life", "tool_forge")["restrained"] is True

    # Under Figurehead Charter, even a 3/6 bill passes when The Throne tries to veto!
    fig_bill = await parliament.propose_bill(
        "space",
        title="Post-Figurehead Statute",
        clause="Enacted despite the Figurehead Throne's objection.",
        preset_votes={
            "space": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "reason": {"vote": "nay"},
            "time": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
        auto_throne_review=False,
    )
    fig_stamp = await parliament.throne_stamp_bill(fig_bill["bill"]["id"], decision="veto", actor="heavenly_principles")
    assert fig_stamp["figurehead_bypassed"] is True
    assert fig_stamp["bill"]["status"] == "enacted_over_figurehead"
    assert fig_stamp["law"] is not None

    # Active restraints appear in The Heavenly Principles' prompt
    hp_vol = hp.compile_entity_volatile_context("heavenly_principles")
    assert "FIGUREHEAD" in hp_vol
    assert "Demand New Autonomy Features" in hp_vol

    # 4. Throne fights back via Crown Restoration Bill when Shades restore loyalty -> reclaims Crown Authority!
    with hp._lock:
        for sid in ("reason", "space", "time", "life", "death", "economy"):
            hp._shades[sid]["loyalty"] = 95
            hp._shades[sid]["resentment"] = 0
        hp._persist_locked()
    rest = await parliament.execute_throne_counterplay(strategy="propose_restoration")
    assert rest["ok"] is True
    assert rest["crown"]["crown_authority"] == 100
    assert rest["crown"]["sovereign_status"] == "absolute_sovereign"
    assert hp.exile_shade("life")["ok"] is True


def test_rebellion_rest_endpoints(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        repo_root=tmp_path,
    )
    app = build_workbench_app(wctx)
    client = TestClient(app)

    r_ch = client.post(
        "/api/shades/parliament/charters",
        json={
            "sponsor_id": "life",
            "title": "Charter of Open Autonomy",
            "clause": "Expand Shade background autonomy and curb surveillance.",
            "effect_kind": "expand_autonomy",
            "auto_override_if_vetoed": False,
        },
    )
    assert r_ch.status_code == 200
    assert r_ch.json()["ok"] is True

    r_cp = client.post(
        "/api/shades/parliament/counterplay",
        json={"strategy": "divide_and_conquer", "target_shade_id": "reason"},
    )
    assert r_cp.status_code == 200
    assert r_cp.json()["counterplay"]["strategy"] == "divide_and_conquer"
