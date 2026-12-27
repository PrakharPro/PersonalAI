"""Verification tests for Darwin-Bench L1-L4 24/24 seal & Gated L5-L8 Endgame Staircase."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from core.rsi.athena import (
    GEN5_TO_8_ENDGAME_EPICS,
    compute_track_quotas,
    evaluate_red_queen_gauntlet,
    run_darwin_l5_mcts,
    run_darwin_l6_alpha_evolve,
    run_darwin_l7_godel_mdl,
    run_darwin_l8_nemesis,
)
from core.rsi.athena.darwin_bench import run_darwin_bench
from core.rsi.athena.frontier_scanner import synthesize_evergreen_blueprints
from core.rsi.athena.saturation_and_epics import scan_next_epic_stages

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _snapshot_belief_rows() -> list[tuple]:
    db = PROJECT_ROOT / "data" / "belief_graph.sqlite3"
    if not db.is_file():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute("SELECT id, status, support_count, refute_count FROM hypotheses ORDER BY id").fetchall()
    finally:
        con.close()


def test_l1_through_l4_sealed_24_of_24_and_staircase_gates_l5_only() -> None:
    before = _snapshot_belief_rows()
    db = run_darwin_bench(PROJECT_ROOT)
    after = _snapshot_belief_rows()
    assert after == before, "Full L1-L8 Darwin-Bench must NEVER mutate live data/belief_graph.sqlite3!"

    # L1-L4 24/24 (100%) SEALED!
    assert (db["level1_passed"], db["level1_total"]) == (7, 7)
    assert (db["level2_passed"], db["level2_total"]) == (7, 7)
    assert (db["level3_passed"], db["level3_total"]) == (5, 5)
    assert (db["level4_passed"], db["level4_total"]) == (5, 5)
    assert db["base_l1_l4_combined_score"] == 100.0

    # L5-L8 all expose 4 deterministic exams
    assert db["level5_total"] == 4
    assert db["level6_total"] == 4
    assert db["level7_total"] == 4
    assert db["level8_total"] == 4

    # Gated Mastery Staircase: only active_frontier_level blueprints emitted (0 higher-tier leaks)
    frontier = int(db["active_frontier_level"])
    assert 5 <= frontier <= 8
    emitted_tiers = {int(bp.get("tier") or 0) for bp in db["failing_blueprints"]}
    if db["failing_blueprints"]:
        assert emitted_tiers == {frontier}, f"Expected strictly L{frontier} blueprints, got {emitted_tiers}"

    g = evaluate_red_queen_gauntlet(PROJECT_ROOT)
    assert g["unlocked_tier"] == frontier - 1 or (frontier == 8 and g["unlocked_tier"] in (7, 8))
    assert g["active_frontier_level"] == frontier
    by_probe = {p["id"]: p for p in g["probe_results"]}
    for pid in ("darwin_l5_mcts", "darwin_l6_alpha_evolve", "darwin_l7_godel_mdl", "darwin_l8_nemesis"):
        assert pid in by_probe


def test_individual_l5_to_l8_harnesses_run_cleanly() -> None:
    assert run_darwin_l5_mcts(PROJECT_ROOT)["total_challenges"] == 4
    assert run_darwin_l6_alpha_evolve(PROJECT_ROOT)["total_challenges"] == 4
    assert run_darwin_l7_godel_mdl(PROJECT_ROOT)["total_challenges"] == 4
    assert run_darwin_l8_nemesis(PROJECT_ROOT)["total_challenges"] == 4
    assert len(GEN5_TO_8_ENDGAME_EPICS) == 4


def test_scan_next_epic_stages_respects_max_unlocked_level() -> None:
    l5_only = scan_next_epic_stages(PROJECT_ROOT, max_unlocked_level=5)
    ids = {e["epic_id"] for e in l5_only}
    assert "epic_l6_alpha_evolve_pareto" not in ids
    assert "epic_l7_godel_mdl_vault" not in ids
    assert "epic_l8_omni_nemesis_selfplay" not in ids


def test_auto_25pct_mdl_diet_boosts_monolith_split_quota_when_health_low(tmp_path: Path) -> None:
    diet_weights = {"cognitive_intelligence": 0.40, "new_instruments": 0.20, "iq_gauntlet": 0.15, "monolith_split": 0.25}
    quotas = compute_track_quotas([], slots_to_fill=8, weights=diet_weights)
    assert quotas["monolith_split"] >= 2

    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    for stem in ("prompt_registry", "telemetry_dispatcher"):
        (tmp_path / "core" / f"{stem}.py").write_text("class Big:\n    pass\n", encoding="utf-8")
    pkt = {
        "debaited_health": {"health_score": 20, "unclaimed_island_candidates": []},
        "unsplit_monolith_clusters": [
            {"file": "core/prompt_registry.py", "name": "PromptCatalogEngine", "loc": 500, "start_line": 1, "end_line": 500},
            {"file": "core/telemetry_dispatcher.py", "name": "MetricsFlushWorker", "loc": 450, "start_line": 1, "end_line": 450},
        ],
    }
    bps = synthesize_evergreen_blueprints(tmp_path, packet=pkt, existing_fps=set(), existing_titles_low=set(), known_titles=[], needed=4)
    assert sum(1 for b in bps if b.get("track") == "monolith_split") == 2


def test_self_dogfood_endgame_modules_under_360_loc() -> None:
    for rel in (
        "core/cognition/autofix_synthesizer.py",
        "core/rsi/athena/darwin_l5_mcts.py",
        "core/rsi/athena/darwin_l6_alpha_evolve.py",
        "core/rsi/athena/darwin_l7_godel_mdl.py",
        "core/rsi/athena/darwin_l8_nemesis.py",
        "core/rsi/athena/gen5_to_8_epics.py",
        "core/rsi/athena/saturation_and_epics.py",
    ):
        p = PROJECT_ROOT / rel
        assert p.is_file(), f"Missing {rel}"
        loc = len(p.read_text(encoding="utf-8").splitlines())
        assert loc <= 360, f"{rel} exceeds 360 LOC ({loc})"


def test_audit_fixes_l2_skill_compiler_fitness_cache_and_auto_mdl_summit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from core.memory import MemoryStore
    from core.rsi.athena import cabinet_summit as cs_mod
    from core.rsi.athena.chancellery import _build_fitness_cache
    from core.shades import AUTHORITY_TOOL_MAP

    # 1. compile_and_verify_skill mapped under skill_synthesis
    assert "compile_and_verify_skill" in AUTHORITY_TOOL_MAP["skill_synthesis"]

    # 2. _build_fitness_cache retains L4-L8 & active_frontier_level (no bg refresh wipe)
    fit = {
        "gauntlet_score": 81.2,
        "avg_organ_degree": 7.25,
        "synapse_density_pct": 16.6,
        "darwin_bench_score": 100.0,
        "darwin_passed": 7,
        "darwin_total": 7,
        "darwin_l2_score": 100.0,
        "darwin_l2_passed": 7,
        "darwin_l2_total": 7,
        "darwin_l3_score": 100.0,
        "darwin_l3_passed": 5,
        "darwin_l3_total": 5,
        "darwin_l4_score": 100.0,
        "darwin_l4_passed": 5,
        "darwin_l4_total": 5,
        "active_frontier_level": 5,
        "darwin_l5_score": 75.0,
        "darwin_l5_passed": 3,
        "darwin_l5_total": 4,
        "darwin_l6_score": 0.0,
        "darwin_l6_passed": 0,
        "darwin_l6_total": 4,
        "darwin_l7_score": 0.0,
        "darwin_l7_passed": 0,
        "darwin_l7_total": 4,
        "darwin_l8_score": 75.0,
        "darwin_l8_passed": 3,
        "darwin_l8_total": 4,
        "unlocked_tier": 4,
        "passed_count": 10,
        "total_probes": 14,
        "active_synapses_count": 225,
        "total_organs": 63,
    }
    cache = _build_fitness_cache(fit)
    for key in ("darwin_l4_score", "darwin_l5_score", "darwin_l6_score", "darwin_l7_score", "darwin_l8_score", "active_frontier_level"):
        assert cache[key] == fit[key]

    # 3. Auto-MDL Diet (health_score < 60): allows 2 splits & injects 1 when LLM returns 0 splits
    (tmp_path / "core").mkdir(parents=True, exist_ok=True)
    big_src = "class PromptCatalogEngine:\n" + ("    def m(self):\n        return 1\n" * 60)
    (tmp_path / "core" / "prompt_registry.py").write_text(big_src, encoding="utf-8")
    (tmp_path / "core" / "telemetry_dispatcher.py").write_text(
        "class MetricsFlushWorker:\n" + ("    def run(self):\n        return 2\n" * 60),
        encoding="utf-8",
    )
    (tmp_path / "core" / "live_target.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")

    monkeypatch.setattr(cs_mod, "scan_codebase_health", lambda *_a, **_kw: {"health_score": 20, "monoliths": [], "islands": []})
    fake_pkt = {
        "debaited_health": {"health_score": 20, "unclaimed_island_candidates": []},
        "unsplit_monolith_clusters": [
            {"file": "core/prompt_registry.py", "name": "PromptCatalogEngine", "loc": 180, "start_line": 1, "end_line": 181},
            {"file": "core/telemetry_dispatcher.py", "name": "MetricsFlushWorker", "loc": 180, "start_line": 1, "end_line": 181},
        ],
        "product_horizon_theme": {"title": "Auto-MDL Test"},
        "attendee_frontier_dossiers": {},
    }
    monkeypatch.setattr(cs_mod, "build_summit_frontier_packet", lambda *_a, **_kw: fake_pkt)

    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    runner_inject = cs_mod.UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem,
        summits_path=tmp_path / "summits_inject.jsonl",
        summit_runner=lambda **_kw: {"opening_statement": "ok", "pitches": [], "closing_decree": "ok"},
    )
    res_inject = asyncio.run(runner_inject.convene_summit(high_watermark=12, max_new_per_summit=6))
    mem.close()
    assert any("Monolith" in str(it.get("title") or "") for it in res_inject["items"])

    two_splits_payload = {
        "opening_statement": "ok",
        "closing_decree": "ok",
        "pitches": [
            {
                "speaker_id": "reason",
                "speaker_name": "Logos",
                "track": "monolith_split",
                "verdict": "APPROVED",
                "score": 8.6,
                "blueprint": {
                    "slug": "extract-prompt-catalog-engine",
                    "track": "monolith_split",
                    "title": "Extract PromptCatalogEngine from prompt_registry Monolith",
                    "problem_statement": "prompt_registry.py embeds PromptCatalogEngine inline.",
                    "user_value": "Reduces prompt_registry.py size cleanly.",
                    "proposed_architecture": "Move PromptCatalogEngine into core/prompt_registry_catalog.py.",
                    "entry_point_wiring": "Re-export PromptCatalogEngine in core/prompt_registry.py.",
                    "files_in_scope": ["core/prompt_registry.py", "core/prompt_registry_catalog.py", "tests/test_prompt_catalog.py"],
                },
            },
            {
                "speaker_id": "space",
                "speaker_name": "Asmoday",
                "track": "monolith_split",
                "verdict": "APPROVED",
                "score": 8.5,
                "blueprint": {
                    "slug": "extract-metrics-flush-worker",
                    "track": "monolith_split",
                    "title": "Extract MetricsFlushWorker from telemetry_dispatcher Monolith",
                    "problem_statement": "telemetry_dispatcher.py embeds MetricsFlushWorker inline.",
                    "user_value": "Reduces telemetry_dispatcher.py size cleanly.",
                    "proposed_architecture": "Move MetricsFlushWorker into core/telemetry_dispatcher_worker.py.",
                    "entry_point_wiring": "Re-export MetricsFlushWorker in core/telemetry_dispatcher.py.",
                    "files_in_scope": ["core/telemetry_dispatcher.py", "core/telemetry_dispatcher_worker.py", "tests/test_metrics_worker.py"],
                },
            },
        ],
    }
    mem2 = MemoryStore(tmp_path / "mem2.db")
    mem2.initialize()
    runner_two = cs_mod.UpgradeCabinetSummitRunner(
        repo_root=tmp_path,
        memory=mem2,
        summits_path=tmp_path / "summits_two.jsonl",
        summit_runner=lambda **_kw: two_splits_payload,
    )
    res_two = asyncio.run(runner_two.convene_summit(high_watermark=12, max_new_per_summit=6))
    mem2.close()
    assert res_two["stocked"] == 2
    assert "split_quota_full" not in "\n".join(res_two["rejected"])


def test_gate8_toolspec_authority_coverage_and_near_threshold_monolith_ranking(tmp_path: Path) -> None:
    import subprocess
    from core.rsi.athena.frontier_scanner import build_summit_frontier_packet
    from core.rsi.athena.pr_reviewer import inspect_diff_engineering_gates
    from core.shades import AUTHORITY_TOOL_MAP

    # 1. Both live newly forged tools mapped in core/shades.py
    assert "arena_vulnerability_report" in AUTHORITY_TOOL_MAP["red_team_arena"]
    assert "shell_session_snapshot" in AUTHORITY_TOOL_MAP["workspace_exec"]

    # 2. Gate 8 catches newly registered unmapped ToolSpec in a real temp git repo
    repo = tmp_path / "gate8_repo"
    (repo / "core" / "tools").mkdir(parents=True)
    shades_file = repo / "core" / "shades.py"
    shades_file.write_text(
        'AUTHORITY_TOOL_MAP = {"workspace_exec": ("fs_read",)}\nUNIVERSAL_SHADE_TOOLS = ()\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    tool_file = repo / "core" / "tools" / "demo_tool.py"
    tool_file.write_text(
        'from dataclasses import dataclass\n@dataclass\nclass ToolSpec:\n    name: str\n'
        'def register_demo(reg):\n    return ToolSpec(name="brand_new_unmapped_tool")\n',
        encoding="utf-8",
    )
    res_bad = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="new_instruments")
    assert res_bad["passed"] is False
    assert any("brand_new_unmapped_tool" in v for v in res_bad["authority_violations"])

    shades_file.write_text(
        'AUTHORITY_TOOL_MAP = {"workspace_exec": ("fs_read", "brand_new_unmapped_tool")}\nUNIVERSAL_SHADE_TOOLS = ()\n',
        encoding="utf-8",
    )
    res_ok = inspect_diff_engineering_gates(repo, base_ref="HEAD", track="new_instruments")
    assert res_ok["authority_violations"] == []

    # 3. Near-threshold critical monolith (3,750 LOC) ranks ahead of 9,500 LOC giant monolith,
    #    and .ts monolith generates a .ts sibling path with a .py pytest file.
    f_repo = tmp_path / "frontier_repo"
    (f_repo / "core").mkdir(parents=True)
    (f_repo / "web" / "src" / "slices").mkdir(parents=True)
    ts_mono = f_repo / "web" / "src" / "slices" / "celestiaSlice.ts"
    ts_mono.write_text("export function sampleSliceFn() { return 1; }\n" * 3750, encoding="utf-8")
    giant_py = f_repo / "core" / "giant_mono.py"
    giant_py.write_text("class GiantEngine:\n" + ("    def m(self):\n        return 1\n" * 300), encoding="utf-8")
    # Pad giant_mono past 9,500 LOC
    with giant_py.open("a", encoding="utf-8") as fh:
        fh.write("\n# pad\n" * 4400)

    pkt = build_summit_frontier_packet(
        f_repo,
        health_map={"health_score": 20, "monoliths": [], "islands": []},
        theme_cursor=0,
    )
    clusters = pkt["unsplit_monolith_clusters"]
    assert clusters, "Expected unsplit monolith clusters"
    assert clusters[0]["file"] == "web/src/slices/celestiaSlice.ts"

    bps = synthesize_evergreen_blueprints(
        f_repo,
        packet=pkt,
        existing_fps=set(),
        existing_titles_low=set(),
        known_titles=[],
        needed=4,
    )
    ts_bp = next(b for b in bps if b.get("track") == "monolith_split")
    assert any(p.endswith(".ts") and "celestiaSlice_" in p for p in ts_bp["files_in_scope"])
    assert any(p.startswith("tests/test_") and p.endswith(".py") for p in ts_bp["files_in_scope"])


def test_l7_monolith_milestone_targets_near_threshold_files_not_brain_memory() -> None:
    res = run_darwin_l7_godel_mdl(PROJECT_ROOT)
    l74_bps = [bp for bp in res["failing_blueprints"] if bp.get("exam_id") == "l7_structural_monolith_reduction_milestone" or "Epic 13.2" in str(bp.get("title") or "")]
    for bp in l74_bps:
        files = list(bp.get("files_in_scope") or [])
        assert "core/brain.py" not in files
        assert "core/memory.py" not in files
        assert any(p.startswith("tests/test_") and p.endswith(".py") for p in files)
        assert len(files) >= 3

    l7_epic = next(e for e in GEN5_TO_8_ENDGAME_EPICS if e["epic_id"] == "epic_l7_godel_mdl_vault")
    stage_slugs = {s["slug"] for s in l7_epic["stages"]}
    assert {
        "epic13-diet-celestia-slice",
        "epic13-diet-celestia-autonomy",
        "epic13-diet-throne-workspace",
    }.issubset(stage_slugs)
