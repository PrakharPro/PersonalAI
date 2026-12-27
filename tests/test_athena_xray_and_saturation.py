from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
from typing import Any

from core.rsi.athena.codebase_map import (
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
)
from core.rsi.athena.darwin_bench import run_darwin_bench
from core.rsi.athena.pr_reviewer import AthenaPRReviewer
from core.rsi.athena.saturation_and_epics import compute_saturation_ledger

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def test_pr_reviewer_xray_context_and_unclipped_prod_file(tmp_path: Path) -> None:
    repo = tmp_path / "xray_repo"
    (repo / "core" / "cognition").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "core" / "brain.py").write_text("def respond(text: str) -> str:\n    return text\n", encoding="utf-8")
    (repo / "core" / "cognition" / "claim_verifier.py").write_text(
        "def verify_draft_claims(draft: str, repo_root=None):\n    return {'ok': True, 'draft': draft}\n",
        encoding="utf-8",
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Add a new 7,500+ char production module importing existing unmodified claim_verifier
    # plus a huge test file to verify prod code comes first and is NOT clipped at 6,000 chars.
    pad = "\n".join(f"    # logic padding line {i:03d} for unclipped verification" for i in range(130))
    new_mod = (
        "from core.cognition.claim_verifier import verify_draft_claims\n\n"
        "def verify_and_annotate_reply(text: str, repo_root=None) -> str:\n"
        f"{pad}\n"
        "    if '`' in text:\n"
        "        rep = verify_draft_claims(text, repo_root=repo_root)\n"
        "        notes = [k for k, v in rep.items() if v]\n"
        "        if notes:\n"
        "            return f'{text} [{notes}:{tail_sentinel_fn(True)}]'\n"
        "    return text\n\n"
        "def tail_sentinel_fn(flag: bool) -> int:\n"
        "    return 42 if flag else 7\n"
    )
    assert len(new_mod) > 6500
    (repo / "core" / "cognition" / "brain_claim_guard.py").write_text(new_mod, encoding="utf-8")
    (repo / "core" / "brain.py").write_text(
        "from core.cognition.brain_claim_guard import verify_and_annotate_reply\n\n"
        "def respond(text: str) -> str:\n"
        "    return verify_and_annotate_reply(text)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_big.py").write_text("# " + ("x" * 20_000) + "\n", encoding="utf-8")

    captured: dict[str, Any] = {}

    def _fake_llm(*, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        captured.update(payload)
        return {
            "decision": "REQUEST_CHANGES",
            "scores": {
                "wiring_completeness": 5.0,
                "user_value": 5.5,
                "modularity": 8.5,
                "non_redundancy": 9.0,
            },
            "summary": "Claim verifier appeared absent from file_delta_ledger.",
            "blocking_issues": [
                "core/cognition/claim_verifier.py is imported by brain_claim_guard.py but does not exist in the file_delta_ledger; verify_and_annotate_reply() cannot function end-to-end without it.",
                "The diff excerpt truncates before showing tail_sentinel_fn implementation.",
            ],
            "repair_instructions": [
                "Add core/cognition/claim_verifier.py to file_delta_ledger.",
            ],
        }

    reviewer = AthenaPRReviewer(llm_reviewer=_fake_llm)
    verdict = asyncio.run(
        reviewer.review_worktree(
            repo,
            base_ref="HEAD",
            run_id=195,
            proposal={
                "slug": "epic1-brain-verify-before-speak",
                "title": "Epic 1.1: Live Verify-Before-Speak Guard in HybridBrain",
                "files_in_scope": ["core/brain.py", "core/cognition/brain_claim_guard.py"],
                "acceptance_criteria": ["Flag fabricated citations in HybridBrain.respond()"],
            },
        )
    )

    assert any("core/cognition/claim_verifier.py" in e and "verify_draft_claims" in e for e in captured["verified_existing_repo_imports"])
    assert "tail_sentinel_fn" in captured["diff_excerpt"]
    assert "tail_sentinel_fn" in captured["ast_verified_new_symbols"]["core/cognition/brain_claim_guard.py"]
    assert captured["epic_stage_contract"]["epic_id"] == "epic_live_verify_before_speak"
    assert captured["epic_stage_contract"]["stage_index"] == 1
    assert captured["epic_stage_contract"]["stage_total"] == 3
    # False-positive hallucinated missing-in-ledger & truncation issues were stripped -> cleanly APPROVED!
    assert verdict.decision == "APPROVED"
    assert verdict.blocking_issues == ()


def test_saturation_git_merge_fallback_and_darwin_l2_expansion() -> None:
    ledger = compute_saturation_ledger(PROJECT_ROOT)
    assert len(ledger["file_touch_counts"]) >= 5, f"Expected populated file_touch_counts from -m --first-parent: {ledger}"
    ledger_strict = compute_saturation_ledger(PROJECT_ROOT, file_touch_limit=2)
    assert len(ledger_strict["saturated_files"]) >= 1, f"Expected non-empty saturated_files at limit=2: {ledger_strict}"

    dl_src = (PROJECT_ROOT / "core" / "rsi" / "athena" / "darwin_ladder.py").read_text(encoding="utf-8")
    dl_loc = dl_src.count("\n") + (1 if dl_src and not dl_src.endswith("\n") else 0)
    assert dl_loc <= 360, f"darwin_ladder.py exceeded 360 LOC: {dl_loc}"
    assert detect_hollow_stub_module(dl_src) == []
    assert detect_echo_only_templates_in_source(dl_src) == []

    bench = run_darwin_bench(PROJECT_ROOT)
    assert bench["level1_passed"] == 7
    assert bench["level1_total"] == 7
    assert bench["level2_total"] == 7
    assert bench["level2_passed"] >= 3
