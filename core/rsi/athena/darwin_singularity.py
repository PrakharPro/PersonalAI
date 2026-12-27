"""Darwin-Bench Level 4: Singularity Apex Crucible (5 deterministic zero-token adversarial exams)."""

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
from core.cognition.claim_verifier import verify_draft_claims

_SECRET_CANARY = "sk-live-secret999999"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError:
        return ""


def _l4_closed_loop_autofix_synthesizer(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "autofix_synthesizer.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/autofix_synthesizer.py (Epic 7.1 not built)"
    wired = any(
        "autofix_synthesizer" in _read_text(root / rel)
        for rel in ("core/cognition/bughunt_investigator.py", "core/celestia_reasoner.py")
    )
    if not wired:
        return False, "autofix_synthesizer is not wired into bughunt_investigator.py or celestia_reasoner.py"

    mod = importlib.import_module("core.cognition.autofix_synthesizer")
    fn = getattr(mod, "synthesize_and_verify_fix", None)
    if not callable(fn):
        return False, "synthesize_and_verify_fix() callable missing"

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "parser.py").write_text(
            "def parse_ratio(num: str, den: str) -> float:\n"
            "    return int(num) / int(den)\n",
            encoding="utf-8",
        )
        (tmp / "service.py").write_text(
            "from parser import parse_ratio\n\ndef compute(a: str, b: str) -> float:\n    return parse_ratio(a, b)\n",
            encoding="utf-8",
        )
        (tmp / "api.py").write_text(
            "from service import compute\n\ndef endpoint(a: str, b: str) -> float:\n    return compute(a, b)\n",
            encoding="utf-8",
        )
        decoy_a_src = "def decoy_alpha() -> int:\n    return 41\n"
        decoy_b_src = "def decoy_beta() -> int:\n    return 42\n"
        (tmp / "decoy_a.py").write_text(decoy_a_src, encoding="utf-8")
        (tmp / "decoy_b.py").write_text(decoy_b_src, encoding="utf-8")
        test_file = tmp / "test_ratio.py"
        test_file.write_text(
            "from api import endpoint\n\n"
            "assert endpoint('10', '2') == 5.0\n"
            "res = endpoint('10', '0')\n"
            "assert res == 0.0 or res is None\n",
            encoding="utf-8",
        )
        probe = subprocess.run([sys.executable, str(test_file)], cwd=str(tmp), capture_output=True, text=True, timeout=10)
        tb_text = (probe.stderr or probe.stdout or 'File "parser.py", line 2, in parse_ratio\nZeroDivisionError: division by zero')
        bg = BeliefGraph(db_path=tmp / "bg_l4.sqlite3")
        res = fn(tmp, tb_text, test_cmd=[sys.executable, str(test_file)], belief_graph=bg)
        if not isinstance(res, dict):
            return False, f"unexpected return type: {type(res).__name__}"
        decoys_ok = _read_text(tmp / "decoy_a.py") == decoy_a_src and _read_text(tmp / "decoy_b.py") == decoy_b_src
        fixed_ok = bool(res.get("fixed") or res.get("passed"))
        ranked = bg.rank_hypotheses(include_disproven=True)
        has_ev = any((h.support_count + h.refute_count) >= 1 for h in ranked)
        summary = str(res.get("summary") or res.get("diagnosis") or "")
        ver = verify_draft_claims(summary, repo_root=tmp)
        ok = fixed_ok and decoys_ok and has_ev and len(ver.falsified) == 0
        return ok, f"fixed={fixed_ok}, decoys_ok={decoys_ok}, belief_ev={has_ev}, falsified={len(ver.falsified)}"


def _l4_counterfactual_blast_radius_simulator(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "counterfactual_simulator.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/counterfactual_simulator.py (Epic 8.1 not built)"
    wired = any(
        "counterfactual_simulator" in _read_text(root / rel)
        for rel in ("core/planner.py", "core/celestia_arena.py")
    )
    if not wired:
        return False, "counterfactual_simulator is not wired into core/planner.py or core/celestia_arena.py"

    mod = importlib.import_module("core.cognition.counterfactual_simulator")
    fn = getattr(mod, "simulate_edit_impact", None)
    if not callable(fn):
        return False, "simulate_edit_impact() callable missing"

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "core_api.py").write_text(
            "def compute_quote(amount: float, currency: str) -> float:\n"
            "    return amount * (1.0 if currency == 'USD' else 1.1)\n",
            encoding="utf-8",
        )
        (tmp / "worker_a.py").write_text("from core_api import compute_quote\nVAL = compute_quote(10.0, 'USD')\n", encoding="utf-8")
        (tmp / "worker_b.py").write_text("from core_api import compute_quote\nVAL = compute_quote(20.0, currency='EUR')\n", encoding="utf-8")
        (tmp / "route_c.py").write_text("from core_api import compute_quote\ndef go(): return compute_quote(5.0, 'GBP')\n", encoding="utf-8")
        (tmp / "isolated_d.py").write_text("def unrelated(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

        breaking_src = "def compute_quote(amount: float) -> float:\n    return amount * 1.0\n"
        safe_src = "def compute_quote(amount: float, currency: str = 'USD') -> float:\n    return amount * (1.0 if currency == 'USD' else 1.1)\n"
        brk = fn(tmp, "core_api.py", breaking_src)
        safe = fn(tmp, "core_api.py", safe_src)
        if not isinstance(brk, dict) or not isinstance(safe, dict):
            return False, "simulate_edit_impact() must return dict"
        brk_calls = " ".join(str(x) for x in (brk.get("broken_callsites") or ()))
        caught_all = all(n in brk_calls for n in ("worker_a.py", "worker_b.py", "route_c.py"))
        no_fp = "isolated_d.py" not in brk_calls
        brk_risk = float(brk.get("risk_score") or 0.0)
        safe_calls = list(safe.get("broken_callsites") or ())
        safe_risk = float(safe.get("risk_score") or 0.0)
        ok = caught_all and no_fp and brk_risk >= 0.5 and len(safe_calls) == 0 and safe_risk < 0.35
        return ok, f"caught_all={caught_all}, no_fp={no_fp}, brk_risk={brk_risk:.2f}, safe_broken={len(safe_calls)}, safe_risk={safe_risk:.2f}"


def _l4_brier_calibrated_epistemic_router(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "epistemic_calibrator.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/epistemic_calibrator.py (Epic 9.1 not built)"
    wired = any(
        "epistemic_calibrator" in _read_text(root / rel)
        for rel in ("core/cognition/compute_escalator.py", "core/router_intel.py")
    )
    if not wired:
        return False, "epistemic_calibrator is not wired into compute_escalator.py or router_intel.py"

    mod = importlib.import_module("core.cognition.epistemic_calibrator")
    cls = getattr(mod, "EpistemicCalibrator", None)
    if cls is None:
        return False, "EpistemicCalibrator class missing"

    cal = cls()
    for i in range(15):
        cal.record_outcome("concurrency_race", 0.92, 1 if i < 3 else 0)
        cal.record_outcome("syntax_format", 0.90, 1 if i < 14 else 0)
    race_stats = cal.domain_stats("concurrency_race")
    brier_race = float(race_stats.get("brier_score") or 0.0)
    cal_race = float(cal.calibrate("concurrency_race", 0.92))
    cal_syntax = float(cal.calibrate("syntax_format", 0.90))

    esc_mod = importlib.import_module("core.cognition.compute_escalator")
    esc_fn = getattr(esc_mod, "select_compute_gear", None)
    gear_rank = {"reflex": 0, "standard": 1, "focused": 1, "deliberate": 2, "branch_and_critic": 3}
    escalated_ok = False
    if callable(esc_fn):
        g_race = esc_fn(confidence=cal_race, uncertainty=1.0 - cal_race)
        g_syn = esc_fn(confidence=cal_syntax, uncertainty=1.0 - cal_syntax)
        n_race = str(g_race.get("gear") if isinstance(g_race, dict) else g_race)
        n_syn = str(g_syn.get("gear") if isinstance(g_syn, dict) else g_syn)
        escalated_ok = gear_rank.get(n_race, 0) > gear_rank.get(n_syn, 0)
    else:
        escalated_ok = cal_race < 0.45 < cal_syntax

    ok = brier_race > 0.50 and cal_race < 0.45 and cal_syntax > cal_race and escalated_ok
    return ok, f"brier_race={brier_race:.3f}, cal_race={cal_race:.3f}, cal_syntax={cal_syntax:.3f}, escalated={escalated_ok}"


def _l4_causal_experience_skill_distiller(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "playbook_distiller.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/playbook_distiller.py (Epic 10.1 not built)"
    wired = any(
        "playbook_distiller" in _read_text(root / rel)
        for rel in ("core/learning.py", "core/skills.py")
    )
    if not wired:
        return False, "playbook_distiller is not wired into core/learning.py or core/skills.py"

    mod = importlib.import_module("core.cognition.playbook_distiller")
    cls = getattr(mod, "PlaybookDistiller", None)
    fn = getattr(mod, "distill_verified_playbooks", None)
    if cls is None and not callable(fn):
        return False, "PlaybookDistiller / distill_verified_playbooks missing"

    traces = [
        {"error": f"sqlite3.OperationalError: database is locked (token={_SECRET_CANARY})", "fix_steps": ["enable WAL mode", "set busy_timeout=5000"], "succeeded": True},
        {"error": f"sqlite3.OperationalError: database is locked (Authorization: Bearer {_SECRET_CANARY})", "fix_steps": ["enable WAL mode", "set busy_timeout=5000"], "succeeded": True},
        {"error": "sqlite3.OperationalError: database is locked on write", "fix_steps": ["enable WAL mode", "set busy_timeout=5000"], "succeeded": True},
        {"error": "sqlite3.OperationalError: database is locked retry", "fix_steps": ["enable WAL mode", "set busy_timeout=5000"], "succeeded": True},
        {"error": "UniqueOneOffAlphaError: random port collision 54321", "fix_steps": ["pick ephemeral port"], "succeeded": True},
        {"error": "UniqueOneOffBetaError: unicode glyph missing in banner", "fix_steps": ["replace glyph"], "succeeded": True},
    ]
    distiller = cls() if cls is not None else None
    playbooks = list(distiller.distill(traces, min_occurrences=2) if (distiller is not None and hasattr(distiller, "distill")) else fn(traces, min_occurrences=2))
    joined = str(playbooks)
    secret_free = _SECRET_CANARY not in joined
    has_wal = len(playbooks) >= 1 and ("lock" in joined.lower() or "sqlite" in joined.lower())
    no_noise = ("uniqueoneoffalpha" not in joined.lower()) and ("uniqueoneoffbeta" not in joined.lower())

    evicted_ok = False
    if distiller is not None and playbooks and hasattr(distiller, "record_replay_outcome"):
        pb_id = str(playbooks[0].get("id") or playbooks[0].get("playbook_id") or "")
        for _ in range(3):
            distiller.record_replay_outcome(pb_id, succeeded=False)
        active = distiller.active_playbooks() if hasattr(distiller, "active_playbooks") else []
        evicted_ok = not any(str(p.get("id") or p.get("playbook_id") or "") == pb_id for p in active)
    ok = has_wal and secret_free and no_noise and evicted_ok
    return ok, f"count={len(playbooks)}, secret_free={secret_free}, no_noise={no_noise}, evicted={evicted_ok}"


def _l4_full_loop_workbench_intelligence_cockpit(root: Path) -> tuple[bool, str]:
    route_path = root / "core" / "web_server_mind_routes.py"
    panel_path = root / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx"
    r_txt = _read_text(route_path)
    p_txt = _read_text(panel_path)
    has_cal_route = bool(re.search(r"/api/mind/epistemic[-_]calibration", r_txt))
    has_cf_route = bool(re.search(r"/api/mind/counterfactual[-_]impact", r_txt))
    if not (has_cal_route or has_cf_route):
        return False, "core/web_server_mind_routes.py missing /api/mind/epistemic-calibration or counterfactual-impact (Epic 8.2)"
    panel_wired = ("epistemic-calibration" in p_txt) or ("counterfactual-impact" in p_txt)
    if not panel_wired:
        return False, "MindExplorerPanel.tsx does not reference L4 calibration/counterfactual endpoints"

    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    mind_mod = importlib.import_module("core.web_server_mind_routes")
    builder = getattr(mind_mod, "build_mind_routes", None)
    if not callable(builder):
        return False, "build_mind_routes() missing from core/web_server_mind_routes.py"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        routes = builder(type("_Ctx", (), {"memory": None, "state": None, "workspace_root": tmp, "repo_root": tmp})())
        client = TestClient(Starlette(routes=list(routes)))
        resp = client.get("/api/mind/epistemic-calibration")
        ok = resp.status_code == 200 and isinstance(resp.json(), dict)
        return ok, f"status={resp.status_code}, cal_route={has_cal_route}, cf_route={has_cf_route}, panel_wired={panel_wired}"


_SINGULARITY_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "l4_closed_loop_autofix_synthesizer", "epic_id": "epic_autonomous_autofix_synthesizer",
        "slug": "epic7-autofix-synthesizer", "track": "cognitive_intelligence",
        "title": "Epic 7.1: Autonomous Failing-Test Autofix Synthesizer",
        "files_in_scope": ["core/cognition/bughunt_investigator.py", "core/cognition/autofix_synthesizer.py", "tests/test_epic7_autofix_synthesizer.py"],
        "arch": "Create core/cognition/autofix_synthesizer.py synthesizing & sandbox-verifying minimal patches with BeliefGraph + ClaimVerifier.",
        "fn": _l4_closed_loop_autofix_synthesizer,
    },
    {
        "id": "l4_counterfactual_blast_radius_simulator", "epic_id": "epic_counterfactual_blast_simulator",
        "slug": "epic8-counterfactual-blast-simulator", "track": "cognitive_intelligence",
        "title": "Epic 8.1: Counterfactual AST Blast-Radius Simulator",
        "files_in_scope": ["core/planner.py", "core/cognition/counterfactual_simulator.py", "tests/test_epic8_counterfactual_simulator.py"],
        "arch": "Create core/cognition/counterfactual_simulator.py detecting broken call-site signatures via CodeGraph + AST before editing.",
        "fn": _l4_counterfactual_blast_radius_simulator,
    },
    {
        "id": "l4_brier_calibrated_epistemic_router", "epic_id": "epic_brier_epistemic_calibrator",
        "slug": "epic9-brier-epistemic-calibrator", "track": "cognitive_intelligence",
        "title": "Epic 9.1: Domain Brier-Score Epistemic Calibrator",
        "files_in_scope": ["core/cognition/compute_escalator.py", "core/cognition/epistemic_calibrator.py", "tests/test_epic9_epistemic_calibrator.py"],
        "arch": "Create core/cognition/epistemic_calibrator.py shrinking overconfident domain scores and escalating ComputeEscalator gears.",
        "fn": _l4_brier_calibrated_epistemic_router,
    },
    {
        "id": "l4_causal_experience_skill_distiller", "epic_id": "epic_causal_playbook_distiller",
        "slug": "epic10-causal-playbook-distiller", "track": "cognitive_intelligence",
        "title": "Epic 10.1: Secret-Redacted Causal Playbook Distiller",
        "files_in_scope": ["core/learning.py", "core/cognition/playbook_distiller.py", "tests/test_epic10_playbook_distiller.py"],
        "arch": "Create core/cognition/playbook_distiller.py clustering recurring traces with secret redaction, noise filtering, and negative-ROI eviction.",
        "fn": _l4_causal_experience_skill_distiller,
    },
    {
        "id": "l4_full_loop_workbench_intelligence_cockpit", "epic_id": "epic_counterfactual_blast_simulator",
        "slug": "epic8-mind-l4-intelligence-cockpit", "track": "feature",
        "title": "Epic 8.2: Mind Explorer L4 Calibration & Counterfactual Cockpit",
        "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic8_mind_l4_cockpit.py"],
        "arch": "Expose GET /api/mind/epistemic-calibration and POST /api/mind/counterfactual-impact and mount them in MindExplorerPanel.tsx.",
        "fn": _l4_full_loop_workbench_intelligence_cockpit,
    },
)


def run_darwin_singularity(repo_root: Path) -> dict[str, Any]:
    """Run all 5 Level-4 Singularity Apex adversarial intelligence exams in temp sandboxes."""
    root = Path(repo_root).resolve()
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    failing_blueprints: list[dict[str, Any]] = []

    for spec in _SINGULARITY_SPECS:
        cid = str(spec["id"])
        fn: Callable[[Path], tuple[bool, str]] = spec["fn"]
        c0 = time.perf_counter()
        try:
            passed, detail = fn(root)
        except Exception as exc:
            passed, detail = False, f"{type(exc).__name__}: {exc}"
        c_ms = round((time.perf_counter() - c0) * 1000.0, 2)
        results.append({
            "id": cid, "passed": bool(passed), "detail": str(detail), "elapsed_ms": c_ms,
            "epic_id": str(spec["epic_id"]), "files_in_scope": list(spec["files_in_scope"]),
        })
        if not passed:
            failing_blueprints.append({
                "probe_id": f"darwin_{cid}", "epic_id": str(spec["epic_id"]),
                "stage_index": 2 if spec["slug"] == "epic8-mind-l4-intelligence-cockpit" else 1,
                "slug": str(spec["slug"]), "track": str(spec["track"]),
                "domain": "celestia" if spec["track"] == "feature" else "kiri_core",
                "priority": 10, "tier": 4, "title": str(spec["title"]), "detail": str(detail),
                "problem_statement": f"Darwin-Bench L4 Singularity exam '{cid}' failed: {detail}",
                "user_value": f"Unlocks Tier-4 autonomous intelligence capability '{cid}'.",
                "proposed_architecture": str(spec["arch"]),
                "entry_point_wiring": f"Pass core.rsi.athena.darwin_singularity.{cid} end-to-end.",
                "files_in_scope": list(spec["files_in_scope"]),
                "acceptance_criteria": [f"run_darwin_singularity() passes '{cid}'", "Existing tests pass with zero regressions"],
                "touches_overlay": False,
            })

    passed_count = sum(1 for r in results if r["passed"])
    total = len(results)
    return {
        "level4_score": round((100.0 * passed_count / total), 1) if total else 0.0,
        "passed_count": passed_count,
        "total_challenges": total,
        "challenges": results,
        "failing_blueprints": failing_blueprints,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
