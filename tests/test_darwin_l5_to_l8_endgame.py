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

    # Gated Mastery Staircase: only active_frontier_level blueprints emitted (0 L6/L7/L8 leaks while L5 < 80%)
    assert db["active_frontier_level"] == 5
    emitted_tiers = {int(bp.get("tier") or 0) for bp in db["failing_blueprints"]}
    assert emitted_tiers == {5}, f"Expected strictly L5 blueprints while L5<80%, got {emitted_tiers}"

    g = evaluate_red_queen_gauntlet(PROJECT_ROOT)
    assert g["unlocked_tier"] == 4
    assert g["active_frontier_level"] == 5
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
