from __future__ import annotations

import json
import random
from pathlib import Path

from core.bus import Priority
from core.dialogue import DialogueEngine, DialogueLine
from core.gate import ReactionIntent
from core.state import CompanionState

POOL_PATH = Path(__file__).resolve().parent.parent / "data" / "dialogue_pool.json"

REQUIRED_CATEGORIES = {
    "distraction_drift_strike1",
    "distraction_drift_strike2",
    "self_corrected",
    "late_night",
    "idle_return",
    "contract_complete",
    "grounded_support",
}


def test_dialogue_pool_json_schema_count_and_tone() -> None:
    raw = json.loads(POOL_PATH.read_text(encoding="utf-8"))
    lines = raw["lines"]
    assert 40 <= len(lines) <= 100

    engine = DialogueEngine.from_file(POOL_PATH)
    assert REQUIRED_CATEGORIES.issubset(set(engine.categories))

    ids = [line.id for line in engine.lines]
    assert len(ids) == len(set(ids)), "Duplicate dialogue line IDs found"

    for line in engine.lines:
        assert 8 <= len(line.text) <= 130
        # Zero emojis / non-BMP characters
        assert all(ord(ch) <= 0x2600 for ch in line.text), f"Emoji/symbol found in {line.id}: {line.text}"
        if line.category == "grounded_support":
            assert line.snark_safe is True
            assert line.pose == "grounded"


def test_hades_anti_repeat_exhausts_unseen_specific_before_evergreen() -> None:
    clock_now = [100.0]
    lines = [
        DialogueLine.from_dict(
            {
                "id": "spec_yt_1",
                "category": "distraction_drift_strike1",
                "tier": "specific",
                "tags": ["youtube"],
                "pose": "side_eye",
                "mood": "side_eye",
                "cooldown_s": 1000,
                "snark_safe": False,
                "text": "Specific YT 1 for {goal}",
            }
        ),
        DialogueLine.from_dict(
            {
                "id": "eg_1",
                "category": "distraction_drift_strike1",
                "tier": "evergreen",
                "tags": [],
                "pose": "side_eye",
                "mood": "side_eye",
                "cooldown_s": 1000,
                "snark_safe": False,
                "text": "Evergreen 1",
            }
        ),
        DialogueLine.from_dict(
            {
                "id": "eg_2",
                "category": "distraction_drift_strike1",
                "tier": "evergreen",
                "tags": [],
                "pose": "side_eye",
                "mood": "side_eye",
                "cooldown_s": 1000,
                "snark_safe": False,
                "text": "Evergreen 2",
            }
        ),
    ]
    engine = DialogueEngine(lines, clock=lambda: clock_now[0], rng=random.Random(7))

    # 1. Unseen specific wins first
    pick1 = engine.select_line("distraction_drift_strike1", tags={"youtube"}, context={"goal": "Thesis"})
    assert pick1 is not None
    assert pick1.line.id == "spec_yt_1"
    assert pick1.rendered_text == "Specific YT 1 for Thesis"

    # 2 & 3. Specific exhausted -> unseen evergreens drain without repeating
    clock_now[0] += 5.0
    pick2 = engine.select_line("distraction_drift_strike1", tags={"youtube"})
    clock_now[0] += 5.0
    pick3 = engine.select_line("distraction_drift_strike1", tags={"youtube"})
    assert pick2 is not None and pick3 is not None
    assert {pick2.line.id, pick3.line.id} == {"eg_1", "eg_2"}

    # 4. All on cooldown -> falls back to LRU while avoiding immediate back-to-back repeat
    clock_now[0] += 5.0
    pick4 = engine.select_line("distraction_drift_strike1", tags={"youtube"})
    assert pick4 is not None
    assert pick4.line.id != pick3.line.id


def test_snark_lock_forces_grounded_support_and_utility_scorer_ranks_specific_higher() -> None:
    engine = DialogueEngine.from_file(POOL_PATH, rng=random.Random(42))
    state = CompanionState()
    state.set_contract("Deep Work")

    pick = engine.select_line("distraction_drift_strike1", tags={"youtube"}, snark_locked=True)
    assert pick is not None
    assert pick.line.category == "grounded_support"
    assert pick.line.snark_safe is True
    assert pick.pose == "grounded"

    high_intent = ReactionIntent(
        rule_id="distraction_drift",
        category="distraction_drift_strike1",
        priority=Priority.NORMAL,
        tags=("youtube", "has_contract"),
        is_distraction_nudge=True,
        strike=1,
    )
    low_intent = ReactionIntent(
        rule_id="idle_return",
        category="idle_return",
        priority=Priority.LOW,
    )
    assert engine.score_intent(high_intent, state) > engine.score_intent(low_intent, state)
