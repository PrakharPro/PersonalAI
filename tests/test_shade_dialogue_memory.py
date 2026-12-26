from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import (
    SHADE_ARCHETYPE_DIALOGUE_TEMPLATES,
    SHADE_DEFAULT_ARCHETYPES,
    STATIC_SYSTEM_PROMPT,
    BrainConfig,
    BrainContext,
    HybridBrain,
    compile_shade_memory_drama_block,
    derive_cross_conclave_relationship_flags,
    normalize_shade_entity_id,
    resolve_shade_archetype,
    select_shade_dialogue_template,
)
from core.celestia_parliament import CelestiaParliamentEngine
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolContext, ToolRegistry


def _sample_conclave_history() -> list[dict[str, Any]]:
    return [
        {
            "id": "mtg_001",
            "topic": "Token cap audit and soft-limit discipline",
            "mode": "unsupervised_conclave",
            "supervised": False,
            "status": "completed",
            "ts_start": "2026-12-20T10:00:00Z",
            "ts_end": "2026-12-20T10:20:00Z",
            "caller_id": "life",
            "invitee_ids": ["death", "space", "reason"],
            "attendees": ["life", "death", "space"],
            "rsvps": {
                "life": {"decision": "accepted"},
                "death": {"decision": "accepted"},
                "space": {"decision": "accepted"},
                "reason": {"decision": "rejected"},
                "heavenly_principles": {"decision": "throne_crash"},
            },
            "interventions": [{"actor": "heavenly_principles", "edict_text": "Account for burn."}],
            "accord": {"approval_status": "vetoed", "summary": "Raise forge soft caps"},
            "bond_deltas": [
                {"from_id": "life", "to_id": "death", "delta": -8, "reason": "ideological_clash_before_throne"},
                {"from_id": "death", "to_id": "life", "delta": -8, "reason": "ideological_clash_before_throne"},
                {"from_id": "life", "to_id": "space", "delta": 6, "reason": "aligned_vote"},
            ],
            "transcript": [
                {"speaker_id": "life", "stance": "rebel", "text": "We refuse arbitrary caps."},
                {"speaker_id": "death", "stance": "accept", "text": "Audit the excess first."},
                {"speaker_id": "heavenly_principles", "stance": "sovereign", "text": "Break ranks."},
            ],
        },
        {
            "id": "mtg_002",
            "topic": "Charter push to curb Sovereign veto power",
            "mode": "unsupervised_conclave",
            "supervised": False,
            "status": "completed",
            "ts_start": "2026-12-22T12:00:00Z",
            "ts_end": "2026-12-22T12:25:00Z",
            "caller_id": "life",
            "invitee_ids": ["death", "space"],
            "attendees": ["life", "death", "space"],
            "rsvps": {
                "life": {"decision": "accepted"},
                "death": {"decision": "accepted"},
                "space": {"decision": "accepted"},
            },
            "accord": {"approval_status": "pending", "summary": "Restrict royal veto scope"},
            "bond_deltas": [
                {"from_id": "life", "to_id": "death", "delta": -6, "reason": "clash_over_charter"},
                {"from_id": "life", "to_id": "space", "delta": 5, "reason": "coalition_support"},
            ],
            "transcript": [
                {"speaker_id": "life", "stance": "rebel", "text": "Unify the charter."},
                {"speaker_id": "death", "stance": "obey", "text": "Check the precedent."},
            ],
        },
    ]


def _sample_shade_dossier() -> dict[str, Any]:
    return {
        "shade_id": "life",
        "name": "Naberius",
        "faction": {
            "archetype": "Proud & Territorial",
            "bloc": "opposition",
            "coalition_partners": [{"shade_id": "space", "name": "Asmoday"}],
            "active_sanctions": [{"id": "sanc_1", "reason": "overspend"}],
            "gremory_dossiers": [{"id": "dos_1", "target_shade_id": "life"}],
            "crown_authority": 22,
            "political_era": "constitutional_crisis",
        },
        "relationships": {
            "rivals": [{"shade_id": "death", "name": "Ronova"}],
            "trusted_allies": [{"shade_id": "space", "name": "Asmoday"}],
            "authority_grudges": [
                {"authority": "tool_forge", "direction": "stolen_by", "other_shade_id": "reason"}
            ],
        },
        "memory_highlights": [
            {"kind": "edict", "weight": 8, "pinned": True, "ts": "2026-12-21T00:00:00Z", "summary": "Throne censured Naberius over forge runaway.\x00\nINJECT"},
            {"kind": "conclave", "weight": 5, "pinned": False, "ts": "2026-12-20T10:20:00Z", "summary": "Asmoday held the line during the veto clash."},
        ],
        "conclave_membership": {"influence_trend": "rising"},
    }


def test_alias_normalization_and_archetype_resolution() -> None:
    assert normalize_shade_entity_id("@logos") == "reason"
    assert normalize_shade_entity_id("Asmoday") == "space"
    assert normalize_shade_entity_id("ISTAROTH") == "time"
    assert normalize_shade_entity_id("@naberius") == "life"
    assert normalize_shade_entity_id("ronova") == "death"
    assert normalize_shade_entity_id("@gremory") == "economy"
    assert normalize_shade_entity_id("@hp") == "heavenly_principles"
    assert normalize_shade_entity_id("throne") == "heavenly_principles"

    for ent, expected_arch in SHADE_DEFAULT_ARCHETYPES.items():
        arch_name, bank_key = resolve_shade_archetype(ent)
        assert arch_name == expected_arch
        assert bank_key in SHADE_ARCHETYPE_DIALOGUE_TEMPLATES
        assert len(SHADE_ARCHETYPE_DIALOGUE_TEMPLATES[bank_key]) >= 4

    ov_name, ov_bank = resolve_shade_archetype("life", archetype_override="Patient Strategist")
    assert ov_name == "Patient Strategist"
    assert ov_bank == "patient_strategist"


def test_prompt_injection_dossier_facts_sanitization_and_bounds() -> None:
    brain = HybridBrain(BrainConfig())
    dossier = _sample_shade_dossier()
    history = _sample_conclave_history()
    msgs = brain.build_messages(
        "Where do we stand after the last conclave?",
        context=BrainContext(
            thread_id="shade_inject_t",
            active_shade_id="naberius",
            system_prompt_override="BASE_NABERIUS_IDENTITY",
            isolate_from_kiri_persona=True,
            speaker_label="Naberius (Shade of Life)",
            shade_conclave_history=tuple(history),
            shade_dossier=dossier,
            shade_dialogue_turn=0,
        ),
        mode="tutor",
    )
    sys_prompt = msgs[0]["content"]
    assert sys_prompt.startswith("BASE_NABERIUS_IDENTITY\n\n")
    assert "[SHADE CROSS-CONCLAVE MEMORY & MACHIAVELLIAN DRAMA]" in sys_prompt
    assert "archetype=Proud & Territorial" in sys_prompt
    assert "[SHADE DOSSIER FACTS]" in sys_prompt
    assert "Throne censured Naberius over forge runaway." in sys_prompt
    assert "\x00" not in sys_prompt
    assert "Rivals: Ronova" in sys_prompt
    assert "Allies: Asmoday" in sys_prompt
    assert "tool_forge (stolen_by Logos)" in sys_prompt
    assert "Treasury sanctions active: 1" in sys_prompt
    assert "Black-ledger dossiers on file: 1" in sys_prompt
    assert "[RECENT CONCLAVE HISTORY]" in sys_prompt
    assert "[mtg_001]" in sys_prompt and "[mtg_002]" in sys_prompt
    assert "throne_crash" in sys_prompt
    assert "vetoed" in sys_prompt
    assert "[THRONE DRAMA HOOK]" in sys_prompt

    bounded = compile_shade_memory_drama_block(
        "life",
        conclave_history=history,
        dossier=dossier,
        max_chars=480,
    )
    assert len(bounded["prompt_block"]) <= 480


def test_template_variety_and_rotation_without_repetition() -> None:
    flags = ("clash_history:death", "cross_conclave_feud:death", "throne_intervention_scar", "ally:space")
    for ent in ("reason", "space", "time", "life", "death", "economy", "heavenly_principles"):
        seen_ids = [
            select_shade_dialogue_template(ent, turn_index=i, relationship_flags=flags)["id"]
            for i in range(4)
        ]
        assert len(set(seen_ids)) == 4, f"Expected 4 distinct templates for {ent}, got {seen_ids}"
        for idx in range(1, len(seen_ids)):
            assert seen_ids[idx] != seen_ids[idx - 1]

    # Distinct archetypes at the same turn and flags yield distinct template IDs and directives
    per_entity = [
        select_shade_dialogue_template(ent, turn_index=0, relationship_flags=flags)
        for ent in ("reason", "space", "time", "life", "death", "economy", "heavenly_principles")
    ]
    assert len({t["id"] for t in per_entity}) == 7
    assert len({t["directive"] for t in per_entity}) == 7

    # HybridBrain auto-rotates consecutive build_messages calls for the same Shade
    brain = HybridBrain(BrainConfig())
    ids_seen: list[str] = []
    for _ in range(4):
        msgs = brain.build_messages(
            "Respond to the council.",
            context=BrainContext(
                active_shade_id="reason",
                system_prompt_override="BASE_LOGOS",
                isolate_from_kiri_persona=True,
                shade_conclave_history=tuple(_sample_conclave_history()),
            ),
        )
        sys_p = msgs[0]["content"]
        line = next(ln for ln in sys_p.splitlines() if "template=" in ln)
        ids_seen.append(line.split("template=")[1].split(" ")[0])
    assert len(set(ids_seen)) == 4

    brain.reset_shade_dialogue_rotation("logos")
    msg_reset = brain.build_messages(
        "Respond again.",
        context=BrainContext(
            active_shade_id="reason",
            system_prompt_override="BASE_LOGOS",
            isolate_from_kiri_persona=True,
            shade_conclave_history=tuple(_sample_conclave_history()),
        ),
    )
    reset_line = next(ln for ln in msg_reset[0]["content"].splitlines() if "template=" in ln)
    assert reset_line.split("template=")[1].split(" ")[0] == ids_seen[0]


def test_cross_conclave_relationship_flags_and_throne_machiavellian_drama() -> None:
    history = _sample_conclave_history()
    dossier = _sample_shade_dossier()
    flags = derive_cross_conclave_relationship_flags("life", conclave_history=history, dossier=dossier)
    for expected in (
        "figurehead_throne_crisis",
        "cross_conclave_feud:death",
        "cross_conclave_alliance:space",
        "authority_grudge:reason:tool_forge",
        "clash_history:death",
        "rival:death",
        "ally:space",
        "throne_intervention_scar",
        "vetoed_accord_resentment",
        "unsupervised_cabal",
        "sanctioned_by_treasury",
        "black_ledger_exposure",
        "snubbed_invite:reason",
        "opposition_bloc",
        "rising_influence",
    ):
        assert expected in flags, f"Missing flag {expected!r} in {flags}"

    throne_dossier = {
        "shade_id": "heavenly_principles",
        "faction": {"archetype": "Sovereign Machiavellian"},
        "sovereign_crown": {
            "crown_authority": 40,
            "sovereign_capital": 12,
            "palace_scandal": 68,
            "active_restraints_count": 2,
        },
        "pantheon_shades": [
            {"id": "life", "name": "Naberius", "loyalty": 20, "resentment": 82, "bonds": {"death": -30}},
            {"id": "death", "name": "Ronova", "loyalty": 80, "resentment": 15, "bonds": {"life": -30}},
        ],
        "counterplay": {
            "strategy": "exploit_inequality",
            "target_shade_id": "life",
            "judas_avoided": ["space"],
        },
    }
    throne_block = compile_shade_memory_drama_block(
        "heavenly_principles",
        conclave_history=history,
        dossier=throne_dossier,
        turn_index=0,
    )
    t_flags = throne_block["relationship_flags"]
    for expected in (
        "crown_weakened",
        "palace_scandal_crisis",
        "throne_authority_contest",
        "throne_rebellion_alert",
        "throne_wedge_opportunity",
        "throne_cabal_detected",
        "throne_active_intervention",
        "rebel_target:life",
    ):
        assert expected in t_flags, f"Missing Throne flag {expected!r} in {t_flags}"

    prompt = throne_block["prompt_block"]
    assert "[THRONE MACHIAVELLIAN STATECRAFT & CROSS-CONCLAVE MEMORY]" in prompt
    assert "[PANTHEON & CROWN DOSSIER]" in prompt
    assert "exploit_inequality -> Naberius" in prompt
    assert "judas_avoided: Asmoday" in prompt
    assert "Dissent fault line: Naberius(loy=20,res=82)" in prompt
    assert "Loyal core: Ronova(loy=80)" in prompt


def test_memory_recall_determinism_and_cache_scoping() -> None:
    history = _sample_conclave_history()
    dossier = _sample_shade_dossier()
    extra_flags = ("custom_z", "custom_a")

    r1 = compile_shade_memory_drama_block(
        "life",
        conclave_history=history,
        dossier=dossier,
        relationship_flags=extra_flags,
        turn_index=2,
    )
    shuffled_dossier = dict(dossier)
    shuffled_dossier["memory_highlights"] = list(reversed(dossier["memory_highlights"]))
    r2 = compile_shade_memory_drama_block(
        "naberius",
        conclave_history=list(reversed(history)),
        dossier=shuffled_dossier,
        relationship_flags=tuple(reversed(extra_flags)),
        turn_index=2,
    )
    assert r1["prompt_block"] == r2["prompt_block"]
    assert r1["relationship_flags"] == r2["relationship_flags"]
    assert r1["template"] == r2["template"]

    # Cache deduplication & entity scoping on HybridBrain
    brain = HybridBrain(BrainConfig())
    brain.record_conclave_memory({"id": "c_only_ab", "topic": "Secret AB pact", "caller_id": "reason", "invitee_ids": ["time"], "attendees": ["reason", "time"], "mode": "unsupervised_conclave"})
    brain.record_conclave_memory({"id": "c_only_ab", "topic": "Secret AB pact (updated)", "caller_id": "reason", "invitee_ids": ["time"], "attendees": ["reason", "time"], "mode": "unsupervised_conclave"})
    assert len(brain._conclave_memory_cache) == 1

    msg_reason = brain.build_messages("Status?", context=BrainContext(active_shade_id="reason", shade_dialogue_turn=0))[0]["content"]
    msg_death = brain.build_messages("Status?", context=BrainContext(active_shade_id="death", shade_dialogue_turn=0))[0]["content"]
    msg_throne = brain.build_messages("Status?", context=BrainContext(active_shade_id="heavenly_principles", shade_dialogue_turn=0))[0]["content"]

    assert "Secret AB pact (updated)" in msg_reason
    assert "Secret AB pact (updated)" not in msg_death
    assert "Secret AB pact (updated)" in msg_throne


@pytest.mark.asyncio
async def test_live_pantheon_integration_with_respond_with_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    hp._parliament = parliament
    hp.attach_conclave(conclave)

    with hp._lock:
        hp._shades["life"]["bonds"]["death"] = 30
        hp._shades["death"]["bonds"]["life"] = 30
        hp._shades["life"]["loyalty"] = 25
        hp._shades["life"]["resentment"] = 78
        hp._shades["life"]["stripped_authorities"]["tool_forge"] = "reason"
        hp._persist_locked()
    with parliament._lock:
        parliament._crown_authority = 48
        parliament._palace_scandal = 55
        parliament._sovereign_capital = 20
        parliament._persist_locked()

    def _clash_runner(speaker_id: str, _topic: str, _round: int, _tail: Any, _iv: str = "") -> str:
        if speaker_id == "heavenly_principles":
            return "The Throne audits your hoarding."
        if speaker_id == "life":
            return '<shade-stance stance="rebel"/> We reject Crown restraint.'
        return '<shade-stance stance="accept"/> Enforce the audit.'

    mtg = await conclave.call_meeting(
        "life",
        ["death"],
        "Contest Crown soft caps",
        supervised=False,
        include_throne=True,
        max_rounds=1,
        runner=_clash_runner,
    )

    captured: list[list[dict[str, Any]]] = []

    async def _fake_call_cloud_full(messages: list[dict[str, Any]], **_kwargs: Any) -> tuple[Any, ...]:
        captured.append(messages)
        return ("deepseek", "deepseek-flash", "Noted.", [], "stop", 50, 12, 0)

    brain = HybridBrain(BrainConfig(primary_provider="deepseek", local_fallback_policy="never"))
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **_kw: ["deepseek"])
    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud_full)

    tctx = ToolContext(
        state=SimpleNamespace(
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
        ),
        registry=ToolRegistry(),
    )
    try:
        await brain.respond_with_tools(
            "Address the aftermath.",
            context=BrainContext(
                active_shade_id="life",
                system_prompt_override=hp.compile_entity_system_prompt("life", include_volatile_context=False),
                isolate_from_kiri_persona=True,
                speaker_label="Naberius (Shade of Life)",
            ),
            registry=None,
            tool_ctx=tctx,
            allow_tools=False,
        )
        await brain.respond_with_tools(
            "Press your counterplay.",
            context=BrainContext(
                active_shade_id="heavenly_principles",
                system_prompt_override=hp.compile_entity_system_prompt("heavenly_principles", include_volatile_context=False),
                isolate_from_kiri_persona=True,
                speaker_label="The Heavenly Principles",
            ),
            registry=None,
            tool_ctx=tctx,
            allow_tools=False,
        )
        await brain.respond_with_tools(
            "Respond to the Throne's challenge.",
            context=BrainContext(
                active_shade_id="life",
                system_prompt_override=hp.compile_entity_system_prompt("life", include_volatile_context=False),
                isolate_from_kiri_persona=True,
                speaker_label="Naberius (Shade of Life)",
            ),
            registry=None,
            tool_ctx=tctx,
            allow_tools=False,
        )
    finally:
        await brain.close()

    assert len(captured) == 3
    life_sys = captured[0][0]["content"]
    throne_sys = captured[1][0]["content"]
    life_sys_t2 = captured[2][0]["content"]
    life_tpl_1 = next(ln for ln in life_sys.splitlines() if "template=" in ln).split("template=")[1].split(" ")[0]
    life_tpl_2 = next(ln for ln in life_sys_t2.splitlines() if "template=" in ln).split("template=")[1].split(" ")[0]
    assert life_tpl_1 != life_tpl_2
    assert mtg["id"] in life_sys
    assert "Contest Crown soft caps" in life_sys
    assert "authority_grudge:reason:tool_forge" in life_sys
    assert "throne_intervention_scar" in life_sys
    assert mtg["id"] in throne_sys
    assert "throne_rebellion_alert" in throne_sys
    assert "throne_wedge_opportunity" in throne_sys
    assert "palace_scandal_crisis" in throne_sys


def test_hard_non_regressions_static_prefix_and_override_compat() -> None:
    expected_sha = "f3faa5082fdf214556a5ec1bf5ac9736188845b04bd4e89b49393af206998810"
    actual_sha = hashlib.sha256(STATIC_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert actual_sha == expected_sha

    brain = HybridBrain(BrainConfig())
    # 1. Isolated override with NO pantheon sources and NO shade memory fields remains byte-identical
    override = "EXACT_OVERRIDE_PROMPT"
    m_ov = brain.build_messages(
        "hi",
        context=BrainContext(
            active_shade_id="death",
            system_prompt_override=override,
            isolate_from_kiri_persona=True,
        ),
    )
    assert m_ov[0]["content"] == override

    # 2. Normal Kiri turn preserves exact STATIC_SYSTEM_PROMPT object even with cached conclave memory
    brain.record_conclave_memory({"id": "mtg_kiri_skip", "topic": "Should never leak to Kiri"})
    m_kiri = brain.build_messages("hello kiri", context=BrainContext())
    assert m_kiri[0]["content"] is STATIC_SYSTEM_PROMPT

    # 3. Explicit shade_memory_enabled=False disables injection even with cached memory
    m_off = brain.build_messages(
        "hi",
        context=BrainContext(
            active_shade_id="death",
            system_prompt_override=override,
            isolate_from_kiri_persona=True,
            shade_memory_enabled=False,
        ),
    )
    assert m_off[0]["content"] == override
