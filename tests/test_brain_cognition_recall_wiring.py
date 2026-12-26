"""Deterministic tests for core/synapses/brain_cognition_recall_synapse.py and HybridBrain wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.brain import BrainConfig, BrainContext, HybridBrain, HybridContextCache
from core.cognition.failure_autopsy import FailureAutopsyEngine
from core.synapses import brain_cognition_recall_synapse as recall_synapse


def _make_brain() -> HybridBrain:
    return HybridBrain(BrainConfig())


def test_low_entropy_turn_skips_verification() -> None:
    brain = _make_brain()
    res = recall_synapse.recall_into_verification(
        brain,
        user_text="hey there",
        draft_text="yo! chilling right now.",
        mode="banter",
    )
    assert res.triggered is False
    assert res.entropy_score < recall_synapse.DEFAULT_ENTROPY_THRESHOLD
    assert res.adjusted_bubble == "yo! chilling right now."
    assert res.falsified_claims == 0
    assert res.verified_claims == 0


def test_high_entropy_falsified_claim_triggers_islands_and_cognition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mod.py").write_text("def real_fn() -> int:\n    return 42\n", encoding="utf-8")
    brain = _make_brain()
    brain._append_history_pair(
        "Audit mod.py ghost_fn error",
        "Earlier check flagged mod.py::ghost_fn missing.",
        thread_id="t_recall",
    )
    brain.record_conclave_memory(
        {
            "id": "seed_1",
            "summary": "Previously checked mod.py::ghost_fn failure during verification audit.",
            "falsified_refs": ["mod.py::ghost_fn"],
        }
    )

    called: dict[str, int] = {
        "cosine_similarity": 0,
        "list_available_models": 0,
        "record_conclave_memory": 0,
    }

    orig_cosine = HybridContextCache.cosine_similarity

    def _spy_cosine(vec_a: Any, vec_b: Any) -> float:
        called["cosine_similarity"] += 1
        return orig_cosine(vec_a, vec_b)

    orig_models = brain.list_available_models

    def _spy_models() -> list[dict[str, Any]]:
        called["list_available_models"] += 1
        return orig_models()

    orig_record = brain.record_conclave_memory

    def _spy_record(meeting: Any) -> None:
        called["record_conclave_memory"] += 1
        orig_record(meeting)

    monkeypatch.setattr(brain._context_cache, "cosine_similarity", _spy_cosine)
    monkeypatch.setattr(brain, "list_available_models", _spy_models)
    monkeypatch.setattr(brain, "record_conclave_memory", _spy_record)

    ctx = BrainContext(workspace_path=str(tmp_path), thread_id="t_recall")
    synapse = recall_synapse.BrainCognitionRecallSynapse(autopsy_engine=FailureAutopsyEngine())
    res = synapse.recall_into_verification(
        brain,
        user_text="Can you verify why `mod.py::ghost_fn` failed with an error?",
        draft_text="The error comes from `mod.py::ghost_fn` returning invalid data.",
        context=ctx,
        thread_id="t_recall",
        repo_root=tmp_path,
    )

    assert res.triggered is True
    assert res.falsified_claims >= 1
    assert "[Verification notice:" in res.adjusted_bubble
    assert res.available_model_count >= 1
    assert res.recorded_memory is True
    assert len(res.autopsy_rules) >= 1
    assert res.max_recall_similarity > 0.0
    assert called["cosine_similarity"] >= 1
    assert called["list_available_models"] == 1
    assert called["record_conclave_memory"] == 1


def test_high_entropy_verified_claim_passes_without_warning(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text("def real_helper() -> str:\n    return 'ok'\n", encoding="utf-8")
    brain = _make_brain()
    draft = "The helper is implemented at `sample.py::real_helper`."
    synapse = recall_synapse.BrainCognitionRecallSynapse(autopsy_engine=FailureAutopsyEngine())
    res = synapse.recall_into_verification(
        brain,
        user_text="Verify where real_helper lives.",
        draft_text=draft,
        repo_root=tmp_path,
    )
    assert res.triggered is True
    assert res.verified_claims >= 1
    assert res.falsified_claims == 0
    assert res.adjusted_bubble == draft


def test_failure_autopsy_replays_learned_rule_on_followup_turn(tmp_path: Path) -> None:
    engine = FailureAutopsyEngine()
    synapse = recall_synapse.BrainCognitionRecallSynapse(autopsy_engine=engine)
    brain = _make_brain()

    first = synapse.recall_into_verification(
        brain,
        user_text="Debug KeyError missing_slot",
        draft_text="Encountered KeyError: 'missing_slot' while reading payload.",
        error_text="KeyError: 'missing_slot'",
        repo_root=tmp_path,
    )
    assert first.triggered is True
    assert len(first.autopsy_rules) >= 1
    first_ids = {r["rule_id"] for r in first.autopsy_rules}

    second = synapse.recall_into_verification(
        brain,
        user_text="Verify this code path",
        draft_text="Next turn touches `missing_slot` directly without checking.",
        repo_root=tmp_path,
        force=True,
    )
    second_ids = {r["rule_id"] for r in second.autopsy_rules}
    assert first_ids & second_ids


def test_hybrid_brain_respond_invokes_recall_into_verification_before_emission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain = _make_brain()
    brain._append_history_pair(
        "Audit core/nonexistent_module_xyz.py error",
        "Earlier check flagged missing fake_fn symbol.",
        thread_id="t_respond_verify",
    )
    brain.record_conclave_memory(
        {
            "id": "seed_respond_1",
            "summary": "Tracked nonexistent_module_xyz.py::fake_fn verification failure.",
            "falsified_refs": ["core/nonexistent_module_xyz.py::fake_fn"],
        }
    )

    called: dict[str, int] = {
        "cosine_similarity": 0,
        "list_available_models": 0,
        "record_conclave_memory": 0,
    }
    orig_cosine = HybridContextCache.cosine_similarity
    orig_models = brain.list_available_models
    orig_record = brain.record_conclave_memory

    def _spy_cosine(vec_a: Any, vec_b: Any) -> float:
        called["cosine_similarity"] += 1
        return orig_cosine(vec_a, vec_b)

    def _spy_models() -> list[dict[str, Any]]:
        called["list_available_models"] += 1
        return orig_models()

    def _spy_record(meeting: Any) -> None:
        called["record_conclave_memory"] += 1
        orig_record(meeting)

    monkeypatch.setattr(brain._context_cache, "cosine_similarity", _spy_cosine)
    monkeypatch.setattr(brain, "list_available_models", _spy_models)
    monkeypatch.setattr(brain, "record_conclave_memory", _spy_record)

    raw_draft = "This bug is inside `core/nonexistent_module_xyz.py::fake_fn`."
    payload = json.dumps(
        {
            "mood": "focused",
            "bubble": raw_draft,
            "follow_up_mode": "none",
        }
    )

    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "dummy")])

    async def _fake_call_cloud(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
        return ("gemini", "fake-model", payload, [], "", 20, 15, 0)

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud)

    ctx = BrainContext(workspace_path=str(tmp_path), thread_id="t_respond_verify")
    resp = asyncio.run(
        brain.respond(
            "Verify why `core/nonexistent_module_xyz.py::fake_fn` threw an error.",
            context=ctx,
            mode="tutor",
        )
    )

    assert resp.bubble != raw_draft
    assert "[Verification notice:" in resp.bubble
    assert brain.stats.get("verification_recall_runs", 0) >= 1
    assert brain.stats.get("verification_claims_falsified", 0) >= 1
    assert called["cosine_similarity"] >= 1
    assert called["list_available_models"] == 1
    assert called["record_conclave_memory"] == 1
    assert any(m.get("kind") == "verification_recall" for m in brain._conclave_memory_cache)


def test_synapse_exception_does_not_break_respond(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    brain = _make_brain()
    payload = json.dumps(
        {
            "mood": "chill",
            "bubble": "Everything looks fine.",
            "follow_up_mode": "none",
        }
    )

    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "dummy")])

    async def _fake_call_cloud(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
        return ("gemini", "fake-model", payload, [], "", 10, 5, 0)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud)
    monkeypatch.setattr(recall_synapse, "recall_into_verification", _boom)

    ctx = BrainContext(workspace_path=str(tmp_path), thread_id="t_respond_boom")
    with caplog.at_level("WARNING"):
        resp = asyncio.run(brain.respond("Quick check", context=ctx))
    assert resp.bubble.startswith("Everything looks fine.")
    assert "[verification unavailable]" in resp.bubble
    assert brain.stats.get("verification_failure", 0) == 1
    assert any("verification failed" in rec.message for rec in caplog.records)
