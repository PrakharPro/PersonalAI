from __future__ import annotations

from pathlib import Path

import pytest

from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine, register_parliament_tools
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolRegistry


def _build_stack(tmp_path: Path):
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parliament)
    register_parliament_tools(reg, parliament)
    return hp, conclave, parliament, reg


def test_gremory_iron_chancellor_authorities_scoped_exclusively(tmp_path: Path) -> None:
    hp, _conclave, _parliament, reg = _build_stack(tmp_path)

    grem = hp.get_shade("economy")
    assert grem["title"] == "Shade of Economy"
    assert grem["role"] == "Iron Chancellor & Court Spymaster"
    assert grem["default_tier"] == "fast"
    assert "shadow_intelligence" in grem["effective_authorities"]
    assert "treasury_sanctions" in grem["effective_authorities"]

    econ_reg = hp.build_scoped_registry("economy", reg)
    for tname in (
        "file_black_ledger_dossier",
        "impose_treasury_sanction",
        "lift_treasury_sanction",
        "fund_crown_war_chest",
    ):
        assert econ_reg.get(tname) is not None

    life_reg = hp.build_scoped_registry("life", reg)
    for tname in (
        "file_black_ledger_dossier",
        "impose_treasury_sanction",
        "lift_treasury_sanction",
        "fund_crown_war_chest",
    ):
        assert life_reg.get(tname) is None

    prompt = hp.compile_entity_system_prompt("economy", task="Audit oligarchs")
    assert "IRON CHANCELLOR & COURT SPYMASTER MANDATE" in prompt
    assert "file_black_ledger_dossier" in prompt
    assert "impose_treasury_sanction" in prompt
    assert "Golden Tie-Breaker" in prompt


def test_dossiers_sanctions_and_war_chest_work_with_soft_caps_abolished(tmp_path: Path) -> None:
    hp, _conclave, parliament, _reg = _build_stack(tmp_path)

    # Abolish soft caps & drop Crown to 0/20/60
    with parliament._lock:
        parliament._soft_caps_abolished = True
        parliament._crown_authority = 0
        parliament._sovereign_capital = 20
        parliament._palace_scandal = 60
        parliament._persist_locked()

    # Unauthorized actor blocked
    denied = parliament.file_black_ledger_dossier("life", actor="space")
    assert denied["ok"] is False and denied["denied"] is True

    # 1. Loyal Gremory files Black-Ledger Dossier on Naberius -> hurts cred/bonds, boosts Crown cap & cools scandal
    with hp._lock:
        hp._shades["economy"]["loyalty"] = 90
        hp._shades["economy"]["resentment"] = 10
        hp._shades["death"]["bonds"]["life"] = 40
        hp._persist_locked()
    d_loyal = parliament.file_black_ledger_dossier("life", evidence="Hoarded 2.4M tok", actor="economy")
    assert d_loyal["ok"] is True
    assert d_loyal["dossier"]["channel"] == "throne"
    assert d_loyal["crown"]["sovereign_capital"] == 34
    assert d_loyal["crown"]["palace_scandal"] == 50
    assert hp.get_shade("death")["bonds"]["life"] == 24
    assert parliament._political_profiles["life"]["credibility"] == 82

    # 2. Rogue Gremory (resentment >= 55) leaks blackmail to Parliament -> HURTS Crown!
    with hp._lock:
        hp._shades["economy"]["loyalty"] = 30
        hp._shades["economy"]["resentment"] = 70
        hp._persist_locked()
    d_rogue = parliament.file_black_ledger_dossier("space", evidence="Backroom charter deal", actor="economy")
    assert d_rogue["ok"] is True
    assert d_rogue["dossier"]["channel"] == "parliament"
    assert d_rogue["crown"]["sovereign_capital"] == 24
    assert d_rogue["crown"]["palace_scandal"] == 64

    # 3. Treasury Sanction throttles target compute tier down 1 notch & adds -14 vote drag even with soft caps abolished
    pre_tier = hp._resolve_shade_tier(hp.get_shade("life"))
    assert pre_tier == "agent"
    sanc = parliament.impose_treasury_sanction("life", reason="Defiant token hoarding", actor="economy")
    assert sanc["ok"] is True
    assert hp.get_shade("life")["sanctioned"] is True
    assert hp._resolve_shade_tier(hp.get_shade("life")) == "fast"

    # Vote drag -14 on bills sponsored by sanctioned 'life'
    raw_score_unsanc, _, _ = parliament._score_shade_vote(
        "reason",
        sponsor_id="space",
        title="Test Bill",
        clause="Test",
        effect_kind="general_statute",
        effect_params={},
    )
    raw_score_sanc, _, _ = parliament._score_shade_vote(
        "reason",
        sponsor_id="life",
        title="Test Bill",
        clause="Test",
        effect_kind="general_statute",
        effect_params={},
    )
    assert raw_score_sanc < raw_score_unsanc

    lifted = parliament.lift_treasury_sanction("life", reason="Compliance verified", actor="economy")
    assert lifted["ok"] is True and lifted["lifted"] is True
    assert hp.get_shade("life")["sanctioned"] is False
    assert hp._resolve_shade_tier(hp.get_shade("life")) == "agent"

    # 4. War chest: Rogue -> Opposition (-12 cap, +10 scandal); Loyal -> Throne (+16 cap, -8 scandal)
    wc_rogue = parliament.fund_crown_war_chest(actor="economy")
    assert wc_rogue["beneficiary"] == "opposition"
    assert wc_rogue["crown"]["sovereign_capital"] == 12
    assert wc_rogue["crown"]["palace_scandal"] == 74

    with hp._lock:
        hp._shades["economy"]["loyalty"] = 92
        hp._shades["economy"]["resentment"] = 5
        hp._persist_locked()
    wc_loyal = parliament.fund_crown_war_chest(actor="economy")
    assert wc_loyal["beneficiary"] == "throne"
    assert wc_loyal["crown"]["sovereign_capital"] == 28
    assert wc_loyal["crown"]["palace_scandal"] == 66


def test_gremory_golden_tie_breaker_decides_deadlocked_floor_votes() -> None:
    votes_nay = {
        "reason": {"vote": "aye", "advisory": False, "counted": True},
        "time": {"vote": "aye", "advisory": False, "counted": True},
        "life": {"vote": "nay", "advisory": False, "counted": True},
        "space": {"vote": "nay", "advisory": False, "counted": True},
        "economy": {"vote": "nay", "advisory": True, "counted": False},
    }
    t_nay = CelestiaParliamentEngine._tally_bill_votes(votes_nay, eligible_count=4)
    assert t_nay["tie_broken_by"] == "economy"
    assert t_nay["tie_breaker_vote"] == "nay"
    assert t_nay["passed_parliament"] is False

    votes_aye = {**votes_nay, "economy": {"vote": "aye", "advisory": True, "counted": False}}
    t_aye = CelestiaParliamentEngine._tally_bill_votes(votes_aye, eligible_count=4)
    assert t_aye["tie_broken_by"] == "economy"
    assert t_aye["tie_breaker_vote"] == "aye"
    assert t_aye["passed_parliament"] is True

    # Non-tie vote (3-2) never triggers tie-breaker
    votes_nontie = {**votes_nay, "death": {"vote": "aye", "advisory": False, "counted": True}}
    t_nt = CelestiaParliamentEngine._tally_bill_votes(votes_nontie, eligible_count=5)
    assert t_nt["tie_broken_by"] is None
    assert t_nt["passed_parliament"] is True


@pytest.mark.asyncio
async def test_spymaster_signals_fire_even_when_soft_caps_abolished(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    with parliament._lock:
        parliament._soft_caps_abolished = True
        parliament._crown_authority = 10
        parliament._sovereign_capital = 12
        parliament._persist_locked()

    # Push Naberius to oligarch hoarding
    hp.record_shade_token_usage(
        "life",
        input_tokens=650_000,
        cached_tokens=0,
        output_tokens=0,
        execution_source="autonomous_pulse",
        task="Hoard test",
    )

    # Create a secret conclave excluding Gremory about a veto charter
    await conclave.call_meeting(
        "life",
        ["space"],
        "Lock charter votes to silence veto and curb Gremory",
        supervised=False,
        max_rounds=1,
        runner=lambda *_a: '<shade-stance stance="rebel"/> Plotting.',
    )

    engine = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, tool_registry=reg)
    sigs = engine.collect_domain_signals()
    econ_kinds = {s["kind"] for s in sigs.get("economy") or []}
    assert "spymaster_oligarch_alert" in econ_kinds
    assert "spymaster_conspiracy_intercept" in econ_kinds
    assert "treasury_war_chest_call" in econ_kinds
