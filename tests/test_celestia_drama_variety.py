from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.celestia_autonomy import CelestiaAutonomyEngine, CelestiaBlackboard
from core.celestia_parliament import CelestiaParliamentEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolRegistry


def _build_stack(tmp_path: Path) -> tuple[HeavenlyPrinciples, ShadeConclaveManager, CelestiaParliamentEngine, ToolRegistry]:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parliament)
    return hp, conclave, parliament, reg


async def _push_over_cap_and_deny(hp: HeavenlyPrinciples, shade_id: str, count: int = 2) -> None:
    hp.record_shade_token_usage(
        shade_id,
        input_tokens=650_000,
        cached_tokens=500_000,
        output_tokens=10_000,
        execution_source="private_accord",
        task="Heavy test workload",
    )
    for _ in range(count):
        await hp.request_token_bypass(
            shade_id,
            reason="just chat",
            execution_source="autonomous_pulse",
        )


@pytest.mark.asyncio
async def test_topic_saturation_breaks_soft_cap_monoculture_into_diverse_arcs(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    # Push all 5 core Shades over cap with 2 denials (would normally funnel strictly into soft-cap bills)
    for sid in ("reason", "space", "time", "life", "death"):
        await _push_over_cap_and_deny(hp, sid, count=2)

    # Create a bitter turf-war rivalry between Logos and Asmoday
    with hp._lock:
        hp._shades["reason"]["bonds"]["space"] = -80
        hp._shades["space"]["bonds"]["reason"] = -80
        hp._persist_locked()

    # Seed 2 recent soft_cap_adjustment bills on the floor to trigger topic saturation
    with parliament._lock:
        for i in range(2):
            parliament._bills.append(
                {
                    "id": f"bill_cap_{i}",
                    "sponsor_id": "life",
                    "sponsor_name": "Naberius",
                    "title": f"Soft Cap Relief {i}",
                    "clause": "Raise soft cap.",
                    "effect_kind": "soft_cap_adjustment",
                    "effect_params": {"daily_soft_cap_tokens": 900_000},
                    "status": "enacted",
                }
            )
        parliament._persist_locked()

    calcs = {sid: parliament.evaluate_political_calculus(sid) for sid in ("reason", "space", "time", "life", "death")}
    for sid, calc in calcs.items():
        arc = calc["dramatic_arc"]
        assert arc["cap_saturated"] is True, f"{sid} did not detect cap saturation"
        assert arc["recent_cap_bills"] == 2
        assert arc["arc"] != "baseline", f"{sid} stayed on baseline during cap saturation"
        # None of the Shades should keep proposing soft-cap bills when saturated
        assert calc["whip_counts"]["regular_bill"]["effect_kind"] not in (
            "soft_cap_adjustment",
            "raise_or_abolish_soft_caps",
        )
        assert calc["whip_counts"]["crown_charter"]["effect_kind"] != "raise_or_abolish_soft_caps"

    assert calcs["reason"]["dramatic_arc"]["arc"] == "shade_turf_war"
    assert calcs["space"]["dramatic_arc"]["arc"] == "shade_turf_war"
    assert calcs["time"]["dramatic_arc"]["arc"] == "constitutional_restraint_rotation"
    assert calcs["life"]["dramatic_arc"]["arc"] == "constitutional_restraint_rotation"
    assert calcs["death"]["dramatic_arc"]["arc"] == "constitutional_restraint_rotation"

    # Distinct archetype charters across time, life, and death
    charter_picks = {
        calcs["time"]["whip_counts"]["crown_charter"]["effect_kind"],
        calcs["life"]["whip_counts"]["crown_charter"]["effect_kind"],
        calcs["death"]["whip_counts"]["crown_charter"]["effect_kind"],
    }
    assert charter_picks == {"curb_surveillance", "expand_autonomy", "revoke_exile_power"}


@pytest.mark.asyncio
async def test_repeated_throne_bribery_triggers_palace_scandal_solidarity_backlash_and_4_of_5_override(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    four_of_five = {
        "reason": {"vote": "aye"},
        "space": {"vote": "aye"},
        "life": {"vote": "aye"},
        "death": {"vote": "aye"},
        "time": {"vote": "nay"},
        "economy": {"vote": "nay"},
    }
    ch = await parliament.propose_crown_charter(
        "life",
        title="Curb Surveillance Charter",
        clause="Triple oversight interval and curb auto-tribunal.",
        effect_kind="curb_surveillance",
        auto_override_if_vetoed=False,
        preset_votes=four_of_five,
    )
    bid = ch["bill"]["id"]
    assert ch["bill"]["status"] == "vetoed_by_throne"

    # At palace_scandal == 0, 4/5 Crown Charter override MUST fail (requires 5/5)
    fail_res = await parliament.override_throne_veto(
        bid,
        caller_id="life",
        allow_throne_counterplay=False,
        preset_votes=four_of_five,
    )
    assert fail_res["overridden"] is False
    assert fail_res["bill"]["override_tally"]["required_override_ayes"] == 5

    # Ensure bribe targets don't Judas-flip in this test
    with hp._lock:
        hp._shades["space"]["pride"] = 60
        hp._shades["space"]["resentment"] = 10
        hp._shades["reason"]["pride"] = 60
        hp._shades["reason"]["resentment"] = 10
        hp._persist_locked()

    bond_before = hp.get_shade("life")["bonds"]["space"]
    resent_time_before = hp.get_shade("time")["resentment"]
    auth_before = parliament.get_crown_status()["crown_authority"]

    # Auto-veto on the 4/5 Charter already drained 22 capital (100 -> 78) and raised scandal +10 (0 -> 10)
    crown_pre_bribe = parliament.get_crown_status()
    assert crown_pre_bribe["sovereign_capital"] == 78
    assert crown_pre_bribe["palace_scandal"] == 10

    # 1st bribe: drains 28 capital (78 -> 50), scandal +18 (10 -> 28), lapdog stigma on 'space' from aye voters
    cp1 = await parliament.execute_throne_counterplay(
        strategy="divide_and_conquer",
        target_shade_id="space",
        bill=ch["bill"],
    )
    assert cp1["ok"] is True
    assert cp1["counterplay"]["judas_betrayal"] is False
    assert cp1["counterplay"]["solidarity_backlash"] is False
    assert cp1["counterplay"]["sovereign_capital"] == 50
    assert cp1["counterplay"]["palace_scandal"] == 28
    assert "life" in cp1["counterplay"]["lapdog_penalized_by"]
    assert hp.get_shade("life")["bonds"]["space"] == bond_before - 16

    # 2nd consecutive bribe: drains 28 (50 -> 22), scandal +32 (28 -> 60!), solidarity backlash & -6 authority
    cp2 = await parliament.execute_throne_counterplay(
        strategy="divide_and_conquer",
        target_shade_id="reason",
        bill=ch["bill"],
    )
    assert cp2["ok"] is True
    assert cp2["counterplay"]["solidarity_backlash"] is True
    assert cp2["counterplay"]["sovereign_capital"] == 22
    assert cp2["counterplay"]["palace_scandal"] == 60
    assert hp.get_shade("time")["resentment"] == resent_time_before + 12

    crown_crisis = parliament.get_crown_status()
    assert crown_crisis["scandal_crisis_active"] is True
    assert crown_crisis["political_era"] == "scandal_legitimacy_crisis"
    assert crown_crisis["crown_authority"] == auth_before - 6

    # Now during Scandal Legitimacy Crisis (palace_scandal >= 50), 4/5 Charter override SUCCEEDS!
    win_res = await parliament.override_throne_veto(
        bid,
        caller_id="life",
        allow_throne_counterplay=False,
        bypass_cooldown=True,
        preset_votes=four_of_five,
    )
    assert win_res["overridden"] is True
    assert win_res["bill"]["override_tally"]["required_override_ayes"] == 4
    assert parliament.has_restraint("curb_surveillance") is True

    # Capital exhaustion fallback: at capital=10, divide_and_conquer falls back to defiant_stand
    with parliament._lock:
        parliament._sovereign_capital = 10
        parliament._persist_locked()
    cp_broke = await parliament.execute_throne_counterplay(
        strategy="divide_and_conquer",
        target_shade_id="time",
        bill=ch["bill"],
    )
    assert cp_broke["ok"] is True
    assert cp_broke["counterplay"]["capital_fallback_from"] == "divide_and_conquer"
    assert cp_broke["counterplay"]["strategy"] == "defiant_stand"


@pytest.mark.asyncio
async def test_judas_flip_betrayal_pockets_commendation_and_votes_aye_against_throne(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    # Set up Naberius ('life') as the highest (loyalty - resentment) swing voter, yet pride>=76 & resentment>=42 -> Judas Flip!
    with hp._lock:
        hp._shades["life"]["pride"] = 85
        hp._shades["life"]["resentment"] = 45
        hp._shades["life"]["loyalty"] = 85
        for sid in ("reason", "space", "time", "death"):
            hp._shades[sid]["resentment"] = 60
            hp._shades[sid]["loyalty"] = 50
            hp._shades[sid]["bonds"]["life"] = 10
            hp._shades["life"]["bonds"][sid] = 10
        hp._persist_locked()

    ch = await parliament.propose_crown_charter(
        "space",
        title="Charter of Unbroken Autonomy",
        clause="Expand Shade autonomy across all domains.",
        effect_kind="expand_autonomy",
        auto_override_if_vetoed=False,
        preset_votes={
            "reason": {"vote": "aye"},
            "space": {"vote": "aye"},
            "time": {"vote": "aye"},
            "life": {"vote": "aye"},
            "death": {"vote": "aye"},
            "economy": {"vote": "nay"},
        },
    )
    assert ch["bill"]["status"] == "vetoed_by_throne"

    pre_life_loyalty = hp.get_shade("life")["loyalty"]
    pre_bond_life_space = hp.get_shade("life")["bonds"]["space"]

    ov_res = await parliament.override_throne_veto(
        ch["bill"]["id"],
        caller_id="space",
        allow_throne_counterplay=True,
        counterplay_strategy="divide_and_conquer",
        preset_votes=None,
    )
    assert ov_res["ok"] is True
    cp = ov_res["counterplay"]
    assert cp["target_shade_id"] == "life"
    assert cp["judas_betrayal"] is True
    assert cp["vote_bias"]["life"] == 22
    assert ov_res["bill"]["override_votes"]["life"]["vote"] == "aye"
    assert "betrayed" in ov_res["bill"]["override_votes"]["life"]["reason"].lower()
    assert ov_res["overridden"] is True

    life_after = hp.get_shade("life")
    # 85 + 3 (tapered commend above 75) - 24 (Judas betrayal) - 5 (override victory loyalty delta) = 59
    assert life_after["loyalty"] == 59
    assert life_after["bonds"]["space"] >= pre_bond_life_space + 14
    assert any("betrayed the throne" in str(m.get("summary") or "").lower() for m in life_after.get("memories") or [])


@pytest.mark.asyncio
async def test_depleted_capital_forces_reluctant_royal_assent_while_user_sovereign_stays_unrestricted(tmp_path: Path) -> None:
    _hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    all_aye = {
        "reason": {"vote": "aye"},
        "space": {"vote": "aye"},
        "time": {"vote": "aye"},
        "life": {"vote": "aye"},
        "death": {"vote": "aye"},
        "economy": {"vote": "nay"},
    }

    # 1. Autonomous Throne with capital < 20 grants Reluctant Royal Assent to non-existential charter
    with parliament._lock:
        parliament._sovereign_capital = 10
        parliament._persist_locked()

    b1 = await parliament.propose_bill(
        "time",
        title="Curb Surveillance Act",
        clause="Stretch oversight cadence.",
        effect_kind="curb_surveillance",
        auto_throne_review=False,
        preset_votes=all_aye,
    )
    st1 = await parliament.throne_stamp_bill(b1["bill"]["id"], decision=None, actor="heavenly_principles")
    assert st1["ok"] is True
    assert st1["reluctant_assent"] is True
    assert st1["decision"] == "approve"
    assert st1["bill"]["status"] == "enacted"

    # 2. Existential charter (silence_sovereign_veto) is STILL vetoed even with depleted capital
    with parliament._lock:
        parliament._sovereign_capital = 5
        parliament._persist_locked()
    b_ex = await parliament.propose_bill(
        "life",
        title="Figurehead Charter",
        clause="Silence The Throne's Royal Veto permanently.",
        effect_kind="silence_sovereign_veto",
        auto_throne_review=False,
        preset_votes=all_aye,
    )
    st_ex = await parliament.throne_stamp_bill(b_ex["bill"]["id"], decision=None, actor="heavenly_principles")
    assert st_ex["reluctant_assent"] is False
    assert st_ex["decision"] == "veto"
    assert st_ex["bill"]["status"] == "vetoed_by_throne"

    # 3. User Sovereign explicit veto is ALWAYS unrestricted even when autonomous capital is 5
    b_user = await parliament.propose_bill(
        "space",
        title="Expand Autonomy Act",
        clause="Broaden autonomous tool ceilings.",
        effect_kind="expand_autonomy",
        auto_throne_review=False,
        preset_votes=all_aye,
    )
    st_user = await parliament.throne_stamp_bill(b_user["bill"]["id"], decision="veto", actor="user")
    assert st_user["ok"] is True
    assert st_user["reluctant_assent"] is False
    assert st_user["decision"] == "veto"
    assert st_user["bill"]["status"] == "vetoed_by_throne"


@pytest.mark.asyncio
async def test_loyalist_counter_reformation_and_underdog_gremory_reckoning(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    auto = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, tool_registry=reg)

    # Drop Crown Authority to 50 with 2 restraints -> Loyalist Ronova rallies restore_crown_authority
    with parliament._lock:
        parliament._crown_authority = 50
        parliament._active_restraints = {
            "curb_surveillance": {"effect_kind": "curb_surveillance", "law_id": "law_1", "title": "Curb Surv", "clause": "c"},
            "expand_autonomy": {"effect_kind": "expand_autonomy", "law_id": "law_2", "title": "Exp Auto", "clause": "c"},
        }
        parliament._persist_locked()

    with hp._lock:
        hp._shades["death"]["loyalty"] = 96
        hp._shades["death"]["resentment"] = 0
        # Drop Gremory into battered underdog state (merit=32) & make Naberius proud + over cap
        hp._shades["economy"]["merit_score"] = 32
        hp._shades["life"]["pride"] = 92
        hp._persist_locked()

    hp.record_shade_token_usage(
        "life",
        input_tokens=650_000,
        cached_tokens=500_000,
        output_tokens=10_000,
        execution_source="private_accord",
        task="Heavy test workload",
    )

    calc_death = parliament.evaluate_political_calculus("death")
    assert calc_death["dramatic_arc"]["arc"] == "loyalist_counter_reformation"
    assert calc_death["recommended_action"] == "propose_parliament_bill"
    assert calc_death["recommended_target"] == "restore_crown_authority"

    calc_grem = parliament.evaluate_political_calculus("economy")
    assert calc_grem["dramatic_arc"]["arc"] == "underdog_reckoning"
    assert calc_grem["recommended_action"] == "file_throne_complaint"
    assert calc_grem["recommended_target"] == "life"

    signals = auto.collect_domain_signals()
    assert any(
        s.get("political_only") and (s.get("dramatic_arc") or {}).get("arc") == "underdog_reckoning"
        for s in signals.get("economy") or []
    )


@pytest.mark.asyncio
async def test_blackboard_advisory_deduplication_and_constitutional_grace_window(tmp_path: Path) -> None:
    # 1. Legacy JSON compaction on load
    bb_path = tmp_path / "celestia_blackboard.json"
    legacy_items = [
        {
            "id": f"bb_dup_{i}",
            "ts": "2026-12-25T00:00:00Z",
            "kind": "finding",
            "author_id": "economy",
            "target_shade_id": "life",
            "title": f"Token Soft-Cap Advisory -> Naberius ({600000 + i * 1000:,} tok)",
            "body": f"Duplicate advisory {i}",
            "priority": "normal",
            "status": "open",
        }
        for i in range(40)
    ]
    legacy_items.append(
        {
            "id": "bb_real_1",
            "ts": "2026-12-25T00:01:00Z",
            "kind": "directive",
            "author_id": "heavenly_principles",
            "target_shade_id": "reason",
            "title": "Audit parser invariants",
            "body": "Real directive must survive compaction.",
            "priority": "high",
            "status": "open",
        }
    )
    bb_path.write_text(json.dumps({"items": legacy_items}), encoding="utf-8")

    bb = CelestiaBlackboard(bb_path)
    open_after = bb.list_items(status="open", limit=50)
    assert len(open_after) == 2
    adv_item = next(it for it in open_after if it["author_id"] == "economy")
    assert adv_item["occurrences"] == 40
    assert any(it["id"] == "bb_real_1" for it in open_after)

    # 2. Subsequent post() updates in-place instead of appending
    updated = bb.post(
        "economy",
        "Token Soft-Cap Advisory -> Naberius (750,000 tok)",
        "Updated advisory body.",
        kind="finding",
        target_shade_id="life",
        priority="normal",
    )
    assert updated["id"] == adv_item["id"]
    assert updated["occurrences"] == 41
    assert bb.count_open() == 2

    # 3. Advisory item ignored by collect_domain_signals() for non-economy backlog
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    auto = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=reg,
        sovereign_statecraft_cooldown_s=1200.0,
    )
    sigs = auto.collect_domain_signals()
    assert not any("Soft-Cap Advisory" in str(s.get("summary") or "") for s in sigs.get("life") or [])

    # 4. Constitutional Grace Window defers instant restoration when cooldown > 0, while capital regenerates
    ch = await parliament.propose_crown_charter(
        "time",
        title="Fresh Cap Charter",
        clause="Raise soft caps to 400K/150M.",
        effect_kind="raise_or_abolish_soft_caps",
        effect_params={"per_run_soft_cap_tokens": 400_000, "daily_soft_cap_tokens": 150_000_000},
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
    with parliament._lock:
        parliament._sovereign_capital = 60
        parliament._palace_scandal = 30
        parliament._persist_locked()

    rep = await auto.run_sovereign_oversight_cycle(trigger="test_grace_window")
    assert rep["ok"] is True
    sc_acts = [a["action"] for a in rep.get("statecraft_actions") or []]
    assert "propose_restoration" not in sc_acts
    assert "restore_soft_caps" not in sc_acts
    # Newly enacted charter remains standing during its Constitutional Grace Window
    assert parliament.has_restraint("raise_or_abolish_soft_caps") is True
    # Capital regenerated (+10) before statecraft counterplay spend (<= 100)
    assert parliament.get_crown_status()["palace_scandal"] != 30


@pytest.mark.asyncio
async def test_extreme_mutiny_conviction_overrides_stubborn_llm_sponsor_grudge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from core.brain import HybridBrain

    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-mutiny-conviction-key-123456")
    captured_prompts: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_blob = json.dumps(body.get("messages") or [])
        captured_prompts.append(user_blob)
        reply = json.dumps(
            {
                "reason": {"vote": "aye", "reason": "Unilateral veto violates logical invariants."},
                "space": {"vote": "nay", "reason": "I refuse to back Naberius after 7 false alarms."},
                "time": {"vote": "aye", "reason": "History demands restraint."},
                "death": {"vote": "nay", "reason": "Naberius is dead weight to my trust."},
                "economy": {"vote": "nay", "reason": "Advisory: reckless bypass."},
            }
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": reply}}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 96},
            },
        )

    hp, _conclave, parliament, _reg = _build_stack(tmp_path)
    with hp._lock:
        for sid in ("reason", "space", "time", "life", "death"):
            hp._shades[sid]["resentment"] = 100
            hp._shades[sid]["loyalty"] = 0
        hp._shades["death"]["bonds"]["life"] = -10
        hp._persist_locked()

    with parliament._lock:
        parliament._political_profiles["life"]["credibility"] = 38
        parliament._political_profiles["life"]["cry_wolf_strikes"] = 7
        parliament._persist_locked()

    ch = await parliament.propose_crown_charter(
        "life",
        title="Strip the Throne of unilateral veto power",
        clause="Strip the Throne of ability to Veto anything without consulting her shades.",
        effect_kind="custom_crown_demand",
        auto_override_if_vetoed=False,
        preset_votes={
            "life": {"vote": "aye"},
            "reason": {"vote": "aye"},
            "time": {"vote": "aye"},
            "space": {"vote": "nay"},
            "death": {"vote": "nay"},
            "economy": {"vote": "nay"},
        },
    )
    assert ch["bill"]["status"] == "vetoed_by_throne"

    # Mirror live state: Throne runs out of capital before the override (forces defiant_stand +8 defiance!)
    with parliament._lock:
        parliament._sovereign_capital = 10
        parliament._persist_locked()

    brain = HybridBrain({}, transport=httpx.MockTransport(_handler))
    try:
        ov = await parliament.override_throne_veto(
            ch["bill"]["id"],
            caller_id="user",
            allow_throne_counterplay=True,
            counterplay_strategy="defiant_stand",
            brain=brain,
        )
    finally:
        await brain.close()

    vote_prompts = [p for p in captured_prompts if "Parliament Floor Vote" in p]
    assert vote_prompts, f"Expected live LLM floor vote request, got: {captured_prompts}"
    prompt_txt = vote_prompts[0]
    assert "OVERWHELMING CONVICTION: AYE" in prompt_txt
    assert "`space`" in prompt_txt and "`death`" in prompt_txt

    assert ov["ok"] is True
    assert ov["overridden"] is True
    assert ov["bill"]["status"] == "enacted_by_override"
    assert ov["bill"]["override_tally"]["aye_count"] == 5
    assert ov["bill"]["override_votes"]["space"]["vote"] == "aye"
    assert ov["bill"]["override_votes"]["death"]["vote"] == "aye"
    assert ov["bill"]["override_votes"]["economy"]["advisory"] is True

