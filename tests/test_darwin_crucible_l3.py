from __future__ import annotations

from pathlib import Path

from core.rsi.athena.codebase_map import (
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
)
from core.rsi.athena.darwin_crucible import run_darwin_crucible
from core.rsi.athena.darwin_ladder import run_darwin_ladder
from core.rsi.athena.iq_gauntlet import evaluate_red_queen_gauntlet

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_darwin_crucible_loc_and_no_stubs() -> None:
    caps = {
        "core/rsi/athena/darwin_crucible.py": 340,
        "core/rsi/athena/darwin_ladder.py": 360,
        "core/rsi/athena/darwin_bench.py": 340,
        "core/rsi/athena/saturation_and_epics.py": 360,
    }
    for rel, cap in caps.items():
        src = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
        assert loc <= cap, f"{rel} exceeded cap {cap}: {loc}"
        assert detect_hollow_stub_module(src) == []
        assert detect_echo_only_templates_in_source(src) == []


def test_darwin_crucible_l3_live_gradient() -> None:
    res = run_darwin_crucible(PROJECT_ROOT)
    assert res["total_challenges"] == 5
    assert res["elapsed_ms"] < 5000.0
    by_id = {c["id"]: c for c in res["challenges"]}
    assert by_id["l3_adversarial_50_memory_contradiction"]["passed"] is True
    assert by_id["l3_closed_loop_autopsy_mdl_survival"]["passed"] is True
    assert len(res["failing_blueprints"]) == 5 - res["passed_count"]

    g = evaluate_red_queen_gauntlet(PROJECT_ROOT)
    by_probe = {p["id"]: p for p in g["probe_results"]}
    assert "darwin_crucible_l3_adversarial" in by_probe
    assert g["darwin_passed"] == 7
    assert g["darwin_l2_passed"] == 7
    assert g["darwin_l3_total"] == 5
    if res["passed_count"] < 4:
        assert by_probe["darwin_crucible_l3_adversarial"]["passed"] is False
        assert g["gauntlet_score"] < 100.0


def test_darwin_ladder_gates_l2_6_behind_stage_1_1(tmp_path: Path) -> None:
    res = run_darwin_ladder(tmp_path)
    by_id = {c["id"]: c for c in res["challenges"]}
    assert by_id["l2_belief_graph_live_chat_rows"]["passed"] is False
    emitted_slugs = {bp["slug"] for bp in res["failing_blueprints"]}
    assert "epic1-belief-graph-chat-telemetry" not in emitted_slugs


def test_darwin_ladder_does_not_pollute_live_belief_graph() -> None:
    import sqlite3

    bg_db = PROJECT_ROOT / "data" / "belief_graph.sqlite3"
    if not bg_db.is_file():
        return
    with sqlite3.connect(bg_db) as conn:
        before_h = conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone()[0]
        before_e = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    run_darwin_ladder(PROJECT_ROOT)
    with sqlite3.connect(bg_db) as conn:
        after_h = conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone()[0]
        after_e = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    assert after_h == before_h, f"Benchmark polluted live hypotheses: {before_h} -> {after_h}"
    assert after_e == before_e, f"Benchmark polluted live evidence: {before_e} -> {after_e}"
