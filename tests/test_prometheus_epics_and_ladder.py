from __future__ import annotations

from pathlib import Path
import subprocess

from core.rsi.athena.chancellery import AthenaChancelleryDaemon
from core.rsi.athena.codebase_map import (
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
)
from core.rsi.athena.darwin_bench import run_darwin_bench
from core.rsi.athena.iq_gauntlet import evaluate_red_queen_gauntlet
from core.rsi.athena.pr_reviewer import inspect_diff_engineering_gates
from core.rsi.athena.saturation_and_epics import (
    compute_saturation_ledger,
    is_proposal_saturated,
    scan_next_epic_stages,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def test_self_dogfooding_loc_and_no_stubs() -> None:
    caps = {
        "core/rsi/athena/saturation_and_epics.py": 360,
        "core/rsi/athena/darwin_ladder.py": 360,
        "core/rsi/athena/darwin_bench.py": 340,
    }
    for rel, cap in caps.items():
        src = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
        assert loc <= cap, f"{rel} exceeded cap {cap}: {loc}"
        assert detect_hollow_stub_module(src) == []
        assert detect_echo_only_templates_in_source(src) == []


def test_saturation_ledger_blocks_rewired_pairs_but_allows_epics_and_darwin(tmp_path: Path) -> None:
    (tmp_path / "core" / "synapses").mkdir(parents=True)
    (tmp_path / "data").mkdir(parents=True)
    recent_merged = [
        {"changed_files": ["core/celestia_reasoner.py", "core/cognition/claim_verifier.py"]},
        {"changed_files": ["core/celestia_reasoner.py", "core/cognition/claim_verifier.py"]},
        {"changed_files": ["core/celestia_reasoner.py", "core/tools/code_graph.py"]},
    ]
    active_runs = [{"id": 190, "title": "Wire Claim Verifier into Reasoner", "slug": "wire-cv"}]
    ledger = compute_saturation_ledger(tmp_path, recent_merged=recent_merged, active_runs=active_runs)
    assert "core/celestia_reasoner.py" in ledger["saturated_files"]
    assert "Wire Claim Verifier into Reasoner" in ledger["active_or_ready_titles"]

    blocked, reason = is_proposal_saturated(
        ["core/celestia_reasoner.py", "core/cognition/claim_verifier.py"],
        ledger,
    )
    assert blocked is True
    assert "saturated_organ_pair" in reason

    assert is_proposal_saturated(
        ["core/celestia_reasoner.py", "core/cognition/claim_verifier.py"],
        ledger,
        is_epic=True,
    ) == (False, "")
    assert is_proposal_saturated(
        ["core/celestia_reasoner.py", "core/cognition/claim_verifier.py"],
        ledger,
        is_darwin_fix=True,
    ) == (False, "")
    assert is_proposal_saturated(
        ["core/celestia_reasoner.py", "core/cognition/claim_verifier.py"],
        ledger,
        has_user_pitch=True,
    ) == (False, "")


def test_epic_stages_unlock_strictly_in_order(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir(parents=True)
    (tmp_path / "core" / "brain.py").write_text("# brain\n", encoding="utf-8")
    stages_0 = scan_next_epic_stages(tmp_path)
    by_epic_0 = {s["epic_id"]: s for s in stages_0}
    assert by_epic_0["epic_live_verify_before_speak"]["stage_index"] == 1

    # Simulate Stage 1 landing
    guard = tmp_path / "core" / "cognition" / "brain_claim_guard.py"
    guard.parent.mkdir(parents=True)
    guard.write_text("def verify_and_annotate_reply(text):\n    return text\n", encoding="utf-8")

    stages_1 = scan_next_epic_stages(tmp_path)
    by_epic_1 = {s["epic_id"]: s for s in stages_1}
    assert by_epic_1["epic_live_verify_before_speak"]["stage_index"] == 2

    # Simulate Stage 2 landing via token marker + parent ChatStage.tsx existing for Stage 3
    (tmp_path / "web" / "src" / "components").mkdir(parents=True)
    (tmp_path / "web" / "src" / "components" / "ChatStage.tsx").write_text("// chat\n", encoding="utf-8")
    guard.write_text("def verify_and_annotate_reply(text):\n    return record_evidence(text)\n", encoding="utf-8")
    stages_2 = scan_next_epic_stages(tmp_path)
    by_epic_2 = {s["epic_id"]: s for s in stages_2}
    assert by_epic_2["epic_live_verify_before_speak"]["stage_index"] == 3


def test_gate7_blocks_sprawl_and_thin_passthrough_wrappers(tmp_path: Path) -> None:
    repo = tmp_path / "g7_repo"
    (repo / "core" / "cognition").mkdir(parents=True)
    (repo / "core" / "existing.py").write_text("VAL = 1\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Non-canonical core/ directory sprawl
    sprawl = repo / "core" / "random_sprawl" / "helper.py"
    sprawl.parent.mkdir(parents=True)
    sprawl.write_text(
        "def run_logic(x: int) -> int:\n"
        "    if x > 0:\n        return x * 2\n"
        "    if x < 0:\n        return -x\n"
        "    return 0\n",
        encoding="utf-8",
    )
    res_sprawl = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert not res_sprawl["passed"]
    assert any("Directory sprawl guard" in v for v in res_sprawl["wrapper_violations"])
    sprawl.unlink()
    sprawl.parent.rmdir()

    # Thin passthrough wrapper inside core/cognition/
    thin = repo / "core" / "cognition" / "thin_wrapper.py"
    thin.write_text("def forward_call(x):\n    return x\n", encoding="utf-8")
    res_thin = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert not res_thin["passed"]
    assert any("Thin passthrough wrapper guard" in v for v in res_thin["wrapper_violations"])
    thin.unlink()

    # Substantive module passes Gate 7
    real_mod = repo / "core" / "cognition" / "real_logic.py"
    real_mod.write_text(
        "def compute_score(items: list[int]) -> int:\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        if item > 0:\n"
        "            total += item\n"
        "    return total\n",
        encoding="utf-8",
    )
    res_ok = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="feature")
    assert res_ok["wrapper_violations"] == []


def test_chancellery_dedups_ready_to_merge_and_serializes_epics(tmp_path: Path) -> None:
    chan = AthenaChancelleryDaemon(repo_root=tmp_path, orchestrator=None, memory=None, state_path=tmp_path / "athena.json")
    open_items = [
        {
            "id": 1,
            "priority": 10,
            "status": "open",
            "title": "Duplicate Ready Run",
            "linked_run_id": 190,
            "suggested_files": ["core/a.py"],
            "evidence": {"blueprint": {"slug": "dup-ready", "title": "Duplicate Ready Run", "files_in_scope": ["core/a.py"]}},
        },
        {
            "id": 2,
            "priority": 10,
            "status": "open",
            "title": "Epic A Stage 1",
            "suggested_files": ["core/b.py"],
            "evidence": {"epic_id": "epic_a", "blueprint": {"slug": "ea-1", "title": "Epic A Stage 1", "epic_id": "epic_a", "files_in_scope": ["core/b.py"]}},
        },
        {
            "id": 3,
            "priority": 10,
            "status": "open",
            "title": "Epic A Stage 2",
            "suggested_files": ["core/c.py"],
            "evidence": {"epic_id": "epic_a", "blueprint": {"slug": "ea-2", "title": "Epic A Stage 2", "epic_id": "epic_a", "files_in_scope": ["core/c.py"]}},
        },
        {
            "id": 4,
            "priority": 9,
            "status": "open",
            "title": "Independent Upgrade",
            "suggested_files": ["core/d.py"],
            "evidence": {"blueprint": {"slug": "indep", "title": "Independent Upgrade", "files_in_scope": ["core/d.py"]}},
        },
    ]
    selected, _props = chan.select_next_2wide_wave(
        open_items,
        max_items=4,
        blocked_titles={"duplicate ready run"},
        blocked_run_ids={190},
    )
    ids = [it["id"] for it in selected]
    assert 1 not in ids
    assert 2 in ids
    assert 3 not in ids  # Serialized behind Stage 1 of epic_a
    assert 4 in ids


def test_darwin_bench_v2_reports_truthful_l2_gradient() -> None:
    bench = run_darwin_bench(PROJECT_ROOT)
    assert bench["level1_passed"] == 7
    assert bench["level1_total"] == 7
    assert bench["level1_score"] == 100.0
    assert bench["level2_total"] == 7
    l2_by_id = {c["id"]: c for c in bench["level2_challenges"]}
    assert l2_by_id["l2_brain_tool_pack_exposure"]["passed"] is True
    assert l2_by_id["l2_shade_authority_coverage"]["passed"] is True

    gauntlet = evaluate_red_queen_gauntlet(PROJECT_ROOT)
    by_probe = {p["id"]: p for p in gauntlet["probe_results"]}
    assert by_probe["darwin_bench_live_fire"]["passed"] is True
    assert "darwin_ladder_l2_capabilities" in by_probe
    if bench["level2_passed"] < 6:
        assert by_probe["darwin_ladder_l2_capabilities"]["passed"] is False
        assert gauntlet["gauntlet_score"] < 100.0
        assert gauntlet["unlocked_tier"] == 2
