from __future__ import annotations

import json
import math
import random
from pathlib import Path
from typing import Any

import pytest

from core.bus import Priority
from core.dialogue import DialogueEngine, DialogueLine
from core.gate import ReactionIntent
from core.personalities import PERSONALITY_PROFILES, PersonalityProfile
from core.state import CompanionState


# ---------------------------------------------------------------------------
# 1. Fault-tolerant dialogue pool loading
# ---------------------------------------------------------------------------


def test_from_file_handles_corrupt_json_without_raising(tmp_path: Path) -> None:
    pool_file = tmp_path / "broken.json"
    pool_file.write_text('{"version": 1, "lines": [ {bad json', encoding="utf-8")

    engine = DialogueEngine.from_file(pool_file)
    assert engine.lines == ()
    assert engine.categories == ()


def test_from_file_jsonl_skips_malformed_lines_and_keeps_valid(tmp_path: Path) -> None:
    pool_file = tmp_path / "pool.jsonl"
    pool_file.write_text(
        "\n".join(
            [
                json.dumps({"id": "ok_1", "category": "idle_return", "text": "Back already."}),
                "{this is malformed json",
                "42",
                json.dumps({"id": "missing_text", "category": "idle_return"}),
                "",
                json.dumps({"id": "ok_2", "category": "late_night", "text": "Past midnight again."}),
            ]
        ),
        encoding="utf-8",
    )

    engine = DialogueEngine.from_file(pool_file)
    assert [line.id for line in engine.lines] == ["ok_1", "ok_2"]
    assert engine.categories == ("idle_return", "late_night")


def test_from_file_standard_json_skips_invalid_entries_without_aborting(tmp_path: Path) -> None:
    pool_file = tmp_path / "mixed.json"
    payload = {
        "version": 1,
        "lines": [
            {"id": "valid_1", "category": "idle_return", "text": "Good to see you back."},
            "not-a-dict",
            123,
            None,
            {"category": "idle_return", "text": "Missing id"},
            {"id": "missing_cat", "text": "Missing category"},
            {"id": "missing_text", "category": "idle_return"},
            {"id": "   ", "category": "idle_return", "text": "Blank id"},
            {"id": "blank_cat", "category": "  ", "text": "Blank category"},
            {"id": "blank_text", "category": "idle_return", "text": "   "},
            {"id": ["bad"], "category": "idle_return", "text": "Non-scalar id"},
            {"id": "none_text", "category": "idle_return", "text": None},
            {"id": "valid_2", "category": "grounded_support", "pose": "grounded", "text": "Take a breath."},
        ],
    }
    pool_file.write_text(json.dumps(payload), encoding="utf-8")

    engine = DialogueEngine.from_file(pool_file)
    assert [line.id for line in engine.lines] == ["valid_1", "valid_2"]


@pytest.mark.parametrize("bad_lines_container", [None, "oops", 99, {"id": "not_a_list"}])
def test_from_file_handles_non_list_lines_container(tmp_path: Path, bad_lines_container: Any) -> None:
    pool_file = tmp_path / "bad_container.json"
    pool_file.write_text(json.dumps({"version": 1, "lines": bad_lines_container}), encoding="utf-8")

    engine = DialogueEngine.from_file(pool_file)
    assert engine.lines == ()


def test_from_file_handles_missing_and_unreadable_paths(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    assert DialogueEngine.from_file(missing).lines == ()

    # Passing a directory triggers OSError on read_text and degrades to empty engine
    assert DialogueEngine.from_file(tmp_path).lines == ()


def test_from_file_handles_invalid_utf8_bytes(tmp_path: Path) -> None:
    bad_bytes = tmp_path / "bad_utf8.json"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x80")

    engine = DialogueEngine.from_file(bad_bytes)
    assert engine.lines == ()


# ---------------------------------------------------------------------------
# 2. Safe numeric & boolean coercion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_delay", "raw_weight", "raw_cooldown", "exp_delay", "exp_weight", "exp_cooldown"),
    [
        ("1.5", "2.5", "120", 1.5, 2.5, 120.0),
        (-5.0, 0.0, -10, 0.0, 0.01, 0.0),
        ("not-a-number", "bad", "xyz", 0.0, 1.0, 300.0),
        (None, None, None, 0.0, 1.0, 300.0),
        (True, False, True, 0.0, 1.0, 300.0),
        (float("nan"), float("inf"), float("-inf"), 0.0, 1.0, 300.0),
        ("nan", "inf", "-inf", 0.0, 1.0, 300.0),
        ([], {}, object(), 0.0, 1.0, 300.0),
    ],
)
def test_from_dict_coerces_numeric_fields_safely(
    raw_delay: Any,
    raw_weight: Any,
    raw_cooldown: Any,
    exp_delay: float,
    exp_weight: float,
    exp_cooldown: float,
) -> None:
    line = DialogueLine.from_dict(
        {
            "id": "num_test",
            "category": "idle_return",
            "delay_seconds": raw_delay,
            "weight": raw_weight,
            "cooldown_s": raw_cooldown,
            "text": "Still here.",
        }
    )
    assert math.isfinite(line.delay_seconds) and line.delay_seconds == exp_delay
    assert math.isfinite(line.weight) and line.weight == exp_weight
    assert math.isfinite(line.cooldown_s) and line.cooldown_s == exp_cooldown


@pytest.mark.parametrize(
    ("raw_snark_safe", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("y", True),
        ("on", True),
        ("false", False),
        ("False", False),
        (" FALSE ", False),
        ("0", False),
        ("no", False),
        ("n", False),
        ("off", False),
        (1, True),
        (1.0, True),
        (0, False),
        (0.0, False),
        (None, True),
        ("", True),
        ("maybe", True),
        (float("nan"), True),
        ([], True),
        ({}, True),
    ],
)
def test_from_dict_coerces_snark_safe_boolean_safely(raw_snark_safe: Any, expected: bool) -> None:
    line = DialogueLine.from_dict(
        {
            "id": "bool_test",
            "category": "idle_return",
            "snark_safe": raw_snark_safe,
            "text": "Checking boolean coercion.",
        }
    )
    assert line.snark_safe is expected


def test_from_dict_guards_none_pose_mood_tier_and_tags() -> None:
    line = DialogueLine.from_dict(
        {
            "id": "  trimmed_id ",
            "category": " grounded_support ",
            "pose": None,
            "mood": "grounded",
            "tier": None,
            "tags": [None, "  YouTube ", "", 42],
            "text": "Take a moment.",
        }
    )
    assert line.id == "trimmed_id"
    assert line.category == "grounded_support"
    assert line.pose == "grounded"
    assert line.mood == "grounded"
    assert line.tier == "evergreen"
    assert line.tags == ("youtube", "42")


# ---------------------------------------------------------------------------
# 3. Anti-repeat tracking for persona fallback quips
# ---------------------------------------------------------------------------


def test_persona_fallback_quips_exhaust_unseen_and_avoid_back_to_back() -> None:
    clock_now = [100.0]
    engine = DialogueEngine((), clock=lambda: clock_now[0], rng=random.Random(123))

    sweet_pats = PERSONALITY_PROFILES["sweet"].fallback_quips["touch_pat"]
    assert len(sweet_pats) >= 2

    seen_ids: list[str] = []
    seen_texts: list[str] = []
    for _ in range(6):
        pick = engine.select_line("touch_pat", personality="sweet", snark_locked=False)
        assert pick is not None
        assert pick.rendered_text in sweet_pats
        assert pick.line.id.startswith("persona:sweet:touch_pat:")
        seen_ids.append(pick.line.id)
        seen_texts.append(pick.rendered_text)
        clock_now[0] += 10.0

    # First N selections exhaust every distinct quip before any repeat
    assert len(set(seen_ids[: len(sweet_pats)])) == len(sweet_pats)
    # Never repeats back-to-back across consecutive calls
    for prev_id, curr_id in zip(seen_ids, seen_ids[1:]):
        assert prev_id != curr_id
    for prev_text, curr_text in zip(seen_texts, seen_texts[1:]):
        assert prev_text != curr_text


def test_persona_fallback_quips_lru_order_with_three_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    clock_now = [10.0]
    custom_profile = PersonalityProfile(
        id="sweet",
        label="Sweet",
        prompt_directive="Sweet test profile",
        default_pose="grounded",
        fallback_quips={"touch_pat": ("Quip A", "Quip B", "Quip C")},
    )
    monkeypatch.setattr("core.dialogue.get_personality_profile", lambda _pid, **_kw: custom_profile)

    engine = DialogueEngine((), clock=lambda: clock_now[0], rng=random.Random(5))

    first_round: list[str] = []
    for _ in range(3):
        pick = engine.select_line("touch_pat", personality="sweet", snark_locked=False)
        assert pick is not None
        first_round.append(pick.rendered_text)
        clock_now[0] += 5.0

    # All 3 unseen quips exhausted with zero repeats
    assert set(first_round) == {"Quip A", "Quip B", "Quip C"}

    # Next 3 picks should rotate in strict LRU order (matching first_round order)
    second_round: list[str] = []
    for _ in range(3):
        pick = engine.select_line("touch_pat", personality="sweet", snark_locked=False)
        assert pick is not None
        second_round.append(pick.rendered_text)
        clock_now[0] += 5.0

    assert second_round == first_round


def test_persona_fallback_single_quip_and_persona_isolation_and_snark_lock() -> None:
    clock_now = [50.0]
    grounded_line = DialogueLine.from_dict(
        {
            "id": "gs_1",
            "category": "grounded_support",
            "pose": "grounded",
            "snark_safe": True,
            "text": "Grounded fallback line.",
        }
    )
    engine = DialogueEngine([grounded_line], clock=lambda: clock_now[0], rng=random.Random(1))

    # Single-quip category works repeatedly without error
    first = engine.select_line("debug_spiral", personality="sweet", snark_locked=False)
    clock_now[0] += 5.0
    second = engine.select_line("debug_spiral", personality="sweet", snark_locked=False)
    assert first is not None and second is not None
    assert first.line.id == "persona:sweet:debug_spiral:0"
    assert second.line.id == "persona:sweet:debug_spiral:0"

    # Distinct personas maintain independent anti-repeat tracking for the same category
    sweet_pick = engine.select_line("touch_pat", personality="sweet", snark_locked=False)
    angry_pick = engine.select_line("touch_pat", personality="angry", snark_locked=False)
    assert sweet_pick is not None and angry_pick is not None
    assert sweet_pick.line.id.startswith("persona:sweet:touch_pat:")
    assert angry_pick.line.id.startswith("persona:angry:touch_pat:")
    assert sweet_pick.rendered_text in PERSONALITY_PROFILES["sweet"].fallback_quips["touch_pat"]
    assert angry_pick.rendered_text in PERSONALITY_PROFILES["angry"].fallback_quips["touch_pat"]

    # snark_locked still overrides persona fallback quips and forces grounded_support
    locked_pick = engine.select_line("touch_pat", personality="angry", snark_locked=True)
    assert locked_pick is not None
    assert locked_pick.line.id == "gs_1"
    assert locked_pick.line.category == "grounded_support"


# ---------------------------------------------------------------------------
# 4. Rule scoring timestamps in score_intent
# ---------------------------------------------------------------------------


def test_score_intent_is_pure_and_mark_rule_emitted_applies_recency_decay() -> None:
    clock_now = [200.0]
    engine = DialogueEngine((), clock=lambda: clock_now[0], rng=random.Random(0))
    state = CompanionState()
    intent = ReactionIntent(
        rule_id="focus_drift",
        category="distraction_drift_strike1",
        priority=Priority.NORMAL,
    )

    assert engine.last_rule_scored_ts("focus_drift") is None

    # 1. Scoring is side-effect free: repeated scoring never mutates the emission timestamp or self-penalizes
    s1 = engine.score_intent(intent, state)
    assert engine.last_rule_scored_ts("focus_drift") is None
    assert engine.score_intent(intent, state, now=200.0) == pytest.approx(s1, abs=1e-3)
    assert engine.last_rule_scored_ts("focus_drift") is None

    # 2. Only an actual emission records the timestamp
    engine.mark_rule_emitted("focus_drift", now=200.0)
    assert engine.last_rule_scored_ts("focus_drift") == 200.0

    # 3. Immediate re-score at the same timestamp incurs the full 12.0 recency penalty
    s2 = engine.score_intent(intent, state, now=200.0)
    assert s2 == pytest.approx(s1 - 12.0, abs=1e-3)
    assert engine.last_rule_scored_ts("focus_drift") == 200.0

    # 4. Halfway through the 60s decay window (elapsed = 30s) -> 6.0 penalty
    s3 = engine.score_intent(intent, state, now=230.0)
    assert s3 == pytest.approx(s1 - 6.0, abs=1e-3)

    # 5. At or beyond 60s since last emission -> no penalty
    s4 = engine.score_intent(intent, state, now=290.0)
    assert s4 == pytest.approx(s1, abs=1e-3)

    # 6. Backward timestamp clamps elapsed at 0.0 (penalty never exceeds 12.0)
    s5 = engine.score_intent(intent, state, now=190.0)
    assert s5 == pytest.approx(s1 - 12.0, abs=1e-3)
    assert engine.last_rule_scored_ts("focus_drift") == 200.0


def test_score_intent_ignores_empty_or_none_rule_id_and_isolates_rules() -> None:
    engine = DialogueEngine((), clock=lambda: 500.0, rng=random.Random(0))
    state = CompanionState()

    empty_intent = ReactionIntent(rule_id="", category="idle_return", priority=Priority.LOW)
    none_intent = type("StubIntent", (), {"rule_id": None, "category": "idle_return", "priority": Priority.LOW})()
    other_intent = ReactionIntent(rule_id="rule_b", category="idle_return", priority=Priority.LOW)
    first_intent = ReactionIntent(rule_id="rule_a", category="idle_return", priority=Priority.LOW)

    engine.score_intent(empty_intent, state, now=500.0)
    engine.score_intent(none_intent, state, now=500.0)
    assert engine.last_rule_scored_ts("") is None
    assert engine.last_rule_scored_ts("None") is None

    score_a = engine.score_intent(first_intent, state, now=500.0)
    score_b = engine.score_intent(other_intent, state, now=500.0)
    assert score_a == score_b
    assert engine.last_rule_scored_ts("rule_a") is None
    assert engine.last_rule_scored_ts("rule_b") is None
    engine.mark_rule_emitted("rule_a", now=500.0)
    assert engine.last_rule_scored_ts("rule_a") == 500.0
    assert engine.last_rule_scored_ts("rule_b") is None
