from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
from typing import Any

from core.rsi.athena.cabinet_summit import UpgradeCabinetSummitRunner
from core.rsi.athena.chancellery import AthenaChancelleryDaemon
from core.rsi.athena.codebase_map import (
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
)
from core.rsi.athena.darwin_bench import run_darwin_bench
from core.rsi.athena.pr_reviewer import AthenaPRReviewer
from core.rsi.athena.saturation_and_epics import (
    compute_saturation_ledger,
    infer_epic_metadata_for_blueprint,
)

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


def test_infer_epic_metadata_matches_paraphrased_epics() -> None:
    m1 = infer_epic_metadata_for_blueprint(
        title="Live Verify-Before-Speak Guard in HybridBrain",
        files_in_scope=["core/brain.py", "core/cognition/brain_claim_guard.py"],
    )
    assert m1 is not None and m1["epic_id"] == "epic_live_verify_before_speak" and m1["stage_index"] == 1
    m3 = infer_epic_metadata_for_blueprint(
        title="Unified Secret-Redacted DevWingman Diagnostic Sense",
        files_in_scope=["core/steward.py", "core/cognition/dev_wingman.py"],
    )
    assert m3 is not None and m3["epic_id"] == "epic_live_dev_wingman" and m3["stage_index"] == 1
    m4 = infer_epic_metadata_for_blueprint(
        title="Register Read-Only Mind and Blast-Radius API Routes",
        files_in_scope=["core/web_server.py", "core/web_server_mind_routes.py"],
    )
    assert m4 is not None and m4["epic_id"] == "epic_mind_explorer_ui" and m4["stage_index"] == 1
    assert infer_epic_metadata_for_blueprint(title="Random helper", files_in_scope=["core/foo.py"]) is None


def test_revalidate_auto_pardons_stale_epics_only_when_head_advanced_or_unstamped(tmp_path: Path) -> None:
    from core.memory import HashingEmbedder, MemoryStore

    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core" / "brain.py").write_text("# brain\n", encoding="utf-8")
    (tmp_path / "core" / "steward.py").write_text("# steward\n", encoding="utf-8")
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "head1")
    cur_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(tmp_path), text=True).strip()

    mem = MemoryStore(db_path=tmp_path / "m.db", embedder=HashingEmbedder(dim=32))
    mem.initialize()
    try:
        # 1. Blocked Epic 1.1 missing epic_id stamp -> MUST auto-pardon
        it_unstamped = mem.upsert_rsi_backlog_item(
            fingerprint="fp_ep1",
            title="Live Verify-Before-Speak Guard in HybridBrain",
            problem_statement="p",
            source="athena",
            priority=9,
            suggested_files=["core/brain.py", "core/cognition/brain_claim_guard.py"],
            evidence={"strikes": 2, "base_head_sha": cur_sha},
        )
        mem.update_rsi_backlog_item(it_unstamped["id"], status="blocked")

        # 2. Blocked Epic 3.1 stamped WITH current HEAD -> MUST STAY BLOCKED (no thrash!)
        it_same_head = mem.upsert_rsi_backlog_item(
            fingerprint="fp_ep3",
            title="Unified Secret-Redacted DevWingman Diagnostic Sense",
            problem_statement="p",
            source="athena",
            priority=10,
            suggested_files=["core/steward.py", "core/cognition/dev_wingman.py"],
            evidence={"strikes": 3, "epic_id": "epic_live_dev_wingman", "last_failed_head_sha": cur_sha},
        )
        mem.update_rsi_backlog_item(it_same_head["id"], status="blocked")

        runner = UpgradeCabinetSummitRunner(repo_root=tmp_path, memory=mem)
        res = runner.revalidate_pile_against_head()
        assert res["pardoned"] == 1
        assert mem.get_rsi_backlog_item(it_unstamped["id"])["status"] == "dismissed"
        assert mem.get_rsi_backlog_item(it_same_head["id"])["status"] == "blocked"
    finally:
        mem.close()


def test_cancelled_run_immune_to_strikes_and_epic_gets_extra_strike(tmp_path: Path) -> None:
    from core.memory import HashingEmbedder, MemoryStore

    mem = MemoryStore(db_path=tmp_path / "m2.db", embedder=HashingEmbedder(dim=32))
    mem.initialize()
    try:
        it = mem.upsert_rsi_backlog_item(
            fingerprint="fp_ep1_strike",
            title="Epic 1.1: Live Verify-Before-Speak Guard in HybridBrain",
            problem_statement="p",
            source="athena",
            priority=10,
            suggested_files=["core/brain.py", "core/cognition/brain_claim_guard.py"],
            evidence={"strikes": 0, "epic_id": "epic_live_verify_before_speak"},
        )
        chan = AthenaChancelleryDaemon(repo_root=tmp_path, orchestrator=None, memory=mem, state_path=tmp_path / "a.json")

        # Cancelled run MUST NOT increment strikes or drop priority
        after_cancel = asyncio.run(chan._record_item_failure_strike(it["id"], "CancelledError: RSI run cancelled during building."))
        assert after_cancel["status"] == "open"
        assert after_cancel["priority"] == 10
        assert int(after_cancel["evidence"]["strikes"]) == 0

        # Real failures: strikes 1 and 2 keep Epic open with priority floor >= 9; strike 3 blocks it
        s1 = asyncio.run(chan._record_item_failure_strike(it["id"], "RuntimeError: test failed 1"))
        assert s1["status"] == "open" and s1["priority"] >= 9 and int(s1["evidence"]["strikes"]) == 1
        s2 = asyncio.run(chan._record_item_failure_strike(it["id"], "RuntimeError: test failed 2"))
        assert s2["status"] == "open" and s2["priority"] >= 9 and int(s2["evidence"]["strikes"]) == 2
        s3 = asyncio.run(chan._record_item_failure_strike(it["id"], "RuntimeError: test failed 3"))
        assert s3["status"] == "blocked" and int(s3["evidence"]["strikes"]) == 3
    finally:
        mem.close()


def test_saturation_module_loc_cap() -> None:
    src = (PROJECT_ROOT / "core" / "rsi" / "athena" / "saturation_and_epics.py").read_text(encoding="utf-8")
    loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
    assert loc <= 360, f"saturation_and_epics.py exceeded 360 LOC: {loc}"
    assert detect_hollow_stub_module(src) == []
    assert detect_echo_only_templates_in_source(src) == []
