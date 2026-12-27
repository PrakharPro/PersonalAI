"""Darwin-Bench Level 5: Adaptive 3-Gear System-2 MCTS & Code World Models (4 exams)."""

from __future__ import annotations

from collections.abc import Callable
import importlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from core.belief_graph import BeliefGraph


def _txt(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
    except OSError:
        return ""


def _l5_adaptive_3gear_mcts_search(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "mcts_search.py").is_file():
        return False, "missing core/cognition/mcts_search.py"
    if not any("mcts_search" in _txt(root / r) for r in ("core/cognition/compute_escalator.py", "core/brain.py", "core/celestia_reasoner.py")):
        return False, "mcts_search is not wired into compute_escalator.py, brain.py, or celestia_reasoner.py"
    fn = getattr(importlib.import_module("core.cognition.mcts_search"), "run_adaptive_mcts", None)
    if not callable(fn):
        return False, "run_adaptive_mcts() missing"
    easy = fn(candidates=["a", "b"], score_fn=lambda c: 1.0 if c == "b" else 0.0, calibrated_confidence=0.9, mode="live")
    hard = fn(candidates=["bad", "partial", "good", "dead"], score_fn=lambda c: {"bad": 0.0, "partial": 0.4, "good": 1.0, "dead": 0.0}[c], calibrated_confidence=0.35, mode="live")
    deep = fn(candidates=[f"n{i}" for i in range(10)], score_fn=lambda c: 1.0 if c == "n8" else 0.1, calibrated_confidence=0.3, mode="background", max_nodes=10)
    ok = (
        int(easy.get("branches_evaluated", -1)) == 0
        and hard.get("best") == "good" and 3 <= int(hard.get("branches_evaluated", 0)) <= 4
        and deep.get("best") == "n8" and 8 <= int(deep.get("nodes_expanded", 0)) <= 12
    )
    return ok, f"easy={easy.get('branches_evaluated')}, hard={hard.get('best')}/{hard.get('branches_evaluated')}, deep={deep.get('best')}/{deep.get('nodes_expanded')}"


def _l5_programmatic_code_world_model(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "code_world_model.py").is_file():
        return False, "missing core/cognition/code_world_model.py"
    if not any("code_world_model" in _txt(root / r) for r in ("core/planner.py", "core/celestia_reasoner.py")):
        return False, "code_world_model is not wired into planner.py or celestia_reasoner.py"
    fn = getattr(importlib.import_module("core.cognition.code_world_model"), "simulate_plan", None)
    if not callable(fn):
        return False, "simulate_plan() missing"
    init = {"credits": 10, "locks": 0, "done": False}
    plan_bad = [lambda s: {**s, "credits": s["credits"] - 6}, lambda s: {**s, "locks": 1}, lambda s: {**s, "credits": s["credits"] - 6}, lambda s: {**s, "done": True}]
    plan_good = [lambda s: {**s, "credits": s["credits"] - 4}, lambda s: {**s, "locks": 1}, lambda s: {**s, "credits": s["credits"] - 4}, lambda s: {**s, "locks": 0}, lambda s: {**s, "done": True}]
    res = fn(init, {"greedy": plan_bad, "safe": plan_good}, invariants=[lambda s: s["credits"] >= 0, lambda s: s["locks"] <= 1])
    ok = isinstance(res, dict) and res.get("selected_plan") == "safe" and "greedy" in (res.get("rejected_plans") or {})
    return ok, f"selected={res.get('selected_plan')}, rejected={list((res.get('rejected_plans') or {}).keys())}"


def _l5_multi_branch_compound_autofix(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "mcts_search.py").is_file() or not (root / "core" / "cognition" / "autofix_synthesizer.py").is_file():
        return False, "missing mcts_search.py or autofix_synthesizer.py"
    fn = getattr(importlib.import_module("core.cognition.mcts_search"), "run_compound_autofix_search", None)
    if not callable(fn):
        return False, "run_compound_autofix_search() missing"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "calc.py").write_text("def compute(row: dict, num: int, den: int) -> float:\n    return (row['val'] + num) / den\n", encoding="utf-8")
        decoy_src = "def keep_me() -> int:\n    return 7\n"
        (tmp / "decoy.py").write_text(decoy_src, encoding="utf-8")
        tf = tmp / "test_compound.py"
        tf.write_text("from calc import compute\nassert compute({'val': 4}, 6, 2) == 5.0\nassert compute({}, 4, 2) in (None, 0, 0.0, 2.0)\nassert compute({'val': 4}, 6, 0) in (None, 0, 0.0)\n", encoding="utf-8")
        pr = subprocess.run([sys.executable, str(tf)], cwd=str(tmp), capture_output=True, text=True, timeout=10)
        res = fn(tmp, pr.stderr or "KeyError/ZeroDivisionError", test_cmd=[sys.executable, str(tf)], belief_graph=BeliefGraph(db_path=tmp / "bg_l5.sqlite3"))
        ok = isinstance(res, dict) and bool(res.get("fixed")) and _txt(tmp / "decoy.py") == decoy_src
        return ok, f"fixed={res.get('fixed') if isinstance(res, dict) else False}, steps={res.get('steps_applied') if isinstance(res, dict) else None}"


def _l5_mind_mcts_telemetry_cockpit(root: Path) -> tuple[bool, str]:
    r_txt = _txt(root / "core" / "web_server_mind_routes.py")
    p_txt = _txt(root / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx")
    if not re.search(r"/api/mind/mcts[-_]search", r_txt) or "mcts-search" not in p_txt:
        return False, "missing /api/mind/mcts-search route or MindExplorerPanel.tsx mount"
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    builder = getattr(importlib.import_module("core.web_server_mind_routes"), "build_mind_routes", None)
    if not callable(builder):
        return False, "build_mind_routes() missing"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        routes = builder(type("_C", (), {"memory": None, "state": None, "workspace_root": tmp, "repo_root": tmp})())
        resp = TestClient(Starlette(routes=list(routes))).get("/api/mind/mcts-search")
        return resp.status_code == 200 and isinstance(resp.json(), dict), f"status={resp.status_code}"


_L5_SPECS: tuple[dict[str, Any], ...] = (
    {"id": "l5_adaptive_3gear_mcts_search", "slug": "epic11-adaptive-3gear-mcts", "track": "cognitive_intelligence", "title": "Epic 11.1: Adaptive 3-Gear Execution-Grounded MCTS Search", "files_in_scope": ["core/cognition/compute_escalator.py", "core/cognition/mcts_search.py", "tests/test_epic11_mcts_search.py"], "arch": "Create core/cognition/mcts_search.py with run_adaptive_mcts() (0-branch easy, 3-4 parallel hard, 8-12 node UCT background) and run_compound_autofix_search().", "fn": _l5_adaptive_3gear_mcts_search},
    {"id": "l5_programmatic_code_world_model", "slug": "epic11-code-world-model", "track": "cognitive_intelligence", "title": "Epic 11.1b: Programmatic Code World Model Plan Simulator", "files_in_scope": ["core/planner.py", "core/cognition/code_world_model.py", "tests/test_epic11_code_world_model.py"], "arch": "Create core/cognition/code_world_model.py exposing simulate_plan(initial_state, candidate_plans, invariants) wired into core/planner.py.", "fn": _l5_programmatic_code_world_model},
    {"id": "l5_multi_branch_compound_autofix", "slug": "epic11-compound-autofix-search", "track": "cognitive_intelligence", "title": "Epic 11.1c: Multi-Step Compound Bug Autofix Tree Search", "files_in_scope": ["core/cognition/mcts_search.py", "core/cognition/autofix_synthesizer.py", "tests/test_epic11_compound_autofix.py"], "arch": "Add run_compound_autofix_search() using intermediate assertion Process Rewards to chain 2+ edits.", "fn": _l5_multi_branch_compound_autofix},
    {"id": "l5_mind_mcts_telemetry_cockpit", "slug": "epic11-mind-mcts-cockpit", "track": "feature", "title": "Epic 11.2: Mind Explorer MCTS 3-Gear Search Cockpit", "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic11_mind_mcts_ui.py"], "arch": "Expose GET /api/mind/mcts-search in core/web_server_mind_routes.py and mount it in MindExplorerPanel.tsx.", "fn": _l5_mind_mcts_telemetry_cockpit},
)


def _eval_specs(root: Path, specs: tuple[dict[str, Any], ...], *, level: int, epic_id: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    results, fails = [], []
    for sp in specs:
        c0 = time.perf_counter()
        try:
            ok, detail = sp["fn"](root)
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        results.append({"id": sp["id"], "passed": bool(ok), "detail": str(detail), "elapsed_ms": round((time.perf_counter() - c0) * 1000.0, 2), "epic_id": epic_id, "files_in_scope": list(sp["files_in_scope"])})
        if not ok:
            fails.append({
                "probe_id": f"darwin_{sp['id']}", "epic_id": epic_id, "stage_index": 2 if sp["track"] == "feature" else 1,
                "slug": sp["slug"], "track": sp["track"], "domain": "celestia" if sp["track"] == "feature" else "kiri_core",
                "priority": 10, "tier": level, "title": sp["title"], "detail": str(detail),
                "problem_statement": f"Darwin-Bench L{level} exam '{sp['id']}' failed: {detail}",
                "user_value": f"Advances Kiri toward Tier-{level} autonomous capability '{sp['id']}'.",
                "proposed_architecture": sp["arch"], "entry_point_wiring": f"Pass {sp['id']} end-to-end.",
                "files_in_scope": list(sp["files_in_scope"]), "acceptance_criteria": [f"Passes {sp['id']}", "Zero regressions"], "touches_overlay": False,
            })
    pc, tot = sum(1 for r in results if r["passed"]), len(results)
    return {f"level{level}_score": round((100.0 * pc / tot), 1) if tot else 0.0, "passed_count": pc, "total_challenges": tot, "challenges": results, "failing_blueprints": fails, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2)}


def run_darwin_l5_mcts(repo_root: Path) -> dict[str, Any]:
    """Run Level-5 Adaptive 3-Gear MCTS & Code World Model exams in temp sandboxes."""
    return _eval_specs(Path(repo_root).resolve(), _L5_SPECS, level=5, epic_id="epic_l5_system2_mcts")
