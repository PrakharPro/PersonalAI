from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from core.belief_graph import BeliefGraph
from core.brain import BrainConfig, BrainContext, HybridBrain
from core.cognition import brain_claim_guard
from core.rsi.athena.darwin_ladder import run_darwin_ladder

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_sample_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "worker.py").write_text(
        "class JobRunner:\n"
        "    def run_once(self) -> int:\n"
        "        return 1\n\n"
        "def healthy_fn() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


def test_verified_citations_persist_support_evidence(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    db_path = tmp_path / "beliefs.sqlite3"
    draft = "Inspect `pkg/worker.py::JobRunner.run_once` and `pkg/worker.py:5`."

    res = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Explain JobRunner",
        task_kind="coding",
        thread_id="t_support",
        belief_db_path=db_path,
    )

    assert res.passed is True
    assert res.checked is True
    assert res.mutated is False
    assert res.reply == draft
    assert res.verified_count >= 2
    assert res.falsified_count == 0
    assert res.belief_rows_recorded == res.verified_count
    assert res.belief_error == ""
    assert len(res.hypothesis_ids) == res.verified_count

    reloaded = BeliefGraph(db_path=db_path)
    ranked = reloaded.rank_hypotheses("Explain JobRunner")
    assert len(ranked) == res.verified_count
    for hyp in ranked:
        assert hyp.confidence > hyp.prior
        assert hyp.support_count == 1
        assert hyp.refute_count == 0
        assert hyp.status == "supported"
        ev = reloaded.list_evidence(hyp.id)
        assert len(ev) == 1
        assert ev[0].polarity == "support"
        assert ev[0].source == "live_chat_claim_guard"


def test_falsified_citations_persist_refute_and_preserve_fences(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    db_path = tmp_path / "beliefs.sqlite3"
    fenced = "```python\n# leave `pkg/fenced_ghost.py::ignore_me` alone\nx = 1\n```"
    draft = (
        "Keep `pkg/worker.py::healthy_fn`, not `pkg/ghost.py::missing_fn`.\n"
        f"{fenced}"
    )

    res = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Fix worker bug",
        task_kind="coding",
        thread_id="t_refute",
        belief_db_path=db_path,
    )

    assert res.passed is False
    assert res.mutated is True
    assert res.verified_count == 1
    assert res.falsified_count == 1
    assert res.belief_rows_recorded == 2
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in res.reply
    assert "`pkg/worker.py::healthy_fn`" in res.reply
    assert fenced in res.reply
    assert "Claim Guard Notice:" in res.reply

    reloaded = BeliefGraph(db_path=db_path)
    summary = reloaded.summarize_topic("Fix worker bug")
    assert summary["total_hypotheses"] == 2
    assert summary["supported_count"] == 1
    assert summary["disproven_count"] == 1
    by_title = {h["title"]: h for h in summary["hypotheses"]}
    bad = by_title["pkg/ghost.py::missing_fn"]
    assert bad["status"] == "disproven"
    assert bad["confidence"] <= 0.10
    bad_ev = reloaded.list_evidence(bad["id"])
    assert len(bad_ev) == 1
    assert bad_ev[0].polarity == "refute"
    assert bad_ev[0].is_falsifier is True


def test_repeated_claim_reuses_hypothesis_and_appends_evidence(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    db_path = tmp_path / "beliefs.sqlite3"
    draft = "See `pkg/worker.py::healthy_fn`."

    first = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Check healthy_fn",
        task_kind="coding",
        belief_db_path=db_path,
    )
    second = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Check healthy_fn",
        task_kind="coding",
        belief_db_path=db_path,
    )

    assert first.hypothesis_ids == second.hypothesis_ids
    hid = first.hypothesis_ids[0]
    bg = BeliefGraph(db_path=db_path)
    hyp = bg.get_hypothesis(hid)
    assert hyp is not None
    assert hyp.support_count == 2
    assert len(bg.list_evidence(hid)) == 2


def test_sqlite_failure_is_failsafe_and_still_annotates_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    bg = BeliefGraph(db_path=tmp_path / "beliefs.sqlite3")

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bg, "record_evidence", _boom)

    res = brain_claim_guard.verify_and_annotate_reply(
        "Use `pkg/ghost.py::missing_fn` here.",
        repo_root=repo,
        problem="Debug lock",
        task_kind="coding",
        belief_graph=bg,
    )

    assert res.passed is False
    assert res.mutated is True
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in res.reply
    assert res.belief_rows_recorded == 0
    assert "OperationalError" in res.belief_error


def test_non_coding_and_citation_free_replies_skip_sqlite(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    db_path = tmp_path / "never_created.sqlite3"

    empty = brain_claim_guard.verify_and_annotate_reply("   ", repo_root=repo, belief_db_path=db_path)
    plain = brain_claim_guard.verify_and_annotate_reply(
        "Just chatting with no backticks.", repo_root=repo, task_kind="coding", belief_db_path=db_path
    )
    chat = brain_claim_guard.verify_and_annotate_reply(
        "My favorite color is `cerulean`.", repo_root=repo, problem="Small talk", task_kind="chat", belief_db_path=db_path
    )

    for res in (empty, plain, chat):
        assert res.checked is False
        assert res.belief_rows_recorded == 0
    assert not db_path.exists()


def test_hybrid_brain_respond_persists_live_chat_beliefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    db_path = tmp_path / "live_chat_beliefs.sqlite3"
    brain = HybridBrain(BrainConfig())
    brain._belief_db_path = db_path  # type: ignore[attr-defined]

    payload = json.dumps(
        {
            "mood": "focused",
            "bubble": "Check `pkg/worker.py::healthy_fn` and `pkg/ghost.py::missing_fn`.",
            "follow_up_mode": "none",
        }
    )
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "dummy")])

    async def _fake_call_cloud(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
        return ("gemini", "stub-model", payload, [], "", 20, 15, 0)

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud)

    ctx = BrainContext(workspace_path=str(repo), thread_id="t_live_belief")
    resp = asyncio.run(
        brain.respond("Where is missing_fn implemented?", context=ctx, mode="tutor")
    )

    assert "[unverified ref: pkg/ghost.py::missing_fn]" in resp.bubble
    assert "`pkg/worker.py::healthy_fn`" in resp.bubble
    assert brain.stats.get("brain_claim_guard_runs", 0) == 1
    assert brain.stats.get("brain_claim_guard_falsified", 0) == 1
    assert brain.stats.get("brain_claim_guard_belief_rows", 0) == 2

    reloaded = BeliefGraph(db_path=db_path)
    summary = reloaded.summarize_topic("Where is missing_fn implemented?")
    assert summary["total_hypotheses"] == 2
    assert summary["supported_count"] == 1
    assert summary["disproven_count"] == 1


def test_darwin_ladder_passes_belief_graph_live_chat_rows() -> None:
    report = run_darwin_ladder(PROJECT_ROOT)
    by_id = {c["id"]: c for c in report["challenges"]}
    assert by_id["l2_belief_graph_live_chat_rows"]["passed"] is True
    assert by_id["l2_brain_verify_before_speak"]["passed"] is True
