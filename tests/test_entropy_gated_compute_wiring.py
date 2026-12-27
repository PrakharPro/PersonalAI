from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.cognition import entropy_gated_compute_hook
from core.cognition.compute_escalator import ComputeEscalator


def _make_brain() -> HybridBrain:
    return HybridBrain(BrainConfig(primary_provider="gemini", backup_provider="openai"))


def test_low_entropy_casual_turn_stays_on_reflex() -> None:
    esc = ComputeEscalator()
    brain = _make_brain()
    decision = entropy_gated_compute_hook.entropy_gate_decision(
        brain,
        user_text="hey kiri, how are you?",
        draft_reply="Doing well and ready to help.",
        mode="banter",
        escalator=esc,
    )
    assert decision.gear == "reflex"
    assert decision.escalated is False
    assert decision.trigger_verify is False
    assert decision.trigger_tot is False
    assert decision.task_kind == "chat"
    assert decision.tot_branches == 1
    assert brain.stats["entropy_gate_checks"] == 1
    assert brain.stats.get("entropy_gate_escalations", 0) == 0


def test_medium_entropy_coding_turn_triggers_verify_and_records_voi() -> None:
    esc = ComputeEscalator()
    brain = _make_brain()
    called: list[str] = []

    def verifier_fn(user_text: str, draft: str, meta: dict) -> str:
        called.append(meta["gear"])
        return f"{draft}\n[verified]"

    decision = entropy_gated_compute_hook.entropy_gate_decision(
        brain,
        user_text=(
            "Refactor the cache invalidation function without breaking backward compatibility "
            "and ensure edge cases are covered in unit tests."
        ),
        draft_reply="Updated the cache invalidation helper to clear stale entries cleanly.",
        mode="tutor",
        escalator=esc,
        verifier_fn=verifier_fn,
    )
    assert decision.gear == "verify"
    assert decision.escalated is True
    assert decision.trigger_verify is True
    assert decision.trigger_tot is False
    assert decision.mutated is True
    assert decision.annotated_reply.endswith("[verified]")
    assert called == ["verify"]
    assert esc.get_voi_stats()["gears"]["verify"]["samples"] == 1
    assert esc.get_voi_stats()["gears"]["verify"]["flips"] == 1


def test_high_entropy_debugging_turn_triggers_tot_refinement() -> None:
    esc = ComputeEscalator()
    brain = _make_brain()
    brain._entropy_error_streak = 2
    tot_calls: list[dict] = []

    def tot_fn(user_text: str, draft: str, meta: dict) -> str:
        tot_calls.append(dict(meta))
        return "Root cause verified via Tree-of-Thought."

    decision = entropy_gated_compute_hook.entropy_gate_decision(
        brain,
        user_text=(
            "Traceback (most recent call last):\n"
            "  File \"core/worker.py\", line 42, in run\n"
            "KeyError: 'lock'\n"
            "Debug this deadlock and race condition under concurrent migration rollback "
            "without violating transaction invariants."
        ),
        draft_reply="Maybe this is probably unclear, possibly a race condition in `a.py` and `b.py`.",
        mode="tutor",
        finish_reason="length",
        escalator=esc,
        tot_fn=tot_fn,
    )
    assert decision.gear == "branch_and_critic"
    assert decision.escalated is True
    assert decision.trigger_verify is True
    assert decision.trigger_tot is True
    assert decision.tot_branches >= 3
    assert decision.tot_depth >= 2
    assert decision.mutated is True
    assert decision.annotated_reply == "Root cause verified via Tree-of-Thought."
    assert len(tot_calls) == 1
    assert brain.stats["entropy_gate_tot_triggers"] == 1
    assert brain._last_entropy_gate_decision["gear"] == "branch_and_critic"


def test_hybrid_brain_respond_calls_entropy_gate_and_applies_tot_mutation() -> None:
    brain = _make_brain()
    brain._entropy_error_streak = 3
    brain._run_tot_refinement = lambda user_text, draft, meta: f"{draft} [tot-refined]"

    fake_cloud = (
        "gemini",
        "gemini-2.5-flash",
        "Maybe this might be a deadlock in `core/worker.py` and `core/queue.py`.",
        [],
        "stop",
        10,
        20,
        0,
    )
    with (
        patch.object(brain, "_ordered_cloud_providers", return_value=[("gemini", "k")]),
        patch.object(brain, "_call_cloud_full", new=AsyncMock(return_value=fake_cloud)),
    ):
        resp = asyncio.run(
            brain.respond(
                "Traceback: TypeError in concurrent state machine rollback, debug root cause.",
                context=BrainContext(surface="chat_window"),
                mode="tutor",
            )
        )
    assert resp.bubble.endswith("[tot-refined]")
    assert brain.stats["entropy_gate_checks"] == 1
    assert brain.stats["entropy_gate_tot_triggers"] == 1


def test_hybrid_brain_respond_tolerates_entropy_hook_exception() -> None:
    brain = _make_brain()
    fake_cloud = ("gemini", "gemini-2.5-flash", "All good.", [], "stop", 5, 5, 0)
    with (
        patch.object(brain, "_ordered_cloud_providers", return_value=[("gemini", "k")]),
        patch.object(brain, "_call_cloud_full", new=AsyncMock(return_value=fake_cloud)),
        patch.object(
            entropy_gated_compute_hook,
            "entropy_gate_decision",
            side_effect=RuntimeError("boom"),
        ),
    ):
        resp = asyncio.run(brain.respond("hi", context=BrainContext(surface="chat_window")))
    assert resp.bubble == "All good."
