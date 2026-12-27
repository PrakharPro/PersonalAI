"""Darwin-Bench v2 Level-2 live system integration capability ladder (fail-first upward gradient)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from core.tools.registry import ToolRegistry, ToolSpec, ToolTier

_TOOLSPEC_NAME_RE = re.compile(r'ToolSpec\([\s\S]{0,120}?name\s*=\s*["\']([a-zA-Z0-9_:-]+)["\']')
_V11_META_TOOLS: frozenset[str] = frozenset(
    {
        "heavenly_tribunal",
        "sovereign_audit",
        "shade_invoke",
        "shade_meeting",
        "shade_consult",
        "shade_handoff",
        "celestia_blackboard",
        "sovereign_audience",
        "sovereign_decree",
        "parliament_ledger",
        "political_calculus",
        "propose_parliament_bill",
        "vote_parliament_bill",
        "throne_stamp_bill",
        "file_throne_complaint",
        "adjudicate_throne_complaint",
        "propose_crown_charter",
        "override_throne_veto",
        "throne_counter_maneuver",
        "tool_expand",
    }
)


def _l2_brain_tool_pack_exposure(root: Path) -> tuple[bool, str]:
    _ = root
    from core.token_optimizer import TokenOptimizer

    reg = ToolRegistry()
    for name in ("code_graph", "lab_bench", "venv_introspect", "fs_read"):
        reg.register(
            ToolSpec(
                name=name,
                description=f"Probe spec for {name}",
                parameters={"type": "object", "properties": {}},
                tier=ToolTier.READ_ONLY,
                handler=lambda _a, _c: {"ok": True},
            )
        )
    opt = TokenOptimizer()
    tools, _meta = opt.select_scoped_tools(
        "analyze code call graph and introspect venv",
        reg,
        needs_tools=True,
    )
    exposed = {str((t.get("function") or {}).get("name") or "") for t in tools}
    needed = {"code_graph", "lab_bench", "venv_introspect"}
    missing = sorted(needed - exposed)
    return not missing, f"exposed={sorted(needed & exposed)}, missing={missing}"


def _l2_shade_authority_coverage(root: Path) -> tuple[bool, str]:
    from core.shades import AUTHORITY_TOOL_MAP

    mapped = {t for tools in AUTHORITY_TOOL_MAP.values() for t in tools}
    found: set[str] = set()
    for sub in ("core", "plugins"):
        base = root / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in _TOOLSPEC_NAME_RE.findall(txt):
                found.add(m)
    missing = sorted((found - _V11_META_TOOLS) - mapped)
    return not missing, f"total_specs={len(found)}, unmapped={missing[:8]}"


def _l2_brain_verify_before_speak(root: Path) -> tuple[bool, str]:
    guard_path = root / "core" / "cognition" / "brain_claim_guard.py"
    brain_path = root / "core" / "brain.py"
    if not guard_path.is_file():
        return False, "missing core/cognition/brain_claim_guard.py (Epic 1.1 not built)"
    brain_txt = brain_path.read_text(encoding="utf-8", errors="replace") if brain_path.is_file() else ""
    if "brain_claim_guard" not in brain_txt:
        return False, "core/brain.py does not wire brain_claim_guard into HybridBrain.respond()"
    from core.brain import HybridBrain

    brain = HybridBrain({"enabled": True, "primary_provider": "gemini", "privacy_mode": False})
    brain._gemini_api_key = "test-stub-key"

    async def _fake_cloud(*_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
        return (
            "gemini",
            "stub-model",
            "Check `ghost_missing_file_xyz.py::ghost_fn` for details.",
            "",
            "",
            10,
            5,
            0,
        )

    brain._call_cloud_full = _fake_cloud  # type: ignore[method-assign]
    with tempfile.TemporaryDirectory() as td:
        brain._belief_db_path = Path(td) / "probe_belief_graph.sqlite3"  # type: ignore[attr-defined]
        resp = asyncio.run(brain.respond("Where is ghost_fn implemented?"))
    bubble = str(getattr(resp, "bubble", "") or "")
    flagged = any(tok in bubble.lower() for tok in ("unverified", "falsified", "not found", "missing"))
    return flagged, f"flagged={flagged}, bubble_preview={bubble[:90]!r}"


def _l2_planner_parallel_fanout(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "plan_fanout_executor.py"
    planner_path = root / "core" / "planner.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/plan_fanout_executor.py (Epic 2.1 not built)"
    planner_txt = planner_path.read_text(encoding="utf-8", errors="replace") if planner_path.is_file() else ""
    if "plan_fanout_executor" not in planner_txt:
        return False, "core/planner.py does not wire plan_fanout_executor"
    import core.cognition.plan_fanout_executor as pfe

    fn = getattr(pfe, "execute_independent_wave", None)
    if not callable(fn):
        return False, "execute_independent_wave() callable missing"
    steps = [
        {"id": "s1", "depends_on": []},
        {"id": "s2", "depends_on": []},
        {"id": "s3", "depends_on": []},
    ]

    async def _run_step(step: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {"id": step["id"], "ok": True}

    res = asyncio.run(fn(steps, _run_step))
    ok = isinstance(res, dict) and len(res.get("results") or ()) == 3
    return ok, f"results={len((res or {}).get('results') or ()) if isinstance(res, dict) else 'invalid'}"


def _l2_dev_wingman_end_to_end(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "dev_wingman.py"
    steward_path = root / "core" / "steward.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/dev_wingman.py (Epic 3.1 not built)"
    steward_txt = steward_path.read_text(encoding="utf-8", errors="replace") if steward_path.is_file() else ""
    if "dev_wingman" not in steward_txt:
        return False, "core/steward.py does not wire dev_wingman"
    import core.cognition.dev_wingman as dw

    fn = getattr(dw, "build_diagnostic_brief", None)
    if not callable(fn):
        return False, "build_diagnostic_brief() callable missing"
    secret = "sk-proj-test1234567890abcdef1234"
    brief = fn(
        traceback_text=f"Traceback: RuntimeError token={secret}",
        changed_files=["core/brain.py"],
        repo_root=root,
    )
    rendered = str(brief)
    ok = bool(brief) and secret not in rendered
    return ok, f"redacted={secret not in rendered}, has_brief={bool(brief)}"


def _l2_belief_graph_live_chat_rows(root: Path) -> tuple[bool, str]:
    guard_path = root / "core" / "cognition" / "brain_claim_guard.py"
    if not guard_path.is_file():
        return False, "missing core/cognition/brain_claim_guard.py (Epic 1.2 prerequisite)"
    src = guard_path.read_text(encoding="utf-8", errors="replace")
    if "record_evidence" not in src or "BeliefGraph" not in src:
        return False, "brain_claim_guard.py does not yet record evidence into BeliefGraph (Epic 1.2)"
    return True, "brain_claim_guard.py wires BeliefGraph.record_evidence()"


def _l2_mind_explorer_api_routes(root: Path) -> tuple[bool, str]:
    routes_path = root / "core" / "web_server_mind_routes.py"
    ws_path = root / "core" / "web_server.py"
    if not routes_path.is_file():
        return False, "missing core/web_server_mind_routes.py (Epic 4.1 not built)"
    r_txt = routes_path.read_text(encoding="utf-8", errors="replace")
    ws_txt = ws_path.read_text(encoding="utf-8", errors="replace") if ws_path.is_file() else ""
    wired = "web_server_mind_routes" in ws_txt
    has_bg = "/api/mind/belief-graph" in r_txt
    has_cg = "/api/mind/code-graph/blast-radius" in r_txt
    ok = wired and has_bg and has_cg
    return ok, f"wired={wired}, belief_route={has_bg}, code_graph_route={has_cg}"


_LADDER_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "l2_brain_tool_pack_exposure",
        "epic_id": "epic_tool_activation",
        "slug": "darwin-l2-brain-tool-pack",
        "title": "Darwin L2: Expose New Intelligence Tools in HybridBrain CORE_ENGINEERING_PACK",
        "files_in_scope": ["core/token_optimizer.py", "tests/test_prometheus_epics_and_ladder.py"],
        "arch": "Include code_graph, lab_bench, and venv_introspect in CORE_ENGINEERING_PACK in core/token_optimizer.py.",
        "fn": _l2_brain_tool_pack_exposure,
    },
    {
        "id": "l2_shade_authority_coverage",
        "epic_id": "epic_tool_activation",
        "slug": "darwin-l2-shade-authority-coverage",
        "title": "Darwin L2: Map All Production ToolSpecs into Shade AUTHORITY_TOOL_MAP",
        "files_in_scope": ["core/shades.py", "tests/test_v11_shades_and_tokens.py"],
        "arch": "Register any unmapped ToolSpecs in core/shades.py AUTHORITY_TOOL_MAP.",
        "fn": _l2_shade_authority_coverage,
    },
    {
        "id": "l2_brain_verify_before_speak",
        "epic_id": "epic_live_verify_before_speak",
        "slug": "epic1-brain-verify-before-speak",
        "title": "Epic 1.1: Live Verify-Before-Speak Guard in HybridBrain",
        "files_in_scope": [
            "core/brain.py",
            "core/cognition/brain_claim_guard.py",
            "tests/test_epic1_brain_claim_guard.py",
        ],
        "arch": "Create core/cognition/brain_claim_guard.py (<=280 LOC) calling claim_verifier.verify_draft_claims(...) and wire a thin hook in HybridBrain.respond() that flags/annotates falsified citations.",
        "fn": _l2_brain_verify_before_speak,
    },
    {
        "id": "l2_planner_parallel_fanout",
        "epic_id": "epic_planner_parallel_fanout",
        "slug": "epic2-planner-subagent-fanout",
        "title": "Epic 2.1: Parallel Plan Step Fan-Out Executor",
        "files_in_scope": [
            "core/planner.py",
            "core/subagents.py",
            "core/cognition/plan_fanout_executor.py",
            "tests/test_epic2_plan_fanout.py",
        ],
        "arch": "Create core/cognition/plan_fanout_executor.py (<=280 LOC) implementing async execute_independent_wave(steps, runner) and wire into core/planner.py.",
        "fn": _l2_planner_parallel_fanout,
    },
    {
        "id": "l2_dev_wingman_end_to_end",
        "epic_id": "epic_live_dev_wingman",
        "slug": "epic3-dev-wingman-detector",
        "title": "Epic 3.1: Unified Secret-Redacted DevWingmanDetector",
        "files_in_scope": ["core/steward.py", "core/cognition/dev_wingman.py", "tests/test_epic3_dev_wingman.py"],
        "arch": "Create core/cognition/dev_wingman.py (<=300 LOC) implementing redacted build_diagnostic_brief(...) fusing tracebacks, git churn, and clipboard clues, wired into core/steward.py.",
        "fn": _l2_dev_wingman_end_to_end,
    },
    {
        "id": "l2_belief_graph_live_chat_rows",
        "epic_id": "epic_live_verify_before_speak",
        "slug": "epic1-belief-graph-chat-telemetry",
        "title": "Epic 1.2: Persist Live Chat Verifications to BeliefGraph",
        "files_in_scope": ["core/cognition/brain_claim_guard.py", "core/belief_graph.py", "tests/test_epic1_belief_telemetry.py"],
        "arch": "Extend core/cognition/brain_claim_guard.py to persist support/refute evidence via BeliefGraph.record_evidence(...).",
        "fn": _l2_belief_graph_live_chat_rows,
    },
    {
        "id": "l2_mind_explorer_api_routes",
        "epic_id": "epic_mind_explorer_ui",
        "slug": "epic4-mind-explorer-api",
        "title": "Epic 4.1: Read-Only Mind & Blast-Radius API Routes",
        "files_in_scope": ["core/web_server.py", "core/web_server_mind_routes.py", "tests/test_epic4_mind_routes.py"],
        "arch": "Create core/web_server_mind_routes.py exposing GET /api/mind/belief-graph and /api/mind/code-graph/blast-radius, wired into core/web_server.py.",
        "fn": _l2_mind_explorer_api_routes,
    },
)


def run_darwin_ladder(repo_root: Path) -> dict[str, Any]:
    """Run all 5 Level-2 live system integration challenges driving Kiri's Gen-2 evolution."""
    root = Path(repo_root).resolve()
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    failing_blueprints: list[dict[str, Any]] = []

    for spec in _LADDER_SPECS:
        cid = str(spec["id"])
        fn: Callable[[Path], tuple[bool, str]] = spec["fn"]
        c0 = time.perf_counter()
        try:
            passed, detail = fn(root)
        except Exception as exc:
            passed, detail = False, f"{type(exc).__name__}: {exc}"
        c_ms = round((time.perf_counter() - c0) * 1000.0, 2)
        results.append(
            {
                "id": cid,
                "passed": bool(passed),
                "detail": str(detail),
                "elapsed_ms": c_ms,
                "epic_id": str(spec["epic_id"]),
                "files_in_scope": list(spec["files_in_scope"]),
            }
        )
        if not passed:
            if cid == "l2_belief_graph_live_chat_rows" and not (root / "core" / "cognition" / "brain_claim_guard.py").is_file():
                continue
            files = list(spec["files_in_scope"])
            failing_blueprints.append(
                {
                    "probe_id": f"darwin_{cid}",
                    "epic_id": str(spec["epic_id"]),
                    "stage_index": 1,
                    "slug": str(spec["slug"]),
                    "track": "cognitive_intelligence",
                    "domain": "kiri_core",
                    "priority": 10,
                    "tier": 2,
                    "title": str(spec["title"]),
                    "detail": str(detail),
                    "problem_statement": f"Darwin-Bench L2 challenge '{cid}' failed: {detail}",
                    "user_value": f"Unlocks live end-to-end capability '{cid}' felt directly in Kiri.",
                    "proposed_architecture": str(spec["arch"]),
                    "entry_point_wiring": f"Wire and pass core.rsi.athena.darwin_ladder.{cid} end-to-end.",
                    "files_in_scope": files,
                    "acceptance_criteria": [
                        f"run_darwin_ladder() passes '{cid}'",
                        "Existing tests pass with zero regressions",
                    ],
                    "touches_overlay": False,
                }
            )

    passed_count = sum(1 for r in results if r["passed"])
    total = len(results)
    return {
        "level2_score": round((100.0 * passed_count / total), 1) if total else 0.0,
        "passed_count": passed_count,
        "total_challenges": total,
        "challenges": results,
        "failing_blueprints": failing_blueprints,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
