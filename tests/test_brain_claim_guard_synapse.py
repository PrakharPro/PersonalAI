"""Deterministic unit tests for core/synapses/brain_claim_guard_synapse.py."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.belief_graph import BeliefGraph
from core.brain import BrainConfig, BrainContext, HybridBrain
from core.cognition import brain_claim_guard, rem_claim_guard_synapse
from core.synapses import brain_claim_guard_synapse, brain_cognition_recall_synapse


def _make_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "auth.py").write_text(
        "def legacy_login() -> bool:\n"
        "    return False\n\n"
        "def modern_login() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


def test_verified_citations_pass_unmutated_and_persist_support(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "beliefs.db")
    draft = "Use `pkg/auth.py::modern_login` for active auth."

    res = brain_claim_guard_synapse.verify_consolidated_reply(
        draft,
        repo_root=repo,
        problem="Which login function should I use?",
        task_kind="coding",
        thread_id="t_verified",
        belief_graph=bg,
        run_recall=False,
    )

    assert res.checked is True
    assert res.passed is True
    assert res.mutated is False
    assert res.reply == draft
    assert res.verified_count == 1
    assert res.falsified_count == 0
    assert res.superseded_count == 0
    assert res.belief_rows_recorded == 1
    assert res.belief_error == ""
    assert res.failures == ()
    assert len(res.hypothesis_ids) == 1
    ev = bg.list_evidence(res.hypothesis_ids[0])
    assert len(ev) == 1
    assert ev[0].polarity == "support"


def test_falsified_citations_annotate_preserve_fences_and_persist_refute(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "beliefs.db")
    draft = (
        "Call `pkg/auth.py::ghost_fn` now.\n\n"
        "```python\n"
        "# leave `pkg/auth.py::ghost_fn` untouched inside code fence\n"
        "```"
    )

    res = brain_claim_guard_synapse.verify_consolidated_reply(
        draft,
        repo_root=repo,
        problem="Where is ghost_fn?",
        task_kind="coding",
        thread_id="t_falsified",
        belief_graph=bg,
        run_recall=False,
    )

    assert res.checked is True
    assert res.passed is False
    assert res.mutated is True
    assert res.falsified_count == 1
    assert res.belief_rows_recorded == 1
    assert "[unverified ref: pkg/auth.py::ghost_fn]" in res.reply
    assert "# leave `pkg/auth.py::ghost_fn` untouched inside code fence" in res.reply
    hyp = bg.get_hypothesis(res.hypothesis_ids[0])
    assert hyp is not None
    assert hyp.status == "disproven"


def test_superseded_rem_hypothesis_excluded_and_recorded_in_belief_graph(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "beliefs.db")
    records = [
        {
            "id": 1,
            "content": "auth_handler = pkg/auth.py::legacy_login",
            "created_at": "2026-12-01T10:00:00Z",
        },
        {
            "id": 2,
            "content": "auth_handler = pkg/auth.py::modern_login",
            "created_at": "2026-12-10T10:00:00Z",
        },
    ]

    res = brain_claim_guard_synapse.verify_consolidated_reply(
        "Use `pkg/auth.py::legacy_login` to sign in.",
        repo_root=repo,
        problem="Which auth handler is current?",
        task_kind="coding",
        thread_id="t_superseded",
        records=records,
        belief_graph=bg,
        run_recall=False,
    )

    assert res.passed is False
    assert res.superseded_count == 1
    assert res.mutated is True
    assert "[superseded ref: pkg/auth.py::legacy_login]" in res.reply
    assert res.belief_rows_recorded >= 1
    sup_ids = [hid for hid in res.hypothesis_ids if hid.startswith("sup_")]
    assert len(sup_ids) == 1
    hyp = bg.get_hypothesis(sup_ids[0])
    assert hyp is not None
    assert hyp.status == "disproven"
    ev = bg.list_evidence(sup_ids[0])
    assert len(ev) == 1
    assert ev[0].source == "brain_claim_guard_synapse"
    assert ev[0].polarity == "refute"
    assert ev[0].is_falsifier is True


def test_non_coding_empty_and_plain_replies_skip_sqlite(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    db_path = tmp_path / "unused_beliefs.db"

    for reply, problem in (
        ("   ", "hello"),
        ("Everything looks great today!", "status update"),
        ("Grab some `coffee` soon.", "what should we drink?"),
    ):
        res = brain_claim_guard_synapse.verify_consolidated_reply(
            reply,
            repo_root=repo,
            problem=problem,
            belief_db_path=db_path,
            run_recall=False,
        )
        assert res.checked is False
        assert res.passed is True
        assert res.mutated is False
        assert res.belief_rows_recorded == 0

    assert not db_path.exists()


def test_hybrid_brain_respond_invokes_synapse_and_persists_beliefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    db_path = tmp_path / "brain_beliefs.db"
    brain = HybridBrain(BrainConfig())
    brain._belief_db_path = db_path  # type: ignore[attr-defined]
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "stub")])

    async def _fake_cloud(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "stub-model",
            "Use `pkg/auth.py::legacy_login` or `pkg/auth.py::ghost_fn`.",
            "",
            "",
            12,
            8,
            0,
        )

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_cloud)

    ctx = BrainContext(
        workspace_path=str(repo),
        thread_id="t_brain_synapse",
        retrieved_memories=(
            "auth_handler = pkg/auth.py::legacy_login",
            "auth_handler = pkg/auth.py::modern_login",
        ),
    )
    resp = asyncio.run(brain.respond("Which auth handler is active?", context=ctx, mode="tutor"))

    assert "[superseded ref: pkg/auth.py::legacy_login]" in resp.bubble
    assert "[unverified ref: pkg/auth.py::ghost_fn]" in resp.bubble
    assert brain.stats.get("rem_claim_guard_runs", 0) == 1
    assert brain.stats.get("rem_claim_guard_superseded", 0) == 1
    assert brain.stats.get("brain_claim_guard_runs", 0) == 1
    assert brain.stats.get("brain_claim_guard_falsified", 0) >= 1
    assert brain.stats.get("brain_claim_guard_belief_rows", 0) >= 2
    assert db_path.exists()


def test_failsafe_when_belief_graph_or_guard_stage_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = _make_repo(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "fail_beliefs.db")
    records = [
        {"id": 1, "content": "auth_handler = pkg/auth.py::legacy_login", "created_at": "2026-12-01T00:00:00Z"},
        {"id": 2, "content": "auth_handler = pkg/auth.py::modern_login", "created_at": "2026-12-02T00:00:00Z"},
    ]

    def _boom_db(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("sqlite locked")

    monkeypatch.setattr(bg, "record_evidence", _boom_db)

    res_db = brain_claim_guard_synapse.verify_consolidated_reply(
        "Use `pkg/auth.py::legacy_login`.",
        repo_root=repo,
        problem="Which login?",
        task_kind="coding",
        records=records,
        belief_graph=bg,
        run_recall=False,
    )
    assert res_db.mutated is True
    assert "[superseded ref: pkg/auth.py::legacy_login]" in res_db.reply
    assert "sqlite locked" in res_db.belief_error

    brain = HybridBrain(BrainConfig())

    def _boom_stage(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("stage exploded")

    monkeypatch.setattr(rem_claim_guard_synapse, "verify_consolidated_reply", _boom_stage)
    monkeypatch.setattr(brain_cognition_recall_synapse, "recall_into_verification", _boom_stage)
    monkeypatch.setattr(brain_claim_guard, "verify_and_annotate_reply", _boom_stage)

    with caplog.at_level("WARNING"):
        res_stage = brain_claim_guard_synapse.verify_consolidated_reply(
            "Everything looks fine.",
            problem="Quick check",
            brain=brain,
        )

    assert res_stage.passed is False
    assert res_stage.failures == ("rem_claim_guard", "cognition_recall", "brain_claim_guard")
    assert "[rem claim guard unavailable]" in res_stage.reply
    assert "[verification unavailable]" in res_stage.reply
    assert brain.stats.get("rem_claim_guard_failures", 0) == 1
    assert brain.stats.get("verification_failure", 0) == 1
    assert brain.stats.get("brain_claim_guard_failures", 0) == 1
