from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.celestia_reasoner import CelestiaReasoner
from core.cognition.claim_verifier import verify_draft_claims
from core.cognition.reasoner_claim_guard import verify_and_annotate_reply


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


def test_real_citations_pass_untouched(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    draft = (
        "Inspect `pkg/worker.py`, `pkg/worker.py::JobRunner.run_once`, "
        "and `pkg/worker.py:5` for the implementation."
    )

    res = verify_and_annotate_reply(draft, repo_root=repo, problem="Explain worker", task_kind="coding")

    assert res.passed is True
    assert res.checked is True
    assert res.mutated is False
    assert res.timed_out is False
    assert res.reply == draft
    assert res.verified_count >= 2
    assert res.falsified_count == 0


def test_fabricated_citations_flagged_and_code_fences_preserved(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    fenced = "```python\n# Keep `pkg/fenced_ghost.py::ignore_me` untouched\nx = 1\n```"
    draft = (
        "Keep `pkg/worker.py::healthy_fn`, but remove `pkg/ghost.py::missing_fn`.\n"
        f"{fenced}\n"
        "Done."
    )

    res = verify_and_annotate_reply(draft, repo_root=repo, problem="Fix bug", task_kind="coding")

    assert res.passed is False
    assert res.checked is True
    assert res.mutated is True
    assert res.verified_count >= 1
    assert res.falsified_count == 1
    assert "`pkg/worker.py::healthy_fn`" in res.reply
    assert "`pkg/ghost.py::missing_fn`" not in res.reply
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in res.reply
    assert "Claim Guard Notice" in res.reply
    assert fenced in res.reply

    recheck = verify_draft_claims(res.reply, repo_root=repo)
    assert recheck.passed is True
    assert len(recheck.falsified) == 0


def test_skips_empty_no_backticks_and_non_coding_replies(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    empty_res = verify_and_annotate_reply("   ", repo_root=repo, task_kind="coding")
    assert empty_res.passed is True
    assert empty_res.checked is False
    assert empty_res.mutated is False
    assert empty_res.skipped_reason == "empty_reply"

    plain_res = verify_and_annotate_reply("No inline citations here.", repo_root=repo, task_kind="coding")
    assert plain_res.passed is True
    assert plain_res.checked is False
    assert plain_res.mutated is False
    assert plain_res.skipped_reason == "no_inline_citations"

    chat_res = verify_and_annotate_reply(
        "My favorite color is `cerulean` today.",
        repo_root=repo,
        problem="Small talk",
        task_kind="chat",
    )
    assert chat_res.passed is True
    assert chat_res.checked is False
    assert chat_res.mutated is False
    assert chat_res.skipped_reason == "non_coding_reply"
    assert chat_res.reply == "My favorite color is `cerulean` today."


def test_latency_cap_short_circuits_cleanly(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    draft = "Check `pkg/ghost.py::missing_fn` for details."

    res = verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Debug module",
        task_kind="coding",
        max_latency_ms=0.0,
    )

    assert res.timed_out is True
    assert res.passed is True
    assert res.mutated is False
    assert res.reply == draft
    assert "Latency cap" in res.summary


@pytest.mark.asyncio
async def test_celestia_reasoner_reflex_gear_guards_fabricated_citations(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json")

    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        if "First-Principles" in strategy:
            return {
                "title": "Hallucinating Reflex Winner",
                "proposal": "Update `pkg/ghost.py::missing_fn` and keep `pkg/worker.py::healthy_fn`.",
                "scores": {"correctness": 95, "completeness": 92, "elegance": 90, "edge_cases": 91},
            }
        return {
            "title": "Baseline",
            "proposal": "Review `pkg/worker.py`.",
            "scores": {"correctness": 70, "completeness": 68, "elegance": 70, "edge_cases": 65},
        }

    res = await reasoner.reason(
        "Patch worker behavior",
        branches=2,
        depth=1,
        verify_code=False,
        compute_gear="reflex",
        workspace_path=str(repo),
        branch_runner=_runner,
    )

    assert res["ok"] is True
    assert res["claim_verification_passed"] is False
    assert res["claim_guard"]["mutated"] is True
    assert res["claim_guard"]["falsified_count"] == 1
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in res["adjusted_draft"]
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in res["synthesis_md"]
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in res["html_report"]
    assert "`pkg/ghost.py::missing_fn`" not in res["synthesis_md"]


@pytest.mark.asyncio
async def test_celestia_reasoner_real_citations_pass_untouched(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    original_proposal = "Reuse `pkg/worker.py::healthy_fn` and `pkg/worker.py::JobRunner.run_once`."
    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json")

    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        score = 94 if "First-Principles" in strategy else 70
        return {
            "title": "Grounded Winner" if score == 94 else "Baseline",
            "proposal": original_proposal if score == 94 else "Check `pkg/worker.py`.",
            "scores": {"correctness": score, "completeness": score, "elegance": score, "edge_cases": score},
        }

    res = await reasoner.reason(
        "Refactor worker runner",
        branches=2,
        depth=1,
        verify_code=False,
        compute_gear="reflex",
        workspace_path=str(repo),
        branch_runner=_runner,
    )

    assert res["ok"] is True
    assert res["claim_verification_passed"] is True
    assert res["claim_guard"]["passed"] is True
    assert res["claim_guard"]["mutated"] is False
    assert res["adjusted_draft"] == original_proposal


@pytest.mark.asyncio
async def test_celestia_reasoner_emits_claim_guard_on_bus(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    guard_events: list[dict[str, Any]] = []
    finished_events: list[dict[str, Any]] = []
    bus.subscribe("celestia.tree.claim_guard", lambda ev: guard_events.append(dict(ev.payload)))
    bus.subscribe("celestia.tree.finished", lambda ev: finished_events.append(dict(ev.payload)))

    reasoner = CelestiaReasoner(trees_path=tmp_path / "trees.json", bus=bus)

    async def _runner(problem: str, strategy: str, parent_ctx: str, depth: int) -> dict[str, Any]:
        score = 95 if "First-Principles" in strategy else 70
        return {
            "title": "Fabricating Winner" if score == 95 else "Baseline",
            "proposal": "Call `pkg/ghost.py::missing_fn` here." if score == 95 else "Check `pkg/worker.py`.",
            "scores": {"correctness": score, "completeness": score, "elegance": score, "edge_cases": score},
        }

    try:
        res = await reasoner.reason(
            "Wire worker callback",
            branches=2,
            depth=1,
            verify_code=False,
            compute_gear="reflex",
            workspace_path=str(repo),
            branch_runner=_runner,
            bus=bus,
        )
        await bus.drain()
    finally:
        await bus.shutdown()

    assert res["claim_guard"]["falsified_count"] > 0
    assert len(guard_events) == 1
    ev = guard_events[0]
    assert ev["claim_guard"]["falsified_count"] > 0
    assert ev["falsified_count"] > 0
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in ev["reply"]
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in ev["claim_guard"]["reply"]

    assert len(finished_events) == 1
    fin = finished_events[0]
    assert fin["claim_guard"]["falsified_count"] > 0
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in fin["synthesis_md"]
    assert "[unverified ref: pkg/ghost.py::missing_fn]" in fin["adjusted_draft"]
