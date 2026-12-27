from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.cognition import brain_claim_guard


def _make_repo(tmp_path: Path) -> Path:
    pkg = tmp_path / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "service.py").write_text(
        "class Worker:\n"
        "    def execute(self) -> str:\n"
        "        return 'ok'\n\n"
        "def ping() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    return tmp_path


def test_run_falsification_probe_verifies_real_path_line_and_symbol(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)

    for ref in (
        "pkg/service.py",
        "pkg/service.py:2",
        "pkg/service.py::Worker.execute",
        "`pkg/service.py::ping`",
        "pkg",
    ):
        result = brain_claim_guard.run_falsification_probe(
            "Service implementation check",
            ref,
            repo_root=repo,
        )
        assert result["verdict"] == "verified"
        assert result["verified"] is True
        assert result["verified_count"] >= 1
        assert result["falsified_count"] == 0
        assert result["falsifiable_rule"].startswith("ALLOW verified ref")
        assert result["repo_root"] == str(repo.resolve())


@pytest.mark.parametrize(
    "claim,reference",
    [
        ("Missing file check", "pkg/does_not_exist.py"),
        ("Missing symbol check", "pkg/service.py::ghost_fn"),
        ("Traversal escape check", "../outside_secret.py"),
        ("Missing top-level module", "phantom_module.secret_fn"),
        ("Ungrounded plain token", "not_a_real_repo_ref"),
        ("Empty reference check", ""),
    ],
)
def test_run_falsification_probe_flags_unverified_and_hallucinated_refs(
    tmp_path: Path, claim: str, reference: str
) -> None:
    repo = _make_repo(tmp_path)

    result = brain_claim_guard.run_falsification_probe(claim, reference, repo_root=repo)

    assert result["verdict"] == "falsified"
    assert result["verified"] is False
    assert result["reason"]
    assert result["falsifiable_rule"]
    assert result["falsifiable_rule"].startswith(("REJECT unverified ref", "FLAG unverified ref"))


def test_run_falsification_probe_reflects_live_filesystem_changes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    target_ref = "pkg/dynamic.py::new_hook"

    before = brain_claim_guard.run_falsification_probe("Dynamic hook exists", target_ref, repo_root=repo)
    assert before["verdict"] == "falsified"
    assert before["verified"] is False

    (repo / "pkg" / "dynamic.py").write_text("def new_hook() -> int:\n    return 42\n", encoding="utf-8")

    after = brain_claim_guard.run_falsification_probe("Dynamic hook exists", target_ref, repo_root=repo)
    assert after["verdict"] == "verified"
    assert after["verified"] is True


def test_verify_and_annotate_reply_probes_unverified_claims_and_fails_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    calls: list[tuple[str, str]] = []
    real_probe = brain_claim_guard.run_falsification_probe

    def _spy(claim: str, reference: str, *, repo_root: Any = None) -> dict[str, Any]:
        calls.append((claim, reference))
        return real_probe(claim, reference, repo_root=repo_root)

    monkeypatch.setattr(brain_claim_guard, "run_falsification_probe", _spy)

    # `phantom_module.secret_fn` and `ghost_helper()` are ignored by verify_draft_claims
    # alone (neither verified nor falsified) and must be caught by run_falsification_probe.
    draft = "Call `phantom_module.secret_fn` or `ghost_helper()` in the pipeline."
    res = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Which helper should I call?",
        task_kind="coding",
        persist_beliefs=False,
    )

    assert calls == [
        ("Which helper should I call?", "phantom_module.secret_fn"),
        ("Which helper should I call?", "ghost_helper()"),
    ]
    assert res.passed is False
    assert res.mutated is True
    assert res.falsified_count == 2
    assert "[unverified ref: phantom_module.secret_fn]" in res.reply
    assert "[unverified ref: ghost_helper()]" in res.reply
    assert len(res.falsification_probes) == 2
    assert all(p["verdict"] == "falsified" and p["verified"] is False for p in res.falsification_probes)
    assert "Top-level module/package 'phantom_module'" in res.falsification_probes[0]["reason"]
    assert res.to_dict()["falsification_probes"] == [dict(p) for p in res.falsification_probes]


def test_verify_and_annotate_reply_does_not_reprobe_already_falsified_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    calls: list[str] = []
    real_probe = brain_claim_guard.run_falsification_probe

    def _spy(claim: str, reference: str, *, repo_root: Any = None) -> dict[str, Any]:
        calls.append(reference)
        return real_probe(claim, reference, repo_root=repo_root)

    monkeypatch.setattr(brain_claim_guard, "run_falsification_probe", _spy)

    draft = (
        "Use `pkg/service.py::ping`, skip `pkg/missing.py::fake_fn`, "
        "and do not call `phantom_mod.run`."
    )
    res = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="Review call sites",
        task_kind="coding",
        persist_beliefs=False,
    )

    assert calls == ["phantom_mod.run"]
    assert res.passed is False
    assert res.mutated is True
    assert "`pkg/service.py::ping`" in res.reply
    assert "[unverified ref: pkg/missing.py::fake_fn]" in res.reply
    assert "[unverified ref: phantom_mod.run]" in res.reply


def test_verify_and_annotate_reply_fails_when_probe_returns_verified_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)

    def _forced_falsify(claim: str, reference: str, *, repo_root: Any = None) -> dict[str, Any]:
        return {
            "verdict": "falsified",
            "verified": False,
            "claim": claim,
            "reference": reference,
            "reason": "Forced probe falsification.",
            "falsifiable_rule": f"FLAG unverified ref `{reference}`",
            "checked_count": 1,
            "verified_count": 0,
            "falsified_count": 1,
            "repo_root": str(repo.resolve()),
        }

    monkeypatch.setattr(brain_claim_guard, "run_falsification_probe", _forced_falsify)

    res = brain_claim_guard.verify_and_annotate_reply(
        "Check `mystery_token` in the codebase.",
        repo_root=repo,
        problem="Investigate mystery token",
        task_kind="coding",
        persist_beliefs=False,
    )

    assert res.passed is False
    assert len(res.falsification_probes) == 1
    assert res.falsification_probes[0]["verified"] is False


def test_verify_and_annotate_reply_has_empty_probes_when_all_verified(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    draft = "Call `pkg/service.py::Worker.execute` directly."

    res = brain_claim_guard.verify_and_annotate_reply(
        draft,
        repo_root=repo,
        problem="How do I run the worker?",
        task_kind="coding",
        persist_beliefs=False,
    )

    assert res.passed is True
    assert res.mutated is False
    assert res.falsification_probes == ()
    assert res.to_dict()["falsification_probes"] == []
