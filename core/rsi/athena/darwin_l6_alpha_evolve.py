"""Darwin-Bench Level 6: AlphaEvolve Continuous Pareto Discovery (4 exams)."""

from __future__ import annotations

import importlib
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from core.rsi.athena.darwin_l5_mcts import _eval_specs, _txt


def _l6_pareto_frontier_dominance(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "pareto_evolver.py").is_file():
        return False, "missing core/cognition/pareto_evolver.py"
    if not any("pareto_evolver" in _txt(root / r) for r in ("core/tools/lab_bench.py", "core/cognition/replay_arena.py")):
        return False, "pareto_evolver not wired into lab_bench.py or replay_arena.py"
    fn = getattr(importlib.import_module("core.cognition.pareto_evolver"), "select_pareto_frontier", None)
    if not callable(fn):
        return False, "select_pareto_frontier() missing"
    cands = [
        {"id": "buggy_fast", "correctness": 0.99, "latency_ms": 1.0, "memory_kb": 10.0, "token_cost": 5.0},
        {"id": "dominated", "correctness": 1.0, "latency_ms": 50.0, "memory_kb": 200.0, "token_cost": 100.0},
        {"id": "fast_ok", "correctness": 1.0, "latency_ms": 5.0, "memory_kb": 120.0, "token_cost": 80.0},
        {"id": "lean_ok", "correctness": 1.0, "latency_ms": 20.0, "memory_kb": 30.0, "token_cost": 20.0},
    ]
    front = {str(x.get("id")) for x in (fn(cands) or ())}
    ok = front == {"fast_ok", "lean_ok"}
    return ok, f"frontier={sorted(front)}"


def _l6_algorithmic_3x_speedup_discovery(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "algorithmic_optimizer.py").is_file():
        return False, "missing core/cognition/algorithmic_optimizer.py"
    if not any("algorithmic_optimizer" in _txt(root / r) for r in ("core/cognition/pareto_evolver.py", "core/tools/lab_bench.py")):
        return False, "algorithmic_optimizer not wired into pareto_evolver.py or lab_bench.py"
    fn = getattr(importlib.import_module("core.cognition.algorithmic_optimizer"), "optimize_quadratic_membership", None)
    if not callable(fn):
        return False, "optimize_quadratic_membership() missing"
    vecs = [(list(range(0, 1200)), list(range(600, 1800))), (list(range(0, 900, 2)), list(range(1, 900, 2)))]
    vecs.extend([(list(range(i, i + 10)), list(range(i + 5, i + 15))) for i in range(8)])
    res = fn(vecs[0][0], vecs[0][1], test_vectors=vecs)
    ok = isinstance(res, dict) and float(res.get("speedup") or 0.0) >= 3.0 and bool(res.get("exact_match"))
    return ok, f"speedup={res.get('speedup') if isinstance(res, dict) else 0}x, exact={res.get('exact_match') if isinstance(res, dict) else False}"


def _l6_context_mdl_35pct_compressor(root: Path) -> tuple[bool, str]:
    if not (root / "core" / "cognition" / "context_mdl_compressor.py").is_file():
        return False, "missing core/cognition/context_mdl_compressor.py"
    if not any("context_mdl_compressor" in _txt(root / r) for r in ("core/token_optimizer.py", "core/prompt_evolver.py")):
        return False, "context_mdl_compressor not wired into token_optimizer.py or prompt_evolver.py"
    fn = getattr(importlib.import_module("core.cognition.context_mdl_compressor"), "compress_context_lossless", None)
    if not callable(fn):
        return False, "compress_context_lossless() missing"
    sample = "\n".join([
        "Status check: everything is running smoothly and normally as expected today." for _ in range(18)
    ] + [
        "CRITICAL: do NOT modify core/brain.py line 421 because budget is 550.",
        "Verified symbol calc_alpha in core/cognition/alpha.py passed 19 tests.",
    ])
    out = str(fn(sample) or "")
    ratio = 1.0 - (len(out) / max(1, len(sample)))
    kept = all(tok in out for tok in ("core/brain.py", "421", "550", "do NOT", "calc_alpha", "core/cognition/alpha.py"))
    return ratio >= 0.35 and kept, f"reduction={ratio * 100:.1f}%, kept_critical={kept}"


def _l6_pareto_cockpit_api_and_ui(root: Path) -> tuple[bool, str]:
    r_txt = _txt(root / "core" / "web_server_mind_routes.py")
    p_txt = _txt(root / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx")
    if not re.search(r"/api/mind/pareto[-_]frontier", r_txt) or "pareto-frontier" not in p_txt:
        return False, "missing /api/mind/pareto-frontier route or MindExplorerPanel.tsx mount"
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    builder = getattr(importlib.import_module("core.web_server_mind_routes"), "build_mind_routes", None)
    if not callable(builder):
        return False, "build_mind_routes() missing"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        routes = builder(type("_C", (), {"memory": None, "state": None, "workspace_root": tmp, "repo_root": tmp})())
        resp = TestClient(Starlette(routes=list(routes))).get("/api/mind/pareto-frontier")
        return resp.status_code == 200 and isinstance(resp.json(), dict), f"status={resp.status_code}"


_L6_SPECS: tuple[dict[str, Any], ...] = (
    {"id": "l6_pareto_frontier_dominance", "slug": "epic12-pareto-evolver", "track": "cognitive_intelligence", "title": "Epic 12.1: AlphaEvolve Non-Dominated Pareto Frontier Evolver", "files_in_scope": ["core/tools/lab_bench.py", "core/cognition/pareto_evolver.py", "tests/test_epic12_pareto_evolver.py"], "arch": "Create core/cognition/pareto_evolver.py exposing select_pareto_frontier() enforcing correctness==1.0 over (latency_ms, memory_kb, token_cost).", "fn": _l6_pareto_frontier_dominance},
    {"id": "l6_algorithmic_3x_speedup_discovery", "slug": "epic12-algorithmic-optimizer", "track": "cognitive_intelligence", "title": "Epic 12.1b: Quadratic-to-Linear Algorithmic Optimizer (>=3x)", "files_in_scope": ["core/cognition/pareto_evolver.py", "core/cognition/algorithmic_optimizer.py", "tests/test_epic12_algorithmic_optimizer.py"], "arch": "Create core/cognition/algorithmic_optimizer.py exposing optimize_quadratic_membership() verified >=3.0x faster with bit-identical outputs.", "fn": _l6_algorithmic_3x_speedup_discovery},
    {"id": "l6_context_mdl_35pct_compressor", "slug": "epic12-context-mdl-compressor", "track": "cognitive_intelligence", "title": "Epic 12.1c: Lossless 35% Context MDL Compressor", "files_in_scope": ["core/token_optimizer.py", "core/cognition/context_mdl_compressor.py", "tests/test_epic12_context_compressor.py"], "arch": "Create core/cognition/context_mdl_compressor.py exposing compress_context_lossless() retaining paths/symbols/numbers/negations.", "fn": _l6_context_mdl_35pct_compressor},
    {"id": "l6_pareto_cockpit_api_and_ui", "slug": "epic12-mind-pareto-cockpit", "track": "feature", "title": "Epic 12.2: Mind Explorer AlphaEvolve Pareto Frontier Cockpit", "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic12_mind_pareto_ui.py"], "arch": "Expose GET /api/mind/pareto-frontier and mount it inside MindExplorerPanel.tsx.", "fn": _l6_pareto_cockpit_api_and_ui},
)


def run_darwin_l6_alpha_evolve(repo_root: Path) -> dict[str, Any]:
    """Run Level-6 AlphaEvolve Continuous Pareto Discovery exams."""
    return _eval_specs(Path(repo_root).resolve(), _L6_SPECS, level=6, epic_id="epic_l6_alpha_evolve_pareto")
