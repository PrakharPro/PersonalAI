from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.shade_conclave import ShadeConclaveManager
from core.shade_memory.memory_tracks import (
    MAX_TRACK_DECISIONS,
    MAX_TRACK_RELATIONS,
    SHADE_PERSONALITY_TRAITS,
    ShadeMemoryTrack,
    normalize_shade_memory_track,
    record_conclave_outcome_to_track,
)
from core.shade_memory.persona_prompts import (
    DIALOGUE_TONE_PROFILES,
    build_shade_persona_prompt,
    render_memory_flavored_offline_turn,
    select_dialogue_tone,
)
from core.shades import HeavenlyPrinciples


def test_shade_memory_track_roundtrip_bounds_and_persistence(tmp_path: Path) -> None:
    raw = {
        "notable_decisions": [
            {"meeting_id": f"m{i}", "topic": f"Topic {i}", "outcome": "completed", "summary": f"Sum {i}"}
            for i in range(MAX_TRACK_DECISIONS + 4)
        ],
        "grudges": {
            f"target_{i}": {"intensity": 10 + i, "reason": f"clash {i}", "meeting_id": f"m{i}"}
            for i in range(MAX_TRACK_RELATIONS + 3)
        },
        "alliances": {
            "space": {"intensity": 40, "reason": "aligned_vote", "meeting_id": "m1"},
            "reason": {"intensity": 99, "reason": "self-should-be-ignored"},
        },
        "personality_traits": ["calculating", "  skeptical "],
        "last_dialogue_tone": "invalid_tone",
        "conclaves_attended": 3,
    }
    track = ShadeMemoryTrack.from_dict("reason", raw)
    assert track.shade_id == "reason"
    assert len(track.notable_decisions) == MAX_TRACK_DECISIONS
    assert track.notable_decisions[0]["meeting_id"] == "m4"
    assert len(track.grudges) == MAX_TRACK_RELATIONS
    assert "reason" not in track.alliances
    assert track.last_dialogue_tone == "stoic"
    assert track.conclaves_attended == 3

    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    hp.update_shade_memory_track("logos", track, persist=True)

    reloaded = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    loaded_track = reloaded.get_shade_memory_track("reason")
    assert loaded_track.conclaves_attended == 3
    assert loaded_track.alliances["space"]["intensity"] == 40
    assert reloaded.get_status()["shades"]["reason"]["memory_track"]["conclaves_attended"] == 3
    assert reloaded.get_shade("reason")["memory_track"]["personality_traits"] == ["calculating", "skeptical"]

    norm = normalize_shade_memory_track("economy", None)
    assert norm["personality_traits"] == list(SHADE_PERSONALITY_TRAITS["economy"])
    assert norm["last_dialogue_tone"] == "stoic"


def test_persona_prompt_rotates_tone_and_highlights_present_actors(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    track = ShadeMemoryTrack(
        shade_id="death",
        notable_decisions=[{"meeting_id": "m1", "topic": "Token cap audit", "outcome": "completed", "summary": "Approved limits"}],
        grudges={"life": {"target_id": "life", "intensity": 42, "reason": "overspend_clash", "meeting_id": "m1", "ts": "2026-12-26T00:00:00Z"}},
        alliances={"reason": {"target_id": "reason", "intensity": 28, "reason": "shared_audit", "meeting_id": "m1", "ts": "2026-12-26T00:00:00Z"}},
        personality_traits=list(SHADE_PERSONALITY_TRAITS["death"]),
        last_dialogue_tone="stoic",
        conclaves_attended=2,
    )
    hp.update_shade_memory_track("death", track, persist=True)

    prompt_1 = hp.get_shade_persona_prompt("death", context={"attendees": ["death", "life", "reason"], "round_num": 1})
    tone_1 = hp.get_shade_memory_track("death").last_dialogue_tone
    assert "[CROSS-CONCLAVE MEMORY TRACK & PERSONALITY PROMPT]" in prompt_1
    assert "life (intensity 42): overspend_clash [PRESENT IN CHAMBER]" in prompt_1
    assert "reason (strength 28): shared_audit [PRESENT IN CHAMBER]" in prompt_1
    assert "Token cap audit" in prompt_1
    assert tone_1 in DIALOGUE_TONE_PROFILES

    prompt_2 = hp.get_shade_persona_prompt("death", context={"attendees": ["death", "life", "reason"], "round_num": 2})
    tone_2 = hp.get_shade_memory_track("death").last_dialogue_tone
    assert tone_2 != tone_1
    assert f"`{tone_2}`" in prompt_2

    compiled = hp.compile_entity_system_prompt(
        "death",
        task="Audit token budgets",
        requester="reason",
        conclave_context={"attendees": ["death", "life"], "round_num": 3},
    )
    assert "[CROSS-CONCLAVE MEMORY TRACK & PERSONALITY PROMPT]" in compiled
    assert "overspend_clash [PRESENT IN CHAMBER]" in compiled

    direct_block, direct_tone = build_shade_persona_prompt(
        "death", track, shade_state={"mood_state": "guarded", "resentment": 50}, context={"attendees": ["life"]}
    )
    assert direct_tone in DIALOGUE_TONE_PROFILES
    assert "Active Grudges:" in direct_block


def test_record_conclave_outcome_updates_grudges_alliances_and_events() -> None:
    track = ShadeMemoryTrack(shade_id="life", personality_traits=list(SHADE_PERSONALITY_TRAITS["life"]))
    updated, events = record_conclave_outcome_to_track(
        track,
        meeting_id="mtg_1",
        topic="Soft cap reform",
        outcome_status="completed",
        accord_summary="Raise caps slightly",
        bond_deltas=[
            {"from_id": "life", "to_id": "death", "delta": -8, "reason": "ideological_clash"},
            {"from_id": "life", "to_id": "space", "delta": 4, "reason": "constructive_conclave"},
            {"from_id": "death", "to_id": "life", "delta": -8, "reason": "other_perspective"},
        ],
        stances={"life": "rebel"},
        ts="2026-12-26T00:00:00Z",
    )
    assert updated.conclaves_attended == 1
    assert updated.notable_decisions[-1]["stance"] == "rebel"
    assert updated.grudges["death"]["intensity"] == 16
    assert updated.alliances["space"]["intensity"] == 8
    assert len(events) == 2
    assert {e["kind"] for e in events} == {"rivalry", "triumph"}

    # Reconciling with death softens the grudge and weakens alliance with space on clash
    reconciled, _ = record_conclave_outcome_to_track(
        updated,
        meeting_id="mtg_2",
        topic="Joint charter",
        outcome_status="completed",
        bond_deltas=[
            {"from_id": "life", "to_id": "death", "delta": 20, "reason": "truce"},
            {"from_id": "life", "to_id": "space", "delta": -6, "reason": "split_vote"},
        ],
    )
    assert "death" not in reconciled.grudges
    assert reconciled.alliances["death"]["intensity"] == 40
    assert "space" not in reconciled.alliances
    assert reconciled.grudges["space"]["intensity"] == 12


def test_offline_turn_flavor_and_tone_selection() -> None:
    track = ShadeMemoryTrack(
        shade_id="reason",
        notable_decisions=[{"meeting_id": "m1", "topic": "Invariant charter", "outcome": "completed", "summary": ""}],
        grudges={"space": {"target_id": "space", "intensity": 30, "reason": "rushed_diff", "meeting_id": "m1", "ts": ""}},
        personality_traits=list(SHADE_PERSONALITY_TRAITS["reason"]),
        last_dialogue_tone="stoic",
    )
    tone = select_dialogue_tone(track, mood_state="focused", attendees=["reason", "space"], round_num=1)
    assert tone in DIALOGUE_TONE_PROFILES
    assert tone != "stoic"

    text, used_tone = render_memory_flavored_offline_turn(
        "reason",
        "Logos",
        track,
        topic="Memory split",
        round_num=1,
        mood_state="focused",
        attendees=["reason", "space"],
        entity_name_fn=lambda sid: {"space": "Asmoday"}.get(sid, sid),
    )
    assert "Asmoday" in text
    assert f"(focused/{used_tone})" in text


def test_conclave_manager_persists_cross_conclave_memory(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")

    rec1 = asyncio.run(
        conclave.call_meeting(
            caller_id="reason",
            invitee_ids=["space", "death"],
            topic="Enforce modular shade memory tracks",
            supervised=True,
            max_rounds=1,
        )
    )
    assert rec1["status"] in ("completed", "all_rejected")
    reason_track = hp.get_shade_memory_track("reason")
    assert reason_track.conclaves_attended >= 1
    assert any("modular shade memory" in d["topic"] for d in reason_track.notable_decisions)

    reloaded_hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    reloaded_track = reloaded_hp.get_shade_memory_track("reason")
    assert reloaded_track.conclaves_attended == reason_track.conclaves_attended

    conclave2 = ShadeConclaveManager(reloaded_hp, archive_path=tmp_path / "conclaves.jsonl")
    line = conclave2._offline_turn_text(
        "reason",
        topic="Second audit",
        caller_id="reason",
        round_num=1,
        attendees=rec1.get("attendees") or ["reason", "space"],
    )
    assert "Second audit" in line
    assert "/" in line
