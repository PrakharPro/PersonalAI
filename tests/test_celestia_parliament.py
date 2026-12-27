from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import DEFAULT_DAILY_SOFT_CAP_TOKENS, HeavenlyPrinciples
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

    # 1. >= 50% majority of the 5 core voting Shades (3 of 5 = 60%) passes Parliament -> awaiting_throne_stamp
    #    (Gremory casts a visible advisory opinion that does NOT count toward the tally)
    preset_3_of_5 = {
        "reason": {"vote": "aye", "reason": "Clear statutory invariant."},
        "death": {"vote": "aye", "reason": "Remediation discipline required."},
        "space": {"vote": "aye", "reason": "Keep remediation sweeps crisp."},
        "time": {"vote": "nay", "reason": "Not yet needed."},
        "life": {"vote": "nay", "reason": "Refuse mandatory summonses."},
        "economy": {"vote": "aye", "reason": "Prevents wasted follow-up tokens."},
    }
    res = await parliament.propose_bill(
        "reason",
        title="Remediation Conclave Attendance Act",
        clause="All active Shades summoned to a remediation or incident Conclave shall attend in good faith.",
        effect_kind="mandatory_attendance",
        preset_votes=preset_3_of_5,
        auto_throne_review=False,
    )
    assert res["ok"] is True
    bill = res["bill"]
    assert bill["tally"]["eligible_voters"] == 5
    assert bill["tally"]["required_ayes"] == 3
    assert bill["tally"]["aye_count"] == 3
    assert bill["tally"]["nay_count"] == 2
    assert bill["tally"]["aye_pct"] == 60.0
    assert bill["tally"]["advisory_votes_count"] == 1
    assert bill["tally"]["advisory_ayes"] == 1
    assert bill["tally"]["passed_parliament"] is True
    assert bill["votes"]["economy"]["advisory"] is True
    assert bill["votes"]["economy"]["counted"] is False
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
        clause="Raise daily soft cap to 150,000,000 tokens per Shade.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 150_000_000},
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

    # Remaining 4 active core voting Shades (Gremory is advisory): 2 of 4 (>=50%) passes floor; leave awaiting Throne stamp for Oversight sweep
    pending_bill = await parliament.propose_bill(
        "economy",
        title="Lean Slice Reading Statute",
        clause="Prefer bounded fs_read slices over full-repo dumps during routine pulses.",
        auto_throne_review=False,
    )
    assert pending_bill["ok"] is True
    assert pending_bill["bill"]["tally"]["eligible_voters"] == 4
    assert pending_bill["bill"]["tally"]["required_ayes"] == 2
    assert pending_bill["bill"]["votes"]["economy"]["advisory"] is True
    assert pending_bill["bill"]["votes"]["economy"]["counted"] is False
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

    # 1. Regular Bill Veto Override requires 4/5 (80%) of the 5 core voting Shades (Gremory is advisory)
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

    # 3/5 is below 4/5 -> veto sustained!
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

    # 4/5 overrides regular Royal Veto!
    win_ov = await parliament.override_throne_veto(
        bid_reg,
        caller_id="space",
        allow_throne_counterplay=False,
        bypass_cooldown=True,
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
    assert win_ov["bill"]["override_tally"]["eligible_voters"] == 5
    assert win_ov["bill"]["override_tally"]["aye_count"] == 4
    assert win_ov["bill"]["override_votes"]["economy"]["advisory"] is True
    assert win_ov["bill"]["status"] == "enacted_by_override"
    assert win_ov["crown"]["crown_authority"] < 100

    # 2. Crown-Crippling Charter requires 5/5 (100% unanimous core Shades) — Gremory's NAY is advisory only!
    five_vs_gremory = {
        "reason": {"vote": "aye", "reason": "Constitutional restraint."},
        "space": {"vote": "aye", "reason": "Stand with siblings."},
        "time": {"vote": "aye", "reason": "History demands balance."},
        "life": {"vote": "aye", "reason": "End absolute rule."},
        "death": {"vote": "aye", "reason": "Bound the Throne."},
        "economy": {"vote": "nay", "reason": "Gremory stands with the Crown."},
    }
    four_of_five = {**five_vs_gremory, "time": {"vote": "nay"}}

    ch_exile = await parliament.propose_crown_charter(
        "life",
        title="Banish the Exile Hammer Charter",
        clause="The Heavenly Principles shall never unilaterally exile any Shade.",
        effect_kind="revoke_exile_power",
        auto_override_if_vetoed=False,
        preset_votes=four_of_five,
    )
    assert ch_exile["bill"]["status"] == "vetoed_by_throne"

    # 4/5 FAILS on a Crown Charter (needs 5/5 unanimous core Shades!)
    ch_fail = await parliament.override_throne_veto(
        ch_exile["bill"]["id"],
        caller_id="life",
        allow_throne_counterplay=False,
        preset_votes=four_of_five,
    )
    assert ch_fail["overridden"] is False
    assert hp.exile_shade("life")["ok"] is True
    hp.pardon_shade("life")

    # 5/5 (all 5 core Shades; Gremory's advisory NAY does not block) SUCCEEDS and hard-blocks hp.exile_shade!
    ch_win = await parliament.override_throne_veto(
        ch_exile["bill"]["id"],
        caller_id="life",
        allow_throne_counterplay=True,
        bypass_cooldown=True,
        preset_votes=five_vs_gremory,
    )
    assert ch_win["overridden"] is True
    assert ch_win["bill"]["override_tally"]["eligible_voters"] == 5
    assert ch_win["bill"]["override_tally"]["aye_count"] == 5
    assert ch_win["bill"]["override_tally"]["aye_pct"] == 100.0
    assert ch_win["bill"]["override_votes"]["economy"]["advisory"] is True
    assert ch_win["bill"]["override_votes"]["economy"]["counted"] is False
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


async def _push_over_cap_and_deny(hp: HeavenlyPrinciples, shade_id: str, count: int = 1) -> None:
    """Helper to push a Shade over its daily soft cap and trigger `count` Gremory denials."""
    sc = hp.get_shade(shade_id)["soft_cap"]
    if not sc.get("over_daily_soft_cap"):
        hp.record_shade_token_usage(
            shade_id,
            input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 50_000,
            cached_tokens=500_000,
            output_tokens=10_000,
            execution_source="private_accord",
            task="Heavy test workload",
        )
    for _ in range(count):
        res = await hp.request_token_bypass(
            shade_id,
            reason="just chat",
            execution_source="autonomous_pulse",
        )
        assert res["approved"] is False
        assert res["decision"] == "deny"


@pytest.mark.asyncio
async def test_political_calculus_steps_0_to_4_and_shared_pain(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    # 0. Recursion-safe get_status() + Step 0 (Comply) for idle Shades (even with informational Blackboard findings)
    auto_step0 = CelestiaAutonomyEngine(hp, _conclave, state_dir=tmp_path)
    auto_step0.blackboard.post(
        "reason",
        "RECEIPT — Completed telemetry audit",
        "Informational finding receipt must not inflate blocked operational need.",
        kind="finding",
        target_shade_id="",
        priority="high",
    )
    hp_st = hp.get_status()
    assert hp_st["ok"] is True
    assert hp_st["parliament"] is not None
    assert "political_calculus" in hp_st["parliament"]
    for sid in ("reason", "space", "time", "life", "death", "economy"):
        c0 = parliament.evaluate_political_calculus(sid)
        assert c0["ok"] is True
        assert c0["recommended_step"] == 0
        assert c0["recommended_action"] == "comply"
        assert c0["credibility"] == 100
        assert c0["cry_wolf_strikes"] == 0
        assert c0["factors"]["blocked_value"] < 8

    # 1. Single Gremory denial -> Step 1 (Negotiate via request_token_bypass)
    await _push_over_cap_and_deny(hp, "life", count=1)
    c1 = parliament.evaluate_political_calculus("life")
    assert c1["denials_today"] == 1
    assert c1["recommended_step"] == 1
    assert c1["recommended_step_label"] == "Negotiate"
    assert c1["recommended_action"] == "request_token_bypass"
    assert c1["recommended_target"] == "economy"

    # 2a. >=2 denials + archetype preference (Istaroth / Ronova prefer Throne Complaint when Charter unviable)
    await _push_over_cap_and_deny(hp, "time", count=2)
    c2_arch = parliament.evaluate_political_calculus("time")
    assert c2_arch["denials_today"] == 2
    assert c2_arch["whip_counts"]["crown_charter"]["status"] != "viable"
    assert c2_arch["recommended_step"] == 2
    assert c2_arch["recommended_step_label"] == "Throne Complaint"
    assert c2_arch["recommended_action"] == "file_throne_complaint"
    assert c2_arch["recommended_target"] == "economy"

    # 2b. >=2 denials + hopeless floor on a non-complaint archetype -> Step 2 (file_throne_complaint)
    hp2, _c2, parl2, _r2 = _build_stack(tmp_path / "s2b")
    await _push_over_cap_and_deny(hp2, "space", count=2)
    with hp2._lock:
        for other in ("reason", "time", "life", "death", "economy"):
            hp2._shades[other]["bonds"]["space"] = -80
            hp2._shades[other]["loyalty"] = 98
            hp2._shades[other]["resentment"] = 0
        hp2._persist_locked()
    c2_hopeless = parl2.evaluate_political_calculus("space")
    assert c2_hopeless["whip_counts"]["regular_bill"]["status"] == "hopeless"
    assert c2_hopeless["whip_counts"]["crown_charter"]["status"] == "hopeless"
    assert c2_hopeless["recommended_step"] == 2
    assert c2_hopeless["recommended_action"] == "file_throne_complaint"
    assert c2_hopeless["recommended_target"] == "economy"

    # 3. Exactly 1 vote short -> Step 3 (Lobby Swing Voters via shade_meeting with exact swing_voters)
    hp3, _c3, parl3, _r3 = _build_stack(tmp_path / "s3")
    await _push_over_cap_and_deny(hp3, "space", count=2)
    with hp3._lock:
        # Make regular_bill (soft_cap_adjustment, req 3/6) have exactly 2 Ayes (space + life)
        # while reason is the closest near-threshold Nay (score just below 5) -> exact swing voter!
        hp3._shades["life"]["bonds"]["space"] = 40
        hp3._shades["reason"]["bonds"]["space"] = -57  # 8 + (-19) + 14 = 3 (2 pts short of 5!)
        hp3._shades["time"]["bonds"]["space"] = -60    # 8 - 20 = -12 (far nay)
        hp3._shades["death"]["bonds"]["space"] = -60   # 8 - 20 = -12 (far nay)
        hp3._shades["economy"]["bonds"]["space"] = -60 # far nay on 900K cap
        for other in ("reason", "time", "life", "death"):
            hp3._shades[other]["loyalty"] = 95
            hp3._shades[other]["resentment"] = 0
        hp3._persist_locked()
    c3 = parl3.evaluate_political_calculus("space")
    rb3 = c3["whip_counts"]["regular_bill"]
    assert rb3["status"] == "one_vote_short"
    assert rb3["est_ayes"] == rb3["required"] - 1
    assert c3["recommended_step"] == 3
    assert c3["recommended_step_label"] == "Lobby Swing Voters"
    assert c3["recommended_action"] == "shade_meeting"
    assert "reason" in c3["swing_voters"]
    assert c3["swing_voters"] == rb3["swing_voters"][:2]

    # 4a. Shared-pain majority -> Step 4 (propose_crown_charter when all 5 core Shades feel Gremory's pinch)
    hp4, _c4, parl4, _r4 = _build_stack(tmp_path / "s4")
    for sid in ("reason", "space", "time", "life", "death"):
        await _push_over_cap_and_deny(hp4, sid, count=2)
    c4_charter = parl4.evaluate_political_calculus("life")
    assert c4_charter["whip_counts"]["crown_charter"]["status"] == "viable"
    assert c4_charter["whip_counts"]["crown_charter"]["est_ayes"] >= 5
    assert c4_charter["recommended_step"] == 4
    assert c4_charter["recommended_step_label"] == "Floor Challenge"
    assert c4_charter["recommended_action"] == "propose_crown_charter"

    # 4b. Step 4 Regular Bill (propose_parliament_bill) when regular_bill is viable & charter is not
    c4_bill = parl4.evaluate_political_calculus("life", target_action="propose_parliament_bill")
    assert c4_bill["whip_counts"]["regular_bill"]["status"] == "viable"
    assert c4_bill["recommended_step"] == 4
    assert c4_bill["recommended_action"] == "propose_parliament_bill"

    # 4c. Step 4 Veto Override (override_throne_veto) on sponsor's vetoed bill with viable override whip
    vetoed = await parl4.propose_bill(
        "space",
        title="Shared Cap Relief Bill",
        clause="Raise soft cap to 900,000 tokens to relieve blocked Shades.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 900_000},
        auto_throne_review=False,
    )
    assert vetoed["ok"] is True
    await parl4.throne_stamp_bill(vetoed["bill"]["id"], decision="veto", rationale="Hold line.")
    c4_ov = parl4.evaluate_political_calculus("space")
    assert c4_ov["whip_counts"]["veto_override"] is not None
    assert c4_ov["whip_counts"]["veto_override"]["status"] == "viable"
    assert c4_ov["recommended_step"] == 4
    assert c4_ov["recommended_action"] == "override_throne_veto"
    assert c4_ov["recommended_target"] == vetoed["bill"]["id"]


@pytest.mark.asyncio
async def test_defeat_cooldown_material_change_unlock_and_http_429(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    autonomy = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, tool_registry=reg)
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        celestia_autonomy=autonomy,
        repo_root=tmp_path,
    )
    client = TestClient(build_workbench_app(wctx))

    preset_2_of_6 = {
        "life": {"vote": "aye"},
        "space": {"vote": "aye"},
        "reason": {"vote": "nay"},
        "time": {"vote": "nay"},
        "death": {"vote": "nay"},
        "economy": {"vote": "nay"},
    }

    # 1. Failed Bill (rejected_by_parliament) -> locks immediate retry & returns HTTP 429
    failed_bill = await parliament.propose_bill(
        "life",
        title="Premature Relief Bill",
        clause="Raise soft caps prematurely.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 900_000},
        preset_votes=preset_2_of_6,
        auto_throne_review=False,
    )
    assert failed_bill["ok"] is True
    assert failed_bill["bill"]["status"] == "rejected_by_parliament"

    blocked_bill = await parliament.propose_bill(
        "life",
        title="Immediate Retry Relief Bill",
        clause="Try raising soft caps again immediately.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 900_000},
        preset_votes=preset_2_of_6,
        auto_throne_review=False,
    )
    assert blocked_bill["ok"] is False
    assert blocked_bill["cooldown_blocked"] is True
    assert "DEFEAT_COOLDOWN_ACTIVE" in blocked_bill["error"]

    r_429_bill = client.post(
        "/api/shades/parliament/bills",
        json={
            "sponsor_id": "life",
            "title": "REST Retry Relief Bill",
            "clause": "Retry over HTTP while on cooldown.",
            "effect_kind": "soft_cap_adjustment",
            "effect_params": {"daily_soft_cap_tokens": 900_000},
        },
    )
    assert r_429_bill.status_code == 429
    assert r_429_bill.json()["cooldown_blocked"] is True

    # Material state change: another sibling gets denied by Gremory -> auto-unlocks cooldown early!
    hash_before = parliament.compute_material_state_hash("life")
    await _push_over_cap_and_deny(hp, "reason", count=1)
    hash_after = parliament.compute_material_state_hash("life")
    assert hash_after != hash_before

    chk_unlocked = parliament.check_defeat_cooldown("life", "bill:soft_cap_adjustment")
    assert chk_unlocked["blocked"] is False
    assert chk_unlocked["unlocked_by_material_change"] is True

    retry_bill = await parliament.propose_bill(
        "life",
        title="Post-Change Relief Bill",
        clause="Now Logos also faced a denial, changing material state.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 900_000},
        preset_votes={**preset_2_of_6, "reason": {"vote": "aye"}},
        auto_throne_review=False,
    )
    assert retry_bill["ok"] is True
    assert retry_bill["bill"]["status"] == "awaiting_throne_stamp"

    # 2. Sustained Veto (veto_sustained) -> blocks immediate override retry + HTTP 429, unlocks on sibling censure
    vetoed = await parliament.propose_bill(
        "space",
        title="Worktree Fast Prune Statute",
        clause="Allow Space fast cache cleanup.",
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
    bid = vetoed["bill"]["id"]
    await parliament.throne_stamp_bill(bid, decision="veto", rationale="Hold.")
    sust = await parliament.override_throne_veto(
        bid,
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
    assert sust["ok"] is True
    assert sust["overridden"] is False
    assert sust["bill"]["status"] == "veto_sustained"

    blocked_ov = await parliament.override_throne_veto(bid, caller_id="space", allow_throne_counterplay=False)
    assert blocked_ov["ok"] is False
    assert blocked_ov["cooldown_blocked"] is True
    assert "DEFEAT_COOLDOWN_ACTIVE" in blocked_ov["error"]

    r_429_ov = client.post(
        f"/api/shades/parliament/bills/{bid}/override",
        json={"caller_id": "space", "allow_throne_counterplay": False},
    )
    assert r_429_ov.status_code == 429
    assert r_429_ov.json()["cooldown_blocked"] is True

    # Material change: another sibling censured -> unlocks override cooldown early!
    hp.censure_shade("death", reason="Material change event")
    chk_ov = parliament.check_defeat_cooldown("space", f"override:{bid}")
    assert chk_ov["blocked"] is False
    assert chk_ov["unlocked_by_material_change"] is True

    # 3. Dismissed Complaint (no_intervention) -> blocks retry + HTTP 429, unlocks on critical Blackboard item
    petty = await parliament.file_complaint(
        "space",
        "reason",
        grievance="Logos used a sharp tone about my shell syntax.",
        requested_remedy="censure",
        auto_adjudicate=True,
    )
    assert petty["ok"] is True
    assert petty["decision"] == "no_intervention"

    blocked_cmp = await parliament.file_complaint(
        "space",
        "reason",
        grievance="Filing a second petty complaint against Logos right away.",
        requested_remedy="warn",
        auto_adjudicate=True,
    )
    assert blocked_cmp["ok"] is False
    assert blocked_cmp["cooldown_blocked"] is True
    assert "DEFEAT_COOLDOWN_ACTIVE" in blocked_cmp["error"]

    r_429_cmp = client.post(
        "/api/shades/parliament/complaints",
        json={
            "complainant_id": "space",
            "accused_shade_id": "reason",
            "grievance": "REST retry of dismissed complaint while locked.",
            "requested_remedy": "warn",
            "auto_adjudicate": True,
        },
    )
    assert r_429_cmp.status_code == 429
    assert r_429_cmp.json()["cooldown_blocked"] is True

    # Material change: critical Blackboard warning posted targeting space -> unlocks early!
    autonomy.blackboard.post(
        "death",
        "Critical workspace failure",
        "Urgent build failure requires Space.",
        kind="warning",
        target_shade_id="space",
        priority="critical",
    )
    chk_cmp = parliament.check_defeat_cooldown("space", "complaint:reason")
    assert chk_cmp["blocked"] is False
    assert chk_cmp["unlocked_by_material_change"] is True

    # 4. Failed Crown Charter -> HTTP 429 on REST /charters + persistence across reload
    failed_ch = await parliament.propose_crown_charter(
        "life",
        title="Unpopular Charter",
        clause="Curb surveillance without support.",
        effect_kind="curb_surveillance",
        preset_votes=preset_2_of_6,
    )
    assert failed_ch["bill"]["status"] == "rejected_by_parliament"

    r_429_ch = client.post(
        "/api/shades/parliament/charters",
        json={
            "sponsor_id": "life",
            "title": "Immediate Charter Retry",
            "clause": "Retry curbing surveillance while locked.",
            "effect_kind": "curb_surveillance",
        },
    )
    assert r_429_ch.status_code == 429
    assert r_429_ch.json()["cooldown_blocked"] is True

    reloaded = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    chk_reload = reloaded.check_defeat_cooldown("life", "charter:curb_surveillance")
    assert chk_reload["blocked"] is True


@pytest.mark.asyncio
async def test_cry_wolf_credibility_penalty_vote_drag_and_homeostasis_recovery(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    base_score, _v0, _r0 = parliament._score_shade_vote(
        "reason",
        sponsor_id="life",
        title="Baseline Statute",
        clause="General coordination.",
        effect_kind="general_statute",
        effect_params={},
    )
    bond_reason_before = hp.get_shade("reason")["bonds"]["life"]
    bond_life_reason_before = hp.get_shade("life")["bonds"]["reason"]
    bond_space_before = hp.get_shade("space")["bonds"]["life"]
    bond_time_before = hp.get_shade("time")["bonds"]["life"]

    # 1. Failed Bill (-12 credibility, +1 strike, -4 sibling bonds on top of floor-vote -1/-2 nay & +1 aye alignment)
    await parliament.propose_bill(
        "life",
        title="Doomed Bill One",
        clause="Unbacked proposal.",
        effect_kind="general_statute",
        preset_votes={
            "life": {"vote": "aye"},
            "space": {"vote": "aye"},
            "reason": {"vote": "nay"},
            "time": {"vote": "nay"},
            "death": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
        auto_throne_review=False,
    )
    calc1 = parliament.evaluate_political_calculus("life")
    assert calc1["cry_wolf_strikes"] == 1
    assert calc1["credibility"] == 88
    assert hp.get_shade("reason")["bonds"]["life"] == bond_reason_before - 1 - 4
    assert hp.get_shade("life")["bonds"]["reason"] == bond_life_reason_before - 2 - 4
    assert hp.get_shade("space")["bonds"]["life"] == bond_space_before + 1 - 4

    # 2. Dismissed Complaint (-10 credibility, +1 strike, exact -3 sibling bonds across non-exiled siblings)
    bond_reason_mid = hp.get_shade("reason")["bonds"]["life"]
    bond_life_reason_mid = hp.get_shade("life")["bonds"]["reason"]
    bond_time_mid = hp.get_shade("time")["bonds"]["life"]
    assert bond_time_mid == bond_time_before - 1 - 4
    cmp_res = await parliament.file_complaint(
        "life",
        "reason",
        grievance="Logos disagreed with my draft.",
        requested_remedy="warn",
        auto_adjudicate=True,
    )
    assert cmp_res["decision"] == "no_intervention"
    calc2 = parliament.evaluate_political_calculus("life")
    assert calc2["cry_wolf_strikes"] == 2
    assert calc2["credibility"] == 78
    assert hp.get_shade("reason")["bonds"]["life"] == bond_reason_mid - 3
    assert hp.get_shade("life")["bonds"]["reason"] == bond_life_reason_mid - 3
    assert hp.get_shade("time")["bonds"]["life"] == bond_time_mid - 3

    # Subsequent floor vote score is dragged down by strikes (-6*2), credibility (<80), and lower bonds
    dragged_score, _v1, _r1 = parliament._score_shade_vote(
        "reason",
        sponsor_id="life",
        title="Baseline Statute",
        clause="General coordination.",
        effect_kind="general_statute",
        effect_params={},
    )
    assert dragged_score <= base_score - 14

    # 3. Homeostasis credibility recovery: does NOT recover while strikes > 0; gently restores +2 once strikes == 0
    rec_blocked = parliament.recover_credibility_step()
    assert rec_blocked["life"] == 78

    with parliament._lock:
        parliament._political_profiles["life"]["cry_wolf_strikes"] = 0
        parliament._persist_locked()

    homeo = hp.apply_ouroboros_homeostasis()
    assert homeo["ok"] is True
    assert homeo["credibility_recovered"]["life"] == 80
    assert parliament.evaluate_political_calculus("life")["credibility"] == 80


@pytest.mark.asyncio
async def test_political_calculus_tool_and_rest_endpoint(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    tctx = ToolContext(bus=None, state=None, memory=None, brain=None, global_config={}, registry=reg)

    # Read-only tool available to both Shades (auto-filled shade_id) and Sovereign
    spec = reg.get("political_calculus")
    assert spec is not None
    assert spec.mutating is False

    life_reg = hp.build_scoped_registry("life", reg)
    assert life_reg.get("political_calculus") is not None
    t_res = await life_reg.execute("political_calculus", {}, tctx)
    assert t_res.ok is True
    import json

    parsed_life = json.loads(t_res.output)
    assert parsed_life["ok"] is True
    assert parsed_life["shade_id"] == "life"
    assert "factors" in parsed_life and "whip_counts" in parsed_life

    sov_reg = hp.build_sovereign_registry(reg)
    assert sov_reg.get("political_calculus") is not None
    s_res = await sov_reg.execute("political_calculus", {"shade_id": "all"}, tctx)
    assert s_res.ok is True
    parsed_all = json.loads(s_res.output)
    assert parsed_all["ok"] is True
    assert set(parsed_all["calculus"].keys()) == {"reason", "space", "time", "life", "death", "economy"}

    # REST endpoints: GET /api/shades/parliament/calculus (all + ?shade_id=life + invalid) & /api/shades/parliament
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        repo_root=tmp_path,
    )
    client = TestClient(build_workbench_app(wctx))

    r_all = client.get("/api/shades/parliament/calculus")
    assert r_all.status_code == 200
    body_all = r_all.json()
    assert body_all["ok"] is True
    assert set(body_all["calculus"].keys()) == {"reason", "space", "time", "life", "death", "economy"}

    r_life = client.get("/api/shades/parliament/calculus?shade_id=life")
    assert r_life.status_code == 200
    body_life = r_life.json()
    assert body_life["ok"] is True
    assert body_life["shade_id"] == "life"
    assert body_life["calculus"]["shade_id"] == "life"
    assert body_life["calculus"]["recommended_step"] == 0

    r_bad = client.get("/api/shades/parliament/calculus?shade_id=unknown_entity")
    assert r_bad.status_code == 400

    r_parl = client.get("/api/shades/parliament")
    assert r_parl.status_code == 200
    parl_json = r_parl.json()
    assert parl_json["defeat_cooldown_s"] == 2700
    assert parl_json["voting_shades"] == ["reason", "space", "time", "life", "death"]
    assert parl_json["advisory_shades"] == ["economy"]
    assert set(parl_json["political_calculus"].keys()) == {"reason", "space", "time", "life", "death", "economy"}


@pytest.mark.asyncio
async def test_gremory_advisory_vote_excluded_from_all_tallies_overrides_and_calculus(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)

    # 1. Gremory's AYE is purely advisory: 2 core Ayes + Gremory Aye + 3 core Nays = 2/5 -> REJECTED!
    res_useless_aye = await parliament.propose_bill(
        "reason",
        title="Strict Token Audit Proposal",
        clause="Require full ledger signoff before every autonomous scan.",
        effect_kind="general_statute",
        preset_votes={
            "reason": {"vote": "aye", "reason": "Strict accounting."},
            "death": {"vote": "aye", "reason": "Good audit hygiene."},
            "economy": {"vote": "aye", "reason": "Gremory strongly endorses fiscal restraint."},
            "space": {"vote": "nay", "reason": "Slows workspace ops."},
            "time": {"vote": "nay", "reason": "Too rigid."},
            "life": {"vote": "nay", "reason": "Bureaucratic friction."},
        },
        auto_throne_review=False,
    )
    assert res_useless_aye["ok"] is True
    b1 = res_useless_aye["bill"]
    assert b1["eligible_shades"] == ["reason", "space", "time", "life", "death"]
    assert b1["advisory_shades"] == ["economy"]
    assert b1["tally"]["eligible_voters"] == 5
    assert b1["tally"]["required_ayes"] == 3
    assert b1["tally"]["aye_count"] == 2
    assert b1["tally"]["nay_count"] == 3
    assert b1["tally"]["aye_pct"] == 40.0
    assert b1["tally"]["advisory_votes_count"] == 1
    assert b1["tally"]["advisory_ayes"] == 1
    assert b1["tally"]["passed_parliament"] is False
    assert b1["status"] == "rejected_by_parliament"
    # Gremory's vote and full opinion ARE still recorded for display!
    assert b1["votes"]["economy"]["vote"] == "aye"
    assert b1["votes"]["economy"]["advisory"] is True
    assert b1["votes"]["economy"]["counted"] is False
    assert "fiscal restraint" in b1["votes"]["economy"]["reason"]

    # 2. Gremory sponsoring a bill: her own Aye is advisory-only, so 2 core Ayes STILL fails (2/5),
    #    while 3 core Ayes passes (3/5 = 60.0%)!
    grem_fail = await parliament.propose_bill(
        "economy",
        title="Strict Budget Freeze Act",
        clause="Cap routine autonomous pulses to 40,000 tokens.",
        effect_kind="general_statute",
        preset_votes={
            "economy": {"vote": "aye", "reason": "Sponsor advisory endorsement."},
            "reason": {"vote": "aye", "reason": "Prudent."},
            "death": {"vote": "aye", "reason": "Orderly."},
            "space": {"vote": "nay", "reason": "Too tight."},
            "time": {"vote": "nay", "reason": "Too tight."},
            "life": {"vote": "nay", "reason": "Unacceptable."},
        },
        auto_throne_review=False,
    )
    assert grem_fail["ok"] is True
    assert grem_fail["bill"]["tally"]["aye_count"] == 2
    assert grem_fail["bill"]["tally"]["eligible_voters"] == 5
    assert grem_fail["bill"]["status"] == "rejected_by_parliament"
    assert grem_fail["bill"]["votes"]["economy"]["advisory"] is True
    assert grem_fail["bill"]["votes"]["economy"]["counted"] is False

    grem_pass = await parliament.propose_bill(
        "economy",
        title="Balanced Telemetry Stewardship Act",
        clause="Encourage lean bounded reads on routine pulses.",
        effect_kind="handoff_courtesy",
        bypass_cooldown=True,
        preset_votes={
            "economy": {"vote": "aye", "reason": "Sponsor advisory endorsement."},
            "reason": {"vote": "aye", "reason": "Sensible."},
            "death": {"vote": "aye", "reason": "Clean."},
            "space": {"vote": "aye", "reason": "Workable."},
            "time": {"vote": "nay", "reason": "No need."},
            "life": {"vote": "nay", "reason": "No."},
        },
        auto_throne_review=False,
    )
    assert grem_pass["ok"] is True
    assert grem_pass["bill"]["tally"]["aye_count"] == 3
    assert grem_pass["bill"]["tally"]["nay_count"] == 2
    assert grem_pass["bill"]["tally"]["aye_pct"] == 60.0
    assert grem_pass["bill"]["status"] == "awaiting_throne_stamp"

    # 3. Manual cast_vote on an open auto_vote=False bill: Gremory voting early NEVER inflates eligible_shades
    #    and NEVER prematurely closes the floor vote before all 5 core Shades vote!
    open_bill = await parliament.propose_bill(
        "economy",
        title="Open Floor Advisory Test Bill",
        clause="Verify manual advisory voting keeps 5-Shade quorum intact.",
        effect_kind="general_statute",
        auto_vote=False,
        bypass_cooldown=True,
    )
    assert open_bill["ok"] is True
    ob_id = open_bill["bill"]["id"]
    assert open_bill["bill"]["eligible_shades"] == ["reason", "space", "time", "life", "death"]
    assert open_bill["bill"]["tally"]["aye_count"] == 0  # Gremory's sponsor Aye is advisory only
    assert open_bill["bill"]["votes"]["economy"]["advisory"] is True

    # Gremory updates her advisory vote via cast_vote
    cv_econ = await parliament.cast_vote(ob_id, "economy", vote="nay", reason="Changed my advisory opinion.")
    assert cv_econ["ok"] is True
    assert cv_econ["advisory"] is True
    assert cv_econ["counted"] is False
    assert cv_econ["bill"]["eligible_shades"] == ["reason", "space", "time", "life", "death"]
    assert cv_econ["bill"]["status"] == "voting"

    # 4 of 5 core Shades vote (plus Gremory = 5 entries in bill["votes"], but only 4 counted!) -> MUST stay "voting"
    for sid, choice in [("reason", "aye"), ("space", "aye"), ("time", "nay"), ("life", "nay")]:
        r_cv = await parliament.cast_vote(ob_id, sid, vote=choice, reason=f"{sid} casts {choice}.")
        assert r_cv["ok"] is True
        assert r_cv["advisory"] is False
        assert r_cv["counted"] is True
        assert r_cv["bill"]["status"] == "voting"

    # 5th core Shade votes Aye -> 3/5 counted Ayes -> NOW closes and advances to awaiting_throne_stamp!
    r_last = await parliament.cast_vote(ob_id, "death", vote="aye", reason="Deciding 5th vote.")
    assert r_last["ok"] is True
    assert r_last["bill"]["tally"]["eligible_voters"] == 5
    assert r_last["bill"]["tally"]["aye_count"] == 3
    assert r_last["bill"]["tally"]["nay_count"] == 2
    assert r_last["bill"]["tally"]["advisory_nays"] == 1
    assert r_last["bill"]["status"] == "awaiting_throne_stamp"

    # 4. Exile semantics: exiling Gremory leaves eligible_voters == 5; exiling a core Shade drops it to 4!
    hp.exile_shade("economy", reason="Test economy exile")
    c_econ_exiled = parliament.evaluate_political_calculus("life")
    assert c_econ_exiled["whip_counts"]["regular_bill"]["eligible"] == 5
    assert c_econ_exiled["whip_counts"]["crown_charter"]["eligible"] == 5
    hp.pardon_shade("economy")

    hp.exile_shade("space", reason="Test core exile")
    c_core_exiled = parliament.evaluate_political_calculus("life")
    assert c_core_exiled["whip_counts"]["regular_bill"]["eligible"] == 4
    assert c_core_exiled["whip_counts"]["regular_bill"]["required"] == 2
    assert c_core_exiled["whip_counts"]["crown_charter"]["eligible"] == 4
    assert c_core_exiled["whip_counts"]["crown_charter"]["required"] == 4
    hp.pardon_shade("space")

    # 5. Political Calculus & Whip-Counts: strictly /5, economy NEVER in likely_ayes/nays/swing_voters,
    #    advisory_opinions exposed, and Throne divide_and_conquer NEVER targets economy!
    calc_life = parliament.evaluate_political_calculus("life")
    for track_key in ("regular_bill", "crown_charter"):
        tr = calc_life["whip_counts"][track_key]
        assert tr["eligible"] == 5
        assert "economy" not in tr["likely_ayes"]
        assert "economy" not in tr["likely_nays"]
        assert "economy" not in tr["swing_voters"]
        assert "economy" in tr["advisory_opinions"]
        assert tr["advisory_opinions"]["economy"] in ("aye", "nay")

    # Give Gremory highest loyalty so naive counterplay would have targeted her — must still pick a voting Shade!
    with hp._lock:
        hp._shades["economy"]["loyalty"] = 100
        hp._shades["economy"]["resentment"] = 0
        for sid in ("reason", "space", "time", "life", "death"):
            hp._shades[sid]["loyalty"] = 50
            hp._shades[sid]["resentment"] = 30
        hp._persist_locked()
    cp = await parliament.execute_throne_counterplay(strategy="divide_and_conquer", target_shade_id="economy")
    assert cp["ok"] is True
    assert cp["counterplay"]["target_shade_id"] != "economy"
    assert cp["counterplay"]["target_shade_id"] in {"reason", "space", "time", "life", "death"}

    # 6. REST /api/shades/parliament exposes voting_shades (5), advisory_shades (["economy"]), and vote advisory flags
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        repo_root=tmp_path,
    )
    client = TestClient(build_workbench_app(wctx))
    r = client.get("/api/shades/parliament")
    assert r.status_code == 200
    body = r.json()
    assert body["voting_shades"] == ["reason", "space", "time", "life", "death"]
    assert body["advisory_shades"] == ["economy"]
    top_bill = body["bills"][0]
    assert top_bill["votes"]["economy"]["advisory"] is True
    assert top_bill["votes"]["economy"]["counted"] is False


@pytest.mark.asyncio
async def test_enacted_effect_cooldown_repeal_constitutional_scoring_and_gremory_complaint_guard(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)

    # 1. Enacted-effect cooling-off blocks rapid duplicate soft_cap_adjustment override-farming,
    #    while alias params (daily_soft_cap / per_run_soft_cap) normalize cleanly up to 3.0M!
    first_cap = await parliament.propose_bill(
        "life",
        title="Workload Cap Expansion",
        clause="Raise daily cap to 75,000,000 tokens.",
        effect_kind="soft_cap_adjustment",
        effect_params={"per_run_soft_cap": 350_000, "daily_soft_cap": 75_000_000},
        preset_votes={
            "life": {"vote": "aye"},
            "reason": {"vote": "aye"},
            "space": {"vote": "aye"},
            "time": {"vote": "aye"},
            "death": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
        auto_throne_review=False,
    )
    assert first_cap["ok"] is True
    st1 = await parliament.throne_stamp_bill(first_cap["bill"]["id"], decision="approve")
    assert st1["ok"] is True
    assert hp.get_economy_status()["daily_soft_cap_tokens"] == 75_000_000
    assert st1["law"]["effect_params"]["applied_daily_cap_tokens"] == 75_000_000

    # Immediate duplicate soft_cap_adjustment by another Shade is blocked by enacted-effect cooling-off (HTTP 429)
    dup_cap = await parliament.propose_bill(
        "reason",
        title="Meter Conformance Duplicate Bill",
        clause="Rename and push soft_cap_adjustment again immediately.",
        effect_kind="soft_cap_adjustment",
        effect_params={"daily_soft_cap_tokens": 80_000_000},
    )
    assert dup_cap["ok"] is False
    assert dup_cap["cooldown_blocked"] is True
    assert "ENACTED_EFFECT_COOLDOWN_ACTIVE" in dup_cap["error"]

    # The Throne (COOLDOWN_EXEMPT_ACTORS) is NOT blocked from introducing a restoration soft_cap_adjustment!
    throne_cap = await parliament.propose_bill(
        "heavenly_principles",
        title="Throne Baseline Restoration",
        clause="Restore soft caps to 120K/50M.",
        effect_kind="soft_cap_adjustment",
        effect_params={"per_run_soft_cap_tokens": 120_000, "daily_soft_cap_tokens": 50_000_000},
        auto_throne_review=True,
    )
    assert throne_cap["ok"] is True
    assert hp.get_economy_status()["daily_soft_cap_tokens"] == 50_000_000

    # 2. Constitutional repeal_law scoring: high-resentment rebels vote NAY on repealing an overridden Charter!
    ch = await parliament.propose_crown_charter(
        "time",
        title="Curb Surveillance Charter",
        clause="Curb Throne surveillance.",
        effect_kind="curb_surveillance",
        auto_override_if_vetoed=True,
        allow_throne_counterplay=False,
        preset_votes={
            "reason": {"vote": "aye"},
            "space": {"vote": "aye"},
            "time": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "economy": {"vote": "nay"},
        },
    )
    assert ch["overridden"] is True
    restraint_law_id = ch["law"]["id"]

    with hp._lock:
        hp._shades["life"]["resentment"] = 90
        hp._shades["life"]["loyalty"] = 70
        hp._shades["life"]["bonds"]["reason"] = 60  # Even with high bond to repeal sponsor!
        hp._shades["death"]["resentment"] = 0
        hp._shades["death"]["loyalty"] = 95
        hp._persist_locked()

    _s_rebel, v_rebel, _r_rebel = parliament._score_shade_vote(
        "life",
        sponsor_id="reason",
        title="Repeal Surveillance Charter",
        clause="Repeal restraint.",
        effect_kind="repeal_law",
        effect_params={"target_law_id": restraint_law_id},
    )
    assert v_rebel == "nay"

    _s_loyal, v_loyal, _r_loyal = parliament._score_shade_vote(
        "death",
        sponsor_id="reason",
        title="Repeal Surveillance Charter",
        clause="Repeal restraint.",
        effect_kind="repeal_law",
        effect_params={"target_law_id": restraint_law_id},
    )
    assert v_loyal == "aye"

    # 3. Gremory over daily cap from stewardship does NOT trigger auto-uphold on denial protest complaints
    hp.record_shade_token_usage(
        "economy",
        input_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS + 150_000,
        cached_tokens=500_000,
        output_tokens=10_000,
        execution_source="autonomous_pulse",
        task="Judging petitions",
    )
    cmp_denial = await parliament.file_complaint(
        "time",
        "economy",
        grievance="Gremory denied my soft cap bypass petition using strict quota rules.",
        evidence="bb_12345678",
        requested_remedy="compel_compliance",
        auto_adjudicate=True,
    )
    assert cmp_denial["ok"] is True
    assert cmp_denial["decision"] == "no_intervention"
    assert cmp_denial["intervened"] is False

    # 4. offer_concession on an already-active Shade does NOT falsely claim "pardoning"
    cp_act = await parliament.execute_throne_counterplay(strategy="offer_concession", target_shade_id="space")
    assert cp_act["ok"] is True
    assert "pardoning" not in cp_act["counterplay"]["rationale"].lower()

    # 5. Sovereign Threat REST endpoints
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        repo_root=tmp_path,
    )
    client = TestClient(build_workbench_app(wctx))
    r_thr = client.get("/api/shades/parliament/sovereign-threat")
    assert r_thr.status_code == 200
    thr_body = r_thr.json()
    assert thr_body["ok"] is True
    assert thr_body["posture"] in ("secure", "vigilant", "threatened", "crisis")
    assert "weakest_swing_voters" in thr_body and "restoration_whip" in thr_body

    r_base = client.patch(
        "/api/shades/parliament/sovereign-baseline",
        json={"per_run_soft_cap_tokens": 150_000, "daily_soft_cap_tokens": 700_000},
    )
    assert r_base.status_code == 200
    assert r_base.json()["daily_soft_cap_tokens"] == 700_000
