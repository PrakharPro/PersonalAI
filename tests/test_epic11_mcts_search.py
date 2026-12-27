from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys

from core.belief_graph import BeliefGraph
from core.cognition.compute_escalator import ComputeEscalator, select_compute_gear
from core.cognition.mcts_search import (
    get_mcts_telemetry_snapshot,
    run_adaptive_mcts,
    run_compound_autofix_search,
)


def test_adaptive_mcts_easy_gear_zero_branches() -> None:
    calls = 0

    def _score(c: str) -> float:
        nonlocal calls
        calls += 1
        return 1.0 if c == "b" else 0.0

    res = run_adaptive_mcts(["a", "b"], score_fn=_score, calibrated_confidence=0.9, mode="live")
    assert res["ok"] is True
    assert res["gear"] == "reflex"
    assert res["branches_evaluated"] == 0
    assert res["nodes_expanded"] == 0
    assert calls == 0


def test_adaptive_mcts_hard_gear_parallel_branches() -> None:
    scores = {"bad": 0.0, "partial": 0.4, "good": 1.0, "dead": 0.0}
    res = run_adaptive_mcts(
        ["bad", "partial", "good", "dead"],
        score_fn=lambda c: scores[c],
        calibrated_confidence=0.35,
        mode="live",
    )
    assert res["gear"] == "parallel_live"
    assert res["best"] == "good"
    assert res["best_score"] == 1.0
    assert 3 <= res["branches_evaluated"] <= 4


def test_adaptive_mcts_background_gear_uct_search() -> None:
    res = run_adaptive_mcts(
        [f"n{i}" for i in range(10)],
        score_fn=lambda c: 1.0 if c == "n8" else 0.1,
        calibrated_confidence=0.3,
        mode="background",
        max_nodes=10,
    )
    assert res["gear"] == "uct_background"
    assert res["best"] == "n8"
    assert 8 <= res["nodes_expanded"] <= 12
    snap = get_mcts_telemetry_snapshot()
    assert snap["total_runs"] >= 1
    assert snap["gear_counts"]["uct_background"] >= 1


def test_compute_escalator_wires_run_adaptive_mcts() -> None:
    esc = ComputeEscalator()
    easy = select_compute_gear(
        "hi",
        task_kind="chat",
        candidates=["a", "b"],
        score_fn=lambda c: 1.0 if c == "b" else 0.0,
        escalator=esc,
    )
    assert easy["gear"] == "reflex"
    assert easy["mcts_result"]["branches_evaluated"] == 0

    hard = select_compute_gear(
        "Implement a helper function to parse config files and verify edge-case fallback behavior",
        task_kind="coding",
        candidates=["bad", "partial", "good", "dead"],
        score_fn=lambda c: {"bad": 0.0, "partial": 0.4, "good": 1.0, "dead": 0.0}[c],
        escalator=esc,
    )
    assert hard["gear"] == "verify"
    assert hard["mcts_result"]["best"] == "good"
    assert 3 <= hard["mcts_result"]["branches_evaluated"] <= 4

    deep = select_compute_gear(
        "Debug deadlock in distributed transaction rollback",
        task_kind="debugging",
        error_streak=2,
        candidates=[f"n{i}" for i in range(10)],
        score_fn=lambda c: 1.0 if c == "n8" else 0.1,
        mode="background",
        max_nodes=10,
        escalator=esc,
    )
    assert deep["gear"] == "branch_and_critic"
    assert deep["mcts_result"]["best"] == "n8"
    assert 8 <= deep["mcts_result"]["nodes_expanded"] <= 12


def test_compound_autofix_search_chains_two_patches_without_touching_decoy(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text(
        "def compute(row: dict, num: int, den: int) -> float:\n    return (row['val'] + num) / den\n",
        encoding="utf-8",
    )
    decoy_src = "def keep_me() -> int:\n    return 7\n"
    (tmp_path / "decoy.py").write_text(decoy_src, encoding="utf-8")
    tf = tmp_path / "test_compound.py"
    tf.write_text(
        "from calc import compute\n"
        "assert compute({'val': 4}, 6, 2) == 5.0\n"
        "assert compute({}, 4, 2) in (None, 0, 0.0, 2.0)\n"
        "assert compute({'val': 4}, 6, 0) in (None, 0, 0.0)\n",
        encoding="utf-8",
    )
    pr = subprocess.run([sys.executable, str(tf)], cwd=str(tmp_path), capture_output=True, text=True, timeout=10)
    bg = BeliefGraph(db_path=tmp_path / "bg.sqlite3")
    res = run_compound_autofix_search(
        tmp_path,
        pr.stderr or "KeyError/ZeroDivisionError",
        test_cmd=[sys.executable, str(tf)],
        belief_graph=bg,
    )
    assert res["fixed"] is True
    assert res["steps_applied"] >= 2
    assert res["decoys_untouched"] is True
    assert (tmp_path / "decoy.py").read_text(encoding="utf-8") == decoy_src


def test_darwin_l5_mcts_exams_pass() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    try:
        from core.rsi.athena.darwin_l5_mcts import (
            _l5_adaptive_3gear_mcts_search,
            _l5_multi_branch_compound_autofix,
        )
    except ModuleNotFoundError:
        spec = importlib.util.spec_from_file_location(
            "darwin_l5_mcts_standalone",
            repo_root / "core" / "rsi" / "athena" / "darwin_l5_mcts.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _l5_adaptive_3gear_mcts_search = mod._l5_adaptive_3gear_mcts_search
        _l5_multi_branch_compound_autofix = mod._l5_multi_branch_compound_autofix
    ok1, detail1 = _l5_adaptive_3gear_mcts_search(repo_root)
    assert ok1 is True, detail1
    ok2, detail2 = _l5_multi_branch_compound_autofix(repo_root)
    assert ok2 is True, detail2
