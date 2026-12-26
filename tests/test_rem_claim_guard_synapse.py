"""Deterministic tests for core/cognition/rem_claim_guard_synapse.py and HybridBrain wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.cognition import rem_claim_guard_synapse


def _write_auth_repo(tmp_path: Path) -> Path:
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


def test_superseded_hypothesis_excluded_from_verified_citations(tmp_path: Path) -> None:
    repo = _write_auth_repo(tmp_path)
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

    stale_res = rem_claim_guard_synapse.verify_consolidated_reply(
        "Use `pkg/auth.py::legacy_login` to authenticate requests.",
        repo_root=repo,
        records=records,
    )
    assert stale_res.checked is True
    assert stale_res.passed is False
    assert stale_res.verified_count == 0
    assert stale_res.superseded_count == 1
    assert stale_res.mutated is True
    assert "[superseded ref: pkg/auth.py::legacy_login]" in stale_res.reply
    assert stale_res.superseded[0]["kind"] == "superseded_hypothesis"
    assert stale_res.consolidation_stats.get("contradiction_count", 0) >= 1

    fresh_res = rem_claim_guard_synapse.verify_consolidated_reply(
        "Use `pkg/auth.py::modern_login` to authenticate requests.",
        repo_root=repo,
        records=records,
    )
    assert fresh_res.checked is True
    assert fresh_res.passed is True
    assert fresh_res.verified_count == 1
    assert fresh_res.superseded_count == 0
    assert fresh_res.mutated is False


def test_stale_path_and_pre_marked_disproven_records_exclude_citations(tmp_path: Path) -> None:
    repo = _write_auth_repo(tmp_path)
    records = [
        {
            "id": 10,
            "content": "Legacy path pkg/deleted_module.py mentions `pkg/auth.py::legacy_login`.",
            "created_at": "2026-12-02T10:00:00Z",
        },
        {
            "id": 11,
            "content": "Hypothesis confirmed `pkg/auth.py::modern_login` fails token check.",
            "status": "disproven",
            "created_at": "2026-12-03T10:00:00Z",
        },
    ]

    res = rem_claim_guard_synapse.verify_consolidated_reply(
        "Check `pkg/auth.py::legacy_login` and `pkg/auth.py::modern_login`.",
        repo_root=repo,
        records=records,
    )
    assert res.passed is False
    assert res.verified_count == 0
    assert res.superseded_count == 2
    assert "[superseded ref: pkg/auth.py::legacy_login]" in res.reply
    assert "[superseded ref: pkg/auth.py::modern_login]" in res.reply


def test_fenced_blocks_preserved_and_non_coding_or_no_backticks_skipped(tmp_path: Path) -> None:
    repo = _write_auth_repo(tmp_path)
    records = [
        {"id": 1, "content": "auth_handler = pkg/auth.py::legacy_login", "created_at": "2026-12-01T00:00:00Z"},
        {"id": 2, "content": "auth_handler = pkg/auth.py::modern_login", "created_at": "2026-12-02T00:00:00Z"},
    ]

    no_ticks = rem_claim_guard_synapse.verify_consolidated_reply(
        "Chilling right now, no files cited.",
        repo_root=repo,
        records=records,
    )
    assert no_ticks.checked is False
    assert no_ticks.skipped_reason == "no_inline_citations"

    non_coding = rem_claim_guard_synapse.verify_consolidated_reply(
        "Grab some `espresso` later.",
        repo_root=repo,
        problem="what should we drink?",
        records=records,
    )
    assert non_coding.checked is False
    assert non_coding.skipped_reason == "non_coding_reply"

    fenced_draft = (
        "Avoid `pkg/auth.py::legacy_login`.\n\n"
        "```python\n"
        "# keep `pkg/auth.py::legacy_login` untouched inside fence\n"
        "from pkg.auth import modern_login\n"
        "```"
    )
    fenced_res = rem_claim_guard_synapse.verify_consolidated_reply(
        fenced_draft,
        repo_root=repo,
        records=records,
    )
    assert fenced_res.superseded_count == 1
    assert fenced_res.reply.startswith("Avoid [superseded ref: pkg/auth.py::legacy_login].")
    assert "# keep `pkg/auth.py::legacy_login` untouched inside fence" in fenced_res.reply


def test_latency_cap_times_out_gracefully(tmp_path: Path) -> None:
    repo = _write_auth_repo(tmp_path)
    res = rem_claim_guard_synapse.verify_consolidated_reply(
        "Check `pkg/auth.py::modern_login`.",
        repo_root=repo,
        max_latency_ms=0.0,
    )
    assert res.timed_out is True
    assert res.passed is True
    assert res.mutated is False


def test_hybrid_brain_respond_flags_superseded_hypothesis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_auth_repo(tmp_path)
    brain = HybridBrain(BrainConfig())
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "stub")])

    async def _fake_cloud(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "stub-model",
            "Authentication flows through `pkg/auth.py::legacy_login`.",
            "",
            "",
            12,
            8,
            0,
        )

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_cloud)

    ctx = BrainContext(
        workspace_path=str(repo),
        thread_id="t_rem_guard",
        retrieved_memories=(
            "auth_handler = pkg/auth.py::legacy_login",
            "auth_handler = pkg/auth.py::modern_login",
        ),
    )
    resp = asyncio.run(brain.respond("Which auth function is active?", context=ctx, mode="tutor"))
    assert "[superseded ref: pkg/auth.py::legacy_login]" in resp.bubble
    assert brain.stats.get("rem_claim_guard_runs", 0) >= 1
    assert brain.stats.get("rem_claim_guard_superseded", 0) >= 1


def test_hybrid_brain_respond_flags_missing_ghost_citation() -> None:
    brain = HybridBrain({"enabled": True, "primary_provider": "gemini", "privacy_mode": False})
    brain._gemini_api_key = "test-stub-key"

    async def _fake_cloud(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "stub-model",
            "Check `ghost_missing_file_xyz.py::ghost_fn` for details.",
            "",
            "",
            10,
            5,
            0,
        )

    brain._call_cloud_full = _fake_cloud  # type: ignore[method-assign]
    resp = asyncio.run(brain.respond("Where is ghost_fn implemented?"))
    bubble = str(getattr(resp, "bubble", "") or "").lower()
    assert any(tok in bubble for tok in ("unverified", "falsified", "not found", "missing"))


def test_rem_guard_runs_before_brain_cognition_recall_synapse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.synapses import brain_cognition_recall_synapse as recall_synapse

    repo = _write_auth_repo(tmp_path)
    brain = HybridBrain(BrainConfig())
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "stub")])

    async def _fake_cloud(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "stub-model",
            "Authentication flows through `pkg/auth.py::legacy_login`.",
            "",
            "",
            12,
            8,
            0,
        )

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_cloud)

    seen_drafts: list[str] = []
    real_recall = recall_synapse.recall_into_verification

    def _spy_recall(b: Any, **kwargs: Any) -> Any:
        seen_drafts.append(str(kwargs.get("draft_text") or ""))
        return real_recall(b, **kwargs)

    monkeypatch.setattr(recall_synapse, "recall_into_verification", _spy_recall)

    ctx = BrainContext(
        workspace_path=str(repo),
        thread_id="t_rem_order",
        retrieved_memories=(
            "auth_handler = pkg/auth.py::legacy_login",
            "auth_handler = pkg/auth.py::modern_login",
        ),
    )
    asyncio.run(brain.respond("Which auth function is active?", context=ctx, mode="tutor"))
    assert len(seen_drafts) == 1
    assert "[superseded ref: pkg/auth.py::legacy_login]" in seen_drafts[0]
    assert "`pkg/auth.py::legacy_login`" not in seen_drafts[0]


def test_hard_monotonic_deadline_short_circuits_non_mutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_auth_repo(tmp_path)
    ticks = iter([10.0, 10.01, 10.25, 10.30, 10.35])
    monkeypatch.setattr(rem_claim_guard_synapse.time, "monotonic", lambda: next(ticks))

    draft = "Check `pkg/auth.py::legacy_login`."
    res = rem_claim_guard_synapse.verify_consolidated_reply(
        draft,
        repo_root=repo,
        records=[
            {"id": 1, "content": "auth_handler = pkg/auth.py::legacy_login", "created_at": "2026-12-01T00:00:00Z"},
            {"id": 2, "content": "auth_handler = pkg/auth.py::modern_login", "created_at": "2026-12-02T00:00:00Z"},
        ],
        max_latency_ms=100.0,
    )
    assert res.timed_out is True
    assert res.mutated is False
    assert res.skipped_reason == "latency_budget_exceeded"
    assert res.reply == draft


def test_rem_guard_exception_increments_failure_stat_and_degrades_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    brain = HybridBrain(BrainConfig())
    monkeypatch.setattr(brain, "_ordered_cloud_providers", lambda **kwargs: [("gemini", "stub")])

    async def _fake_cloud(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return ("gemini", "stub-model", "Everything looks fine.", "", "", 10, 5, 0)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("rem boom")

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_cloud)
    monkeypatch.setattr(rem_claim_guard_synapse, "verify_consolidated_reply", _boom)

    ctx = BrainContext(workspace_path=str(tmp_path), thread_id="t_rem_boom")
    with caplog.at_level("WARNING"):
        resp = asyncio.run(brain.respond("Quick check", context=ctx))
    assert resp.bubble.startswith("Everything looks fine.")
    assert "[rem claim guard unavailable]" in resp.bubble
    assert brain.stats.get("rem_claim_guard_failures", 0) == 1
    assert any("rem_claim_guard_synapse verification failed" in rec.message for rec in caplog.records)
