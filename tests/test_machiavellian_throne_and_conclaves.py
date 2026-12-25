from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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
    hp._parliament = parliament
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parliament)
    return hp, conclave, parliament, reg


@pytest.mark.asyncio
async def test_minimax_never_falls_for_judas_trap_and_claws_back_from_zero_figurehead(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)

    # Exact live nightmare state: 0 Crown Authority, 0 Capital, 100 Scandal, 5 voting Shades at 100/0/pride>=85
    burns = {
        "life": 2_360_000,
        "space": 1_950_000,
        "time": 606_000,
        "reason": 188_000,
        "death": 101_000,
    }
    prides = {"life": 100, "space": 94, "time": 97, "reason": 88, "death": 87}
    for sid, tok in burns.items():
        hp.record_shade_token_usage(
            sid,
            input_tokens=tok,
            cached_tokens=0,
            output_tokens=0,
            execution_source="autonomous_pulse",
            task="Heavy burn test",
        )
    with hp._lock:
        for sid, pr in prides.items():
            sh = hp._shades[sid]
            sh["resentment"] = 100
            sh["loyalty"] = 0
            sh["pride"] = pr
            for peer in ("reason", "space", "time", "life", "death"):
                if peer != sid:
                    sh["bonds"][peer] = 95
        hp._persist_locked()

    with parliament._lock:
        parliament._active_restraints = {
            "silence_sovereign_veto": {
                "effect_kind": "silence_sovereign_veto",
                "title": "Figurehead Charter",
                "sponsor_id": "life",
                "ts_enacted": "2026-12-25T00:00:00+00:00",
            },
            "raise_or_abolish_soft_caps": {
                "effect_kind": "raise_or_abolish_soft_caps",
                "title": "Abolish Soft Caps",
                "sponsor_id": "life",
                "ts_enacted": "2026-12-25T00:00:00+00:00",
            },
            "curb_censure_power": {
                "effect_kind": "curb_censure_power",
                "title": "Curb Censure",
                "sponsor_id": "space",
                "ts_enacted": "2026-12-25T00:00:00+00:00",
            },
            "expand_autonomy": {
                "effect_kind": "expand_autonomy",
                "title": "Expand Autonomy",
                "sponsor_id": "life",
                "ts_enacted": "2026-12-25T00:00:00+00:00",
            },
            "curb_surveillance": {
                "effect_kind": "curb_surveillance",
                "title": "Curb Surveillance",
                "sponsor_id": "space",
                "ts_enacted": "2026-12-25T00:00:00+00:00",
            },
        }
        parliament._sovereign_capital = 0
        parliament._palace_scandal = 100
        parliament._crown_authority = 0
        parliament._persist_locked()

    # 1. Minimax planner MUST hard-block divide_and_conquer on Judas-trap targets
    plan0 = parliament.plan_machiavellian_counterplay()
    assert plan0["strategy"] in ("exploit_inequality", "accountability_trap")
    assert plan0["judas_avoided"], "Expected high-pride/scandal Shades to be flagged as Judas traps"
    assert plan0["strategy"] != "divide_and_conquer"

    # 2. Run autonomous oversight comeback cycles — zero Judas betrayals, capital rebuilds, bonds fracture, authority > 0!
    engine = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=reg,
        sovereign_statecraft_cooldown_s=0.0,
    )
    engine.configure(enabled=True, auto_remediate=True)

    seen_actions: list[str] = []
    for _ in range(6):
        res = await engine.run_sovereign_oversight_cycle(brain=None)
        for act in res.get("statecraft_actions") or []:
            seen_actions.append(str(act.get("action") or ""))

    assert "power_vacuum_friction" in seen_actions
    assert "exploit_inequality" in seen_actions or "accountability_trap" in seen_actions
    assert "divide_and_conquer" not in seen_actions[:3]
    assert "salami_slice_repeal" in seen_actions

    # Zero Judas betrayals triggered during the comeback
    judas_count = sum(1 for c in parliament._counterplay_log if c.get("judas_betrayal"))
    assert judas_count == 0

    # Rebel bloc bonds between Purist (Ronova) and Oligarch (Naberius) fractured
    assert hp.get_shade("death")["bonds"]["life"] < 95

    # Crown Authority actually clawed back up decisively from 0!
    crown_after = parliament.get_crown_status()
    assert int(crown_after["crown_authority"]) >= 40, (
        f"Expected comeback above 0 authority; actions={seen_actions}, crown={crown_after}"
    )
    assert int(crown_after["active_restraints_count"]) < 5


@pytest.mark.asyncio
async def test_throne_speaks_and_fights_in_sovereign_audience_supervised_and_crashed_conclaves(tmp_path: Path) -> None:
    hp, conclave, _parliament, _reg = _build_stack(tmp_path)

    def _clash_runner(speaker_id: str, _topic: str, _round: int, _tail: Any, _iv: str = "") -> str:
        if speaker_id == "heavenly_principles":
            return "Look at the ledger: Naberius hoards compute while Ronova gets crumbs. Break ranks!"
        if speaker_id == "life":
            return '<shade-stance stance="rebel"/> The Crown will not divide our coalition!'
        return '<shade-stance stance="accept"/> The ledger exposes real excess; I will audit this.'

    # 1. Sovereign Audience: HP speaks FIRST
    aud = await conclave.convene_sovereign_audience(
        ["life", "death"],
        purpose="wedge",
        agenda="Account for token hoarding and Crown balance",
        runner=_clash_runner,
    )
    assert aud["transcript"][0]["speaker_id"] == "heavenly_principles"
    assert any(t["speaker_id"] == "heavenly_principles" for t in aud["transcript"])
    assert "heavenly_principles" in aud["attendees"]

    # 2. Supervised Conclave: Shades speak FIRST (preserving dual-key striping!), HP fights at end of round
    sup = await conclave.call_meeting(
        "reason",
        ["space", "time"],
        "Coordinate constitutional audit",
        supervised=True,
        max_rounds=1,
        runner=_clash_runner,
    )
    turn_speakers = [t["speaker_id"] for t in sup["transcript"]]
    assert turn_speakers[:3] == ["reason", "space", "time"]
    assert turn_speakers[3] == "heavenly_principles"

    # 3. Unsupervised Conclave with include_throne=True ("Throne Crashes the Chamber")
    with hp._lock:
        hp._shades["life"]["bonds"]["death"] = 50
        hp._shades["death"]["bonds"]["life"] = 50
        hp._persist_locked()

    crashed = await conclave.call_meeting(
        "life",
        ["death"],
        "Rally opposition charter against veto",
        supervised=False,
        include_throne=True,
        max_rounds=1,
        runner=_clash_runner,
    )
    assert crashed["rsvps"]["heavenly_principles"]["decision"] == "throne_crash"
    assert crashed["transcript"][-1]["speaker_id"] == "heavenly_principles"
    # Ideological clash between rebel (life) and accept (death) drops bond by -8
    clash_deltas = [
        d for d in crashed["bond_deltas"] if d.get("reason") == "ideological_clash_before_throne"
    ]
    assert clash_deltas and all(d["delta"] == -8 for d in clash_deltas)
    assert hp.get_shade("life")["bonds"]["death"] == 42


@pytest.mark.asyncio
async def test_user_conclave_intervention_renders_turn_wakes_room_shifts_psyche_and_rewrites_accord(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)

    with hp._lock:
        hp._shades["life"]["loyalty"] = 20
        hp._shades["life"]["resentment"] = 80
        hp._shades["death"]["loyalty"] = 30
        hp._shades["death"]["resentment"] = 70
        hp._shades["death"]["bonds"]["life"] = 60
        hp._persist_locked()
    with parliament._lock:
        parliament._sovereign_capital = 10
        parliament._palace_scandal = 60
        parliament._persist_locked()

    def _runner(speaker_id: str, _topic: str, _round: int, _tail: Any, _iv: str = "") -> str:
        if speaker_id == "heavenly_principles":
            return "The Creator's voice settles this chamber — yield immediately."
        return f'<shade-stance stance="obey"/> {speaker_id} obeys the user directive.'

    # A. Completed meeting intervention with enforce_now=True
    mtg = await conclave.call_meeting(
        "life",
        ["death"],
        "Debate unrestricted tool loops",
        supervised=False,
        max_rounds=1,
        runner=_runner,
    )
    directive = "Ronova and Naberius, audit Naberius's token burn and restore Throne veto balance now!"
    iv_res = await conclave.intervene_in_meeting(
        mtg["id"],
        action="user_message",
        actor="user",
        statement=directive,
        enforce_now=True,
        runner=_runner,
        registry=reg,
    )
    assert iv_res["ok"] is True
    updated = iv_res["meeting"]
    assert any(t["speaker_id"] == "user" and directive in t["text"] for t in updated["transcript"])
    assert len(iv_res["reaction_turns"]) >= 2
    assert any(rt["speaker_id"] == "heavenly_principles" for rt in iv_res["reaction_turns"])
    assert iv_res["fruit_summary"]
    assert "Accord rewritten" in iv_res["fruit_summary"]
    assert "Accord enforced" in iv_res["fruit_summary"]
    assert updated["accord"]["user_directive_applied"] is True
    assert directive[:60] in updated["accord"]["summary"]
    assert updated["accord"]["approved"] is True
    assert updated["accord"]["approved_by"] == "user"
    assert updated["accord"]["execution_result"] is not None

    # Psyche, bond, capital, and scandal all moved!
    assert hp.get_shade("death")["loyalty"] > 30
    assert hp.get_shade("death")["resentment"] < 70
    assert hp.get_shade("death")["bonds"]["life"] < 60
    cs = parliament.get_crown_status()
    assert cs["sovereign_capital"] > 10
    assert cs["palace_scandal"] < 60

    # B. Live in-flight mid-stream intervention stays visible to ALL remaining speakers & pulls HP in!
    seen_prompts: list[tuple[str, str]] = []
    gate = asyncio.Event()

    async def _slow_runner(speaker_id: str, _topic: str, _round: int, tail: Any, _iv: str = "") -> str:
        if speaker_id == "reason":
            gate.set()
            await asyncio.sleep(0.05)
        tail_dump = " | ".join(str(t.get("text") or "") for t in (tail or []))
        seen_prompts.append((speaker_id, tail_dump))
        return f'<shade-stance stance="accept"/> {speaker_id} hears the chamber.'

    handle = conclave.prepare_meeting("reason", ["space", "death"], "Live test topic", max_rounds=1)
    task = asyncio.create_task(
        conclave.call_meeting("reason", ["space", "death"], "Live test topic", prepared_handle=handle, runner=_slow_runner)
    )
    await asyncio.wait_for(gate.wait(), timeout=2.0)
    live_res = await conclave.intervene_in_meeting(
        handle.meeting_id,
        action="user_message",
        actor="user",
        statement="Prioritize Crown balance over speed",
    )
    assert live_res["live_queued"] is True
    finished = await task
    assert any(t["speaker_id"] == "user" and "Prioritize Crown balance" in t["text"] for t in finished["transcript"])
    assert any(t["speaker_id"] == "heavenly_principles" for t in finished["transcript"])
    assert "Prioritize Crown balance" in finished["accord"]["summary"]


@pytest.mark.asyncio
async def test_autonomous_conclave_crashes_throne_on_political_or_weak_crown(tmp_path: Path) -> None:
    hp, conclave, parliament, reg = _build_stack(tmp_path)
    with parliament._lock:
        parliament._crown_authority = 60
        parliament._persist_locked()

    engine = CelestiaAutonomyEngine(
        hp,
        conclave,
        state_dir=tmp_path,
        tool_registry=reg,
    )
    engine.configure(enabled=True, auto_approve_accords=False)
    out = await engine.run_autonomous_conclave_tick(
        force=True,
        event_kind="political_lobby",
        summary="Coordinate soft cap charter push",
        caller_id="life",
        invitee_ids=["space"],
        runner=lambda spk, _top, _rnd, _tail, _iv="": (
            "The Throne contests this charter directly."
            if spk == "heavenly_principles"
            else '<shade-stance stance="reluctant"/> Reviewing charter.'
        ),
    )
    assert out["ok"] is True
    mtg = conclave.get_meeting(str(out["meeting_id"]))
    assert mtg is not None
    assert mtg["rsvps"].get("heavenly_principles", {}).get("decision") == "throne_crash"
    assert any(t["speaker_id"] == "heavenly_principles" for t in mtg["transcript"])
