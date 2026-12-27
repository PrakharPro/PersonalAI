"""Unit & live-sandbox tests for Darwin-Bench Level 4 (Singularity Apex Crucible) & Gen-4 Epics."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from core.memory import MemoryStore
from core.rsi.athena import (
    GEN4_SINGULARITY_EPICS,
    coalesce_wave_bundles,
    evaluate_red_queen_gauntlet,
    run_darwin_singularity,
)
from core.rsi.athena.darwin_bench import run_darwin_bench

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _snapshot_live_belief_rows() -> list[tuple]:
    db = PROJECT_ROOT / "data" / "belief_graph.sqlite3"
    if not db.is_file():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute(
            "SELECT id, status, support_count, refute_count FROM hypotheses ORDER BY id"
        ).fetchall()
    finally:
        con.close()


def test_darwin_singularity_l4_runs_cleanly_without_polluting_live_belief_graph() -> None:
    before = _snapshot_live_belief_rows()
    res = run_darwin_singularity(PROJECT_ROOT)
    after = _snapshot_live_belief_rows()

    assert after == before, "Darwin L4 must NEVER mutate live data/belief_graph.sqlite3!"
    assert res["total_challenges"] == 5
    assert 0.0 <= float(res["level4_score"]) <= 100.0
    assert len(res["challenges"]) == 5

    ids = {c["id"] for c in res["challenges"]}
    assert ids == {
        "l4_closed_loop_autofix_synthesizer",
        "l4_counterfactual_blast_radius_simulator",
        "l4_brier_calibrated_epistemic_router",
        "l4_causal_experience_skill_distiller",
        "l4_full_loop_workbench_intelligence_cockpit",
    }

    if res["passed_count"] < 5:
        assert len(res["failing_blueprints"]) == 5 - res["passed_count"]
        for bp in res["failing_blueprints"]:
            assert bp["tier"] == 4
            assert bp["priority"] == 10
            assert bp["epic_id"]
            assert bp["files_in_scope"]


def test_darwin_bench_and_gauntlet_expose_l4_and_tier_unlock_logic() -> None:
    db = run_darwin_bench(PROJECT_ROOT)
    assert db["level4_total"] == 5
    assert len(db["level4_challenges"]) == 5
    expected_base = round(
        0.25 * float(db["level1_score"])
        + 0.25 * float(db["level2_score"])
        + 0.25 * float(db["level3_score"])
        + 0.25 * float(db["level4_score"]),
        1,
    )
    assert db["base_l1_l4_combined_score"] == expected_base
    expected_combined = round(
        sum(float(db[f"level{n}_score"]) for n in range(1, 9)) / 8.0,
        1,
    )
    assert db["combined_score"] == expected_combined

    g = evaluate_red_queen_gauntlet(PROJECT_ROOT)
    assert g["darwin_l4_total"] == 5
    assert g["darwin_l3_total"] == 5
    by_probe = {p["id"]: p for p in g["probe_results"]}
    assert "darwin_singularity_l4_apex" in by_probe
    assert by_probe["darwin_singularity_l4_apex"]["tier"] == 4

    non_l4_ok = all(
        p["passed"]
        for pid, p in by_probe.items()
        if pid not in ("darwin_singularity_l4_apex", "darwin_l5_mcts", "darwin_l6_alpha_evolve", "darwin_l7_godel_mdl", "darwin_l8_nemesis")
    )
    l4_ok = bool(by_probe["darwin_singularity_l4_apex"]["passed"])
    if non_l4_ok and not l4_ok:
        assert g["unlocked_tier"] == 3
    elif non_l4_ok and l4_ok:
        assert g["unlocked_tier"] >= 4


def test_gen4_epic8_coalesces_into_fullstack_2x_capsule(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "mem_gen4.db")
    mem.initialize()

    for rel in (
        "core/planner.py",
        "core/web_server_mind_routes.py",
        "web/src/components/celestia/modules/MindExplorerPanel.tsx",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# base\n", encoding="utf-8")

    lead = mem.upsert_rsi_backlog_item(
        fingerprint="epic:epic_counterfactual_blast_simulator:epic8-counterfactual-blast-simulator",
        title="Epic 8.1: Counterfactual AST Blast-Radius Simulator",
        problem_statement="Simulate breaking edits before disk writes.",
        source="athena_chancellery",
        priority=10,
        suggested_files=[
            "core/planner.py",
            "core/cognition/counterfactual_simulator.py",
            "tests/test_epic8_counterfactual_simulator.py",
        ],
        evidence={
            "track": "cognitive_intelligence",
            "epic_id": "epic_counterfactual_blast_simulator",
            "stage_index": 1,
            "blueprint": {
                "slug": "epic8-counterfactual-blast-simulator",
                "title": "Epic 8.1: Counterfactual AST Blast-Radius Simulator",
                "track": "cognitive_intelligence",
                "problem_statement": "Simulate breaking edits before disk writes.",
                "user_value": "Prevents broken caller regressions.",
                "proposed_architecture": "Create core/cognition/counterfactual_simulator.py.",
                "files_in_scope": [
                    "core/planner.py",
                    "core/cognition/counterfactual_simulator.py",
                    "tests/test_epic8_counterfactual_simulator.py",
                ],
                "acceptance_criteria": ["Catches broken callers"],
                "epic_id": "epic_counterfactual_blast_simulator",
                "stage_index": 1,
            },
        },
    )

    bundles = coalesce_wave_bundles(
        tmp_path,
        [lead],
        max_slots=3,
        max_items_per_bundle=3,
        max_fe=1,
        enable_bundling=True,
        memory=mem,
    )
    assert len(bundles) == 1
    cap = bundles[0]
    assert cap["bundle_kind"] == "feature_capsule"
    assert cap["bundle_size"] == 2
    assert "[Capsule 2x]" in cap["proposal"].title
    assert cap["epic_id"] == "epic_counterfactual_blast_simulator"
    assert len(GEN4_SINGULARITY_EPICS) == 4


def test_self_dogfood_darwin_l4_modules_under_360_loc() -> None:
    for rel in (
        "core/rsi/athena/darwin_singularity.py",
        "core/rsi/athena/gen4_epics.py",
        "core/rsi/athena/saturation_and_epics.py",
    ):
        p = PROJECT_ROOT / rel
        assert p.is_file(), f"Missing {rel}"
        loc = len(p.read_text(encoding="utf-8").splitlines())
        assert loc <= 360, f"{rel} exceeds 360 LOC ({loc})"
