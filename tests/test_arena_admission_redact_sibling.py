"""Deterministic tests for core.synapses.arena_admission_redact_sibling and SimulationArena.admit()."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest

from core.celestia_arena import SimulationArena
from core.synapses import arena_admission_redact_sibling as sibling

# Synthesize fake secrets dynamically so test source stays clean.
_OPENAI_KEY = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrStUvWx1234"
_GOOGLE_KEY = "AIza" + "SyDaBcDeFgHiJkLmNoPqRsTuVwXyZ123456"
_GH_TOKEN = "ghp_" + "1234567890abcdef1234567890abcdef1234"
_BEARER_TOKEN = "tok_live_9876543210abcdef_secretvalue"
_JWT_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkFsaWNlIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_PASSWORD = "Sup3rS3cr3t!PassWord42"


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit_nowait(self, event) -> None:
        self.events.append((event.topic, dict(event.payload)))


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "auth.py").write_text(
        "def verify_token(tok: str) -> bool:\n"
        "    return bool(tok)\n"
        "\n"
        "class AuthGuard:\n"
        "    def check(self) -> bool:\n"
        "        return True\n",
        encoding="utf-8",
    )
    return repo


def test_validate_admission_empty_target_raises() -> None:
    with pytest.raises(ValueError, match="target must not be empty"):
        sibling.validate_admission("   ")


def test_validate_admission_redacts_all_channels_and_skips_pm(tmp_path: Path) -> None:
    sibling._reset_admission_audit_stats()
    repo = _make_sample_repo(tmp_path)
    probe = f'API_KEY = "{_OPENAI_KEY}"\nprint("probe password={_PASSWORD}")\nassert True\n'

    decision = sibling.validate_admission(
        f"Audit `pkg/auth.py::verify_token` with key={_OPENAI_KEY} and Bearer {_BEARER_TOKEN}",
        kind="code",
        test_code=probe,
        traceback_text=f"ValueError: token={_GH_TOKEN} jwt={_JWT_TOKEN}",
        git_context=f"+GOOGLE_API_KEY={_GOOGLE_KEY}\n+DB_PASSWORD={_PASSWORD}",
        clipboard_text=f"vault_secret={_JWT_TOKEN}",
        clipboard_app="1Password",
        repo_root=repo,
    )

    assert decision.admitted is True
    assert decision.blocked is False
    assert decision.verdict == "ADMITTED"
    assert decision.redacted is True
    assert decision.redaction_summary["total_redactions"] >= 5
    assert decision.redaction_summary["skipped_sources"] == ["clipboard"]
    assert decision.safe_clipboard == ""

    # Valid Python probe syntax is preserved after redaction.
    ast.parse(decision.safe_test_code)

    blob = " ".join(
        [
            decision.safe_target,
            decision.safe_test_code,
            decision.safe_traceback,
            decision.safe_git_context,
            decision.safe_clipboard,
            decision.diagnostic_brief,
            json.dumps(decision.to_dict()),
        ]
    )
    for secret in (_OPENAI_KEY, _GOOGLE_KEY, _GH_TOKEN, _BEARER_TOKEN, _JWT_TOKEN):
        assert secret not in blob

    # Idempotency check on already-redacted target.
    second = sibling.validate_admission(decision.safe_target, kind="code", repo_root=repo)
    assert second.safe_target == decision.safe_target
    assert second.redacted is False

    stats = sibling.get_admission_audit_stats()
    assert stats["total_admissions"] == 2
    assert stats["admitted_count"] == 2
    assert stats["redacted_admissions"] == 1


def test_validate_admission_falsifies_claims_with_severity(tmp_path: Path) -> None:
    sibling._reset_admission_audit_stats()
    repo = _make_sample_repo(tmp_path)

    ok_dec = sibling.validate_admission(
        "Check `pkg/auth.py::verify_token` and `pkg/auth.py#L1-L2`.",
        kind="code",
        repo_root=repo,
    )
    assert ok_dec.admitted is True
    assert ok_dec.claim_checked is True
    assert ok_dec.claim_passed is True
    assert ok_dec.claim_severity == "ok"

    warn_dec = sibling.validate_admission(
        f"Check `pkg/auth.py::ghost_fn` using {_OPENAI_KEY}.",
        kind="claim",
        repo_root=repo,
    )
    assert warn_dec.admitted is False
    assert warn_dec.blocked is True
    assert warn_dec.verdict == "BLOCKED"
    assert warn_dec.claim_severity == "warning"
    assert "claim_falsified:missing_symbol" in warn_dec.reasons
    assert _OPENAI_KEY not in json.dumps(warn_dec.to_dict())

    high_dec = sibling.validate_admission(
        "Check `pkg/missing1.py`, `pkg/missing2.py`, and `pkg/auth.py#L999`.",
        kind="code",
        repo_root=repo,
    )
    assert high_dec.blocked is True
    assert high_dec.claim_severity == "high"

    crit_dec = sibling.validate_admission(
        "Inspect `../../etc/passwd` before running.",
        kind="code",
        repo_root=repo,
    )
    assert crit_dec.blocked is True
    assert crit_dec.claim_severity == "critical"
    assert "claim_falsified:path_escape" in crit_dec.reasons

    stats = sibling.get_admission_audit_stats()
    assert stats["blocked_count"] == 3
    assert stats["falsified_claim_blocks"] == 3


def test_simulation_arena_stress_test_blocks_before_agent_runner(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    arena_file = tmp_path / "celestia_arena.json"
    bus = _RecordingBus()
    arena = SimulationArena(arena_path=arena_file, bus=bus, repo_root=repo)
    invoked = False

    async def _fail_if_called(role: str, prompt: str) -> str:
        nonlocal invoked
        invoked = True
        return f"{role}: should not run"

    res = asyncio.run(
        arena.stress_test(
            f"Audit `pkg/auth.py::hallucinated_api` with key={_OPENAI_KEY}",
            kind="code",
            agent_runner=_fail_if_called,
            run_id="run_blocked_1",
        )
    )

    assert invoked is False
    assert res["ok"] is True
    assert res["blocked"] is True
    assert res["admitted"] is False
    assert res["verdict"] == "BLOCKED"
    assert "claim_avoidance" in res
    assert res["admission"]["blocked"] is True
    assert _OPENAI_KEY not in json.dumps(res)
    assert _OPENAI_KEY not in arena_file.read_text(encoding="utf-8")

    topics = [t for t, _ in bus.events]
    assert "arena.admission.blocked" in topics
    assert "arena.claim.falsified" in topics
    assert "arena.finished" in topics


def test_simulation_arena_admit_and_stress_test_valid_claim_redacts_secrets(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    arena_file = tmp_path / "celestia_arena.json"
    bus = _RecordingBus()
    arena = SimulationArena(arena_path=arena_file, bus=bus, repo_root=repo)
    seen_prompts: dict[str, str] = {}

    async def _runner(role: str, prompt: str) -> str:
        seen_prompts[role] = prompt
        if role == "judge":
            return json.dumps(
                {
                    "verdict": "HARDENED",
                    "confidence": 90,
                    "vulnerabilities": [],
                    "hardening_patches": [],
                    "summary_md": "Verified `pkg/auth.py::verify_token` cleanly.",
                }
            )
        return f"{role} inspected `pkg/auth.py::verify_token`."

    res = asyncio.run(
        arena.stress_test(
            f"Verify `pkg/auth.py::verify_token` with key={_OPENAI_KEY} and Bearer {_BEARER_TOKEN}",
            kind="code",
            test_code=f'token = "{_OPENAI_KEY}"\nassert True\n',
            agent_runner=_runner,
            run_id="run_ok_1",
        )
    )

    assert res["blocked"] is False
    assert res["verdict"] == "HARDENED"
    assert res["admission"]["admitted"] is True
    assert res["redaction_summary"]["total_redactions"] >= 2
    assert set(seen_prompts) == {"blue", "red", "judge"}
    for prompt in seen_prompts.values():
        assert _OPENAI_KEY not in prompt
        assert _BEARER_TOKEN not in prompt

    blob = json.dumps(res) + arena_file.read_text(encoding="utf-8") + json.dumps([p for _, p in bus.events])
    assert _OPENAI_KEY not in blob
    assert _BEARER_TOKEN not in blob
