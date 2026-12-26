from __future__ import annotations

from pathlib import Path

import pytest

from core.shade_conclave import ShadeConclaveManager
from core.shade_memory.conversation_tracks import (
    MAX_CHAMBER_TURNS,
    MAX_MEMORIES_PER_SHADE,
    MAX_SOVEREIGN_MEMORIES,
    append_chamber_turn,
    build_conclave_turn_prompt,
    build_user_conclave_turn,
    format_chamber_directives_block,
    format_transcript_tail,
    next_transcript_position,
    normalize_chamber_conversations,
    rank_shade_memories,
    record_shade_memory_entry,
    record_sovereign_memory_entry,
    serialize_chamber_conversations,
)
from core.shades import HeavenlyPrinciples


def _name(entity_id: str) -> str:
    return {
        "reason": "Logos",
        "space": "Asmoday",
        "time": "Istaroth",
        "life": "Naberius",
        "death": "Ronova",
        "economy": "Gremory",
        "heavenly_principles": "The Heavenly Principles",
        "user": "The User",
    }.get(entity_id, entity_id)


def test_chamber_conversations_normalize_append_and_serialize() -> None:
    assert normalize_chamber_conversations(None) == {}
    raw = {
        "reason": [{"role": "user", "content": f"m{i}"} for i in range(6)] + ["bad"],
        "invalid": "not-a-list",
    }
    norm = normalize_chamber_conversations(raw, max_turns=4)
    assert list(norm.keys()) == ["reason"]
    assert [m["content"] for m in norm["reason"]] == ["m2", "m3", "m4", "m5"]

    skipped = append_chamber_turn(norm, "reason", "hi", "", ts="2026-12-26T00:00:00Z", max_turns=4)
    assert skipped is None

    pair = append_chamber_turn(
        norm,
        "reason",
        "  state your case  ",
        "Order prevails.",
        stance="accept",
        model="test-model",
        mood_state="focused",
        ts="2026-12-26T00:00:00Z",
        max_turns=4,
    )
    assert pair is not None
    u_turn, a_turn = pair
    assert u_turn["role"] == "user"
    assert u_turn["content"] == "state your case"
    assert a_turn["entity_id"] == "reason"
    assert a_turn["stance"] == "accept"
    assert a_turn["model"] == "test-model"
    assert len(norm["reason"]) == 4

    serialized = serialize_chamber_conversations(norm, max_turns=2)
    assert len(serialized["reason"]) == 2
    assert serialized["reason"][0]["id"] == u_turn["id"]
    assert serialized["reason"][1]["id"] == a_turn["id"]


def test_sovereign_memory_recording_and_trimming() -> None:
    mems: list[dict] = []
    assert record_sovereign_memory_entry(mems, "   ", max_memories=3) == []

    for i in range(5):
        mems = record_sovereign_memory_entry(
            mems,
            f"  Decree   number {i} " + ("x" * 220),
            ts=f"2026-12-26T00:00:0{i}Z",
            max_memories=3,
        )
    assert len(mems) == 3
    assert mems[0]["summary"].startswith("Decree number 2")
    assert len(mems[-1]["summary"]) == 200
    assert mems[-1]["id"].startswith("sov_")


def test_shade_memory_folding_eviction_and_ranking() -> None:
    shade: dict = {"id": "reason", "memories": []}

    e1 = record_shade_memory_entry(
        shade,
        kind="triumph",
        summary="Passed audit 1",
        weight=4,
        ts="2026-12-26T00:00:01Z",
        max_memories=3,
    )
    e2 = record_shade_memory_entry(
        shade,
        kind="triumph",
        summary="Passed audit 2",
        weight=5,
        ts="2026-12-26T00:00:02Z",
        max_memories=3,
    )
    assert e1 is e2
    assert e2["count"] == 2
    assert "Completed 2 consecutive clean orders" in e2["summary"]

    record_shade_memory_entry(
        shade,
        kind="grievance",
        summary="Major censure",
        weight=9,
        ts="2026-12-26T00:00:03Z",
        max_memories=3,
    )
    record_shade_memory_entry(
        shade,
        kind="rivalry",
        summary="Clashed with Ronova",
        weight=6,
        actors=["reason", "death"],
        ts="2026-12-26T00:00:04Z",
        max_memories=3,
    )
    # Adding one more unpinned low-weight memory should evict the lowest unpinned entry, keeping the pinned grievance
    record_shade_memory_entry(
        shade,
        kind="edict",
        summary="Routine edict",
        weight=3,
        ts="2026-12-26T00:00:05Z",
        max_memories=3,
    )
    assert len(shade["memories"]) == 3
    assert any(m["summary"] == "Major censure" and m["pinned"] for m in shade["memories"])

    ranked = rank_shade_memories(shade["memories"], limit=2)
    assert len(ranked) == 2
    assert ranked[0]["summary"] == "Major censure"
    assert ranked[1]["summary"] == "Clashed with Ronova"
    assert rank_shade_memories(None, limit=2) == []


def test_conclave_transcript_helpers_and_prompt_builder() -> None:
    transcript = [
        {"round": 1, "turn_seq": 1, "speaker_id": "reason", "stance": "accept", "text": "Logic demands proof."},
        {"round": 2, "turn_seq": 2, "speaker_id": "death", "stance": "rebel", "text": "Audit before trusting." * 20},
    ]
    tail = format_transcript_tail(transcript, _name, limit=1, max_text_chars=30, default_stance="accept")
    assert tail == "- Ronova [rebel]: " + ("Audit before trusting." * 20)[:30]

    directives = format_chamber_directives_block(
        [
            {"actor": "user", "text": "Hold steady."},
            {"actor": "heavenly_principles", "text": "Answer plainly."},
            {"actor": "space", "text": "Check the diff."},
            {"actor": "reason", "text": "  "},
        ],
        _name,
    )
    assert "[CHAMBER INTERJECTIONS & USER DIRECTIVES" in directives
    assert "- THE USER (PRIMORDIAL VOICE): Hold steady." in directives
    assert "- THE HEAVENLY PRINCIPLES: Answer plainly." in directives
    assert "- Asmoday: Check the diff." in directives

    fallback_user = format_chamber_directives_block(
        (), _name, intervention_note="Proceed.", intervention_actor="user"
    )
    assert fallback_user == "THE USER ADDRESSED THE CHAMBER: Proceed.\n"

    prompt_r1 = build_conclave_turn_prompt(
        topic="Memory split",
        round_num=1,
        purpose="conclave",
        is_sovereign=False,
        transcript_tail=transcript,
        entity_name_fn=_name,
        rejected_names=["Istaroth"],
    )
    assert "Round 1: Stake your distinct initial position" in prompt_r1
    assert "Istaroth declined to attend" in prompt_r1
    assert "<shade-stance" in prompt_r1

    prompt_hp = build_conclave_turn_prompt(
        topic="Memory split",
        round_num=2,
        purpose="conclave",
        is_sovereign=True,
        transcript_tail=transcript,
        entity_name_fn=_name,
        throne_brief="[THRONE BRIEF]",
    )
    assert "[THRONE BRIEF]" in prompt_hp
    assert "Engage DIRECTLY" in prompt_hp
    assert "sovereign intellect" in prompt_hp

    assert next_transcript_position([], increment_round=True) == (1, 1)
    assert next_transcript_position([], increment_round=False) == (1, 0)
    assert next_transcript_position(transcript, increment_round=True) == (3, 3)
    assert next_transcript_position(transcript, increment_round=False) == (2, 2)

    u_turn = build_user_conclave_turn("Order restored.", round_num=3, turn_seq=3, ts="2026-12-26T00:00:00Z")
    assert u_turn["speaker_id"] == "user"
    assert u_turn["stance"] == "decree"
    assert u_turn["model"] == "primordial-voice"
    assert u_turn["text"] == "Order restored."


def test_monolith_hooks_preserve_state_and_constants(tmp_path: Path) -> None:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    hp._append_chamber_turn("logos", "hello", "Greetings.", stance="accept", model="m1", mood_state="focused")
    hp.record_sovereign_memory("Split conversation tracks cleanly.")
    conv = hp.get_chamber_conversation("reason")
    assert len(conv) == 2
    assert conv[1]["content"] == "Greetings."

    reloaded = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    assert len(reloaded.get_chamber_conversation("reason")) == 2
    assert any("Split conversation tracks cleanly." in m["summary"] for m in reloaded._sovereign_memories)
    assert MAX_CHAMBER_TURNS == 40
    assert MAX_MEMORIES_PER_SHADE == 25
    assert MAX_SOVEREIGN_MEMORIES == 25

    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    assert conclave._entity_name("reason") == "Logos"
