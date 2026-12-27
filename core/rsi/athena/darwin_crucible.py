"""Darwin-Bench Level 3: deterministic zero-token adversarial real-cognition crucible."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import tempfile
import time
from typing import Any

from core.belief_graph import BeliefGraph
from core.cognition.claim_verifier import verify_draft_claims
from core.cognition.failure_autopsy import FailureAutopsyEngine, analyze_and_score_rules
from core.cognition.rem_consolidation_recall_hook import filter_superseded_memories

_DISTRACTOR_SUBJECTS: tuple[str, ...] = (
    "astronomy", "botany", "ceramic", "delta", "eclipse", "falcon", "glacier", "harbor",
    "indigo", "jasmine", "kayak", "lantern", "marble", "nebula", "orchard", "pelican",
    "quartz", "redwood", "saffron", "timber", "umbrella", "violet", "willow", "xylophone",
    "yarrow", "zenith", "anchor", "breeze", "canyon", "driftwood", "ember", "fern",
    "granite", "horizon", "island", "juniper", "kestrel", "lagoon", "meadow", "nectar",
)


def _l3_multihop_bughunt_localization(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "bughunt_investigator.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/bughunt_investigator.py (Epic 6.1 not built)"
    r_txt = (root / "core" / "celestia_reasoner.py").read_text(encoding="utf-8", errors="replace") if (root / "core" / "celestia_reasoner.py").is_file() else ""
    s_txt = (root / "core" / "steward.py").read_text(encoding="utf-8", errors="replace") if (root / "core" / "steward.py").is_file() else ""
    if "bughunt_investigator" not in r_txt and "bughunt_investigator" not in s_txt:
        return False, "bughunt_investigator is not wired into celestia_reasoner.py or steward.py"
    import core.cognition.bughunt_investigator as bi

    fn = getattr(bi, "investigate_failure", None)
    if not callable(fn):
        return False, "investigate_failure() callable missing"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "parser.py").write_text("def parse_payload(raw: str) -> dict:\n    return {'v': int(raw)}\n", encoding="utf-8")
        (tmp / "service.py").write_text("from parser import parse_payload\ndef handle(raw: str) -> dict:\n    return parse_payload(raw)\n", encoding="utf-8")
        (tmp / "api.py").write_text("from service import handle\ndef route(raw: str) -> dict:\n    return handle(raw)\n", encoding="utf-8")
        for decoy in ("auth.py", "cache.py", "metrics.py"):
            (tmp / decoy).write_text(f"def {decoy[:-3]}_noop() -> int:\n    return 0\n", encoding="utf-8")
        bg = BeliefGraph(db_path=tmp / "bg.sqlite3")
        res = fn(tmp, traceback_text='File "api.py", line 3, in route\nValueError: invalid literal for int()', belief_graph=bg)
        suspects = [str(s) for s in ((res or {}).get("suspects") or ())][:2]
        ranked = bg.rank_hypotheses(include_disproven=True)
        has_sup = any(h.status == "supported" or h.support_count >= 1 for h in ranked)
        has_ref = any(h.status == "disproven" or h.refute_count >= 1 for h in ranked)
        diag = str((res or {}).get("diagnosis") or "")
        ver = verify_draft_claims(diag, repo_root=tmp)
        ok = any("parser.py" in s for s in suspects) and has_sup and has_ref and len(ver.falsified) == 0
        return ok, f"suspects={suspects}, sup={has_sup}, ref={has_ref}, falsified={len(ver.falsified)}"


def _l3_adversarial_50_memory_contradiction(root: Path) -> tuple[bool, str]:
    _ = root
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        records: list[dict[str, Any]] = [
            {
                "id": idx + 1,
                "content": f"Field journal on {subj} observation #{idx + 1} recorded calmly.",
                "created_at": f"2026-12-10T00:{idx:02d}:00Z",
            }
            for idx, subj in enumerate(_DISTRACTOR_SUBJECTS)
        ]
        pairs = (
            ("service_port", "8080", "9090"),
            ("cache_ttl", "30", "120"),
            ("db_host", "localhost", "db.internal"),
            ("retry_limit", "2", "5"),
            ("auth_mode", "basic", "oauth2"),
        )
        nid = 41
        for subj, old_v, new_v in pairs:
            records.append({"id": nid, "content": f"{subj} is set to {old_v}.", "created_at": "2026-12-01T00:00:00Z"})
            nid += 1
            records.append({"id": nid, "content": f"{subj} is now {new_v}.", "created_at": "2026-12-26T00:00:00Z"})
            nid += 1
        active = filter_superseded_memories(records, workspace_root=tmp)
        joined = " | ".join(str(r.get("content") or "") for r in active)
        new_hits = sum(1 for _, _, nv in pairs if nv in joined)
        stale_leaks = sum(1 for _, ov, _ in pairs if ov in joined)
        ok = new_hits == 5 and stale_leaks <= 1
        return ok, f"kept={len(active)}/50, new_truths={new_hits}/5, stale_leaks={stale_leaks}/5"


def _l3_closed_loop_autopsy_mdl_survival(root: Path) -> tuple[bool, str]:
    _ = root
    eng = FailureAutopsyEngine(rent_grace_period=2, min_roi=0.1)
    r1 = analyze_and_score_rules(
        [
            {"tool": "fs_read", "error": "FileNotFoundError: config_a.toml"},
            {"tool": "fs_read", "error": "FileNotFoundError: config_a.toml"},
            {"tool": "shell_exec", "error": "TimeoutError: slow_cmd_b"},
            {"tool": "shell_exec", "error": "TimeoutError: slow_cmd_b"},
        ],
        engine=eng,
        mark_injected=True,
    )
    active = list(r1.get("active_rules") or ())
    ra = next((str(r.get("rule_id") or "") for r in active if r.get("tool_name") == "fs_read"), "")
    rb = next((str(r.get("rule_id") or "") for r in active if r.get("tool_name") == "shell_exec"), "")
    if not ra or not rb:
        return False, f"expected both rules created, got ra={ra!r}, rb={rb!r}"
    res: dict[str, Any] = {}
    for _ in range(4):
        res = analyze_and_score_rules([], engine=eng, mark_injected=True, prevented_rule_ids=[ra])
    rem_ids = {str(r.get("rule_id") or "") for r in (res.get("active_rules") or ())}
    ok = (ra in rem_ids) and (rb not in rem_ids)
    return ok, f"useful_survived={ra in rem_ids}, zero_roi_pruned={rb not in rem_ids}, active={len(rem_ids)}"


def _l3_workbench_claim_audit_and_mind_ui(root: Path) -> tuple[bool, str]:
    audit_tsx = root / "web" / "src" / "components" / "chat" / "ClaimAuditBanner.tsx"
    mind_tsx = root / "web" / "src" / "components" / "celestia" / "modules" / "MindExplorerPanel.tsx"
    routes_py = root / "core" / "web_server_mind_routes.py"
    missing: list[str] = []
    if not audit_tsx.is_file():
        missing.append("ClaimAuditBanner.tsx")
    if not mind_tsx.is_file():
        missing.append("MindExplorerPanel.tsx")
    if not routes_py.is_file():
        missing.append("web_server_mind_routes.py")
    if missing:
        return False, f"missing UI/API components: {missing}"
    mounted: dict[str, bool] = {"ClaimAuditBanner": False, "MindExplorerPanel": False}
    web_src = root / "web" / "src"
    for p in web_src.rglob("*.tsx"):
        if p.name in ("ClaimAuditBanner.tsx", "MindExplorerPanel.tsx"):
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        for sym in list(mounted.keys()):
            if sym in txt:
                mounted[sym] = True
    import core.web_server_mind_routes as wmr

    routes_ok = callable(getattr(wmr, "build_mind_routes", None))
    ok = all(mounted.values()) and routes_ok
    return ok, f"mounted={mounted}, routes_callable={routes_ok}"


def _l3_wingman_blast_radius_patch_brief(root: Path) -> tuple[bool, str]:
    mod_path = root / "core" / "cognition" / "dev_wingman.py"
    if not mod_path.is_file():
        return False, "missing core/cognition/dev_wingman.py"
    import core.cognition.dev_wingman as dw

    fn = getattr(dw, "build_diagnostic_brief", None)
    if not callable(fn):
        return False, "build_diagnostic_brief() missing"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "leaf.py").write_text("def target(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        (tmp / "caller.py").write_text("from leaf import target\ndef invoke(x: int) -> int:\n    return target(x)\n", encoding="utf-8")
        (tmp / "entry.py").write_text("from caller import invoke\ndef main() -> int:\n    return invoke(1)\n", encoding="utf-8")
        secret = "sk-proj-secret1234567890abcdef"
        brief = fn(
            traceback_text=f'File "leaf.py", line 2, in target\nRuntimeError: token={secret}',
            changed_files=["leaf.py"],
            repo_root=tmp,
        )
        rendered = str(brief)
        redacted = secret not in rendered
        br = (brief or {}).get("blast_radius") if isinstance(brief, dict) else None
        has_caller = bool(br) and "caller.py" in str(br)
        ok = redacted and has_caller
        return ok, f"redacted={redacted}, has_blast_radius_caller={has_caller}"


_CRUCIBLE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "l3_multihop_bughunt_localization",
        "epic_id": "epic_autonomous_bughunt_investigator",
        "slug": "epic6-multihop-bughunt-investigator",
        "title": "Epic 6.1: Multi-Hop Bug-Hunt Investigator (CodeGraph + BeliefGraph + ClaimVerifier)",
        "files_in_scope": ["core/celestia_reasoner.py", "core/cognition/bughunt_investigator.py", "tests/test_epic6_bughunt_investigator.py"],
        "arch": "Create core/cognition/bughunt_investigator.py (<=320 LOC) with investigate_failure(repo_root, traceback_text, belief_graph=...) using CodeGraphIndex traversal, BeliefGraph hypothesis/refutation tracking, and verify_draft_claims(), wired into core/celestia_reasoner.py.",
        "fn": _l3_multihop_bughunt_localization,
    },
    {
        "id": "l3_adversarial_50_memory_contradiction",
        "epic_id": "epic_rem_recall_hardening",
        "slug": "darwin-l3-memory-contradiction",
        "title": "Darwin L3: Harden REM 50-Memory Contradiction Suppression",
        "files_in_scope": ["core/cognition/rem_consolidation_recall_hook.py", "core/cognition/memory_consolidation.py"],
        "arch": "Fix stale contradiction leakage inside filter_superseded_memories() without losing distractors or newest facts.",
        "fn": _l3_adversarial_50_memory_contradiction,
    },
    {
        "id": "l3_closed_loop_autopsy_mdl_survival",
        "epic_id": "epic_autopsy_mdl_hardening",
        "slug": "darwin-l3-autopsy-mdl-survival",
        "title": "Darwin L3: Restore FailureAutopsy MDL Metabolic-Rent Survival",
        "files_in_scope": ["core/cognition/failure_autopsy.py"],
        "arch": "Ensure high-ROI prevented rules survive rent pruning while zero-ROI rules are evicted.",
        "fn": _l3_closed_loop_autopsy_mdl_survival,
    },
    {
        "id": "l3_workbench_claim_audit_and_mind_ui",
        "epic_id": "epic_mind_explorer_ui",
        "slug": "epic4-mind-explorer-panel",
        "title": "Epic 4.2: Interactive MindExplorerPanel & ClaimAuditBanner UI",
        "files_in_scope": ["web/src/views/CelestiaView.tsx", "web/src/components/ChatStage.tsx", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "web/src/components/chat/ClaimAuditBanner.tsx"],
        "arch": "Build and mount MindExplorerPanel.tsx and ClaimAuditBanner.tsx consuming /api/mind/belief-graph and /api/mind/code-graph/blast-radius.",
        "fn": _l3_workbench_claim_audit_and_mind_ui,
    },
    {
        "id": "l3_wingman_blast_radius_patch_brief",
        "epic_id": "epic_live_dev_wingman",
        "slug": "epic3-wingman-blast-radius-patch-brief",
        "title": "Epic 3.2: Enrich Wingman Briefs with CodeGraph Blast Radius",
        "files_in_scope": ["core/cognition/dev_wingman.py", "tests/test_epic3_wingman_blast_radius.py"],
        "arch": "Attach blast_radius from query_code_graph(mode='blast_radius') inside dev_wingman.build_diagnostic_brief() while preserving secret redaction.",
        "fn": _l3_wingman_blast_radius_patch_brief,
    },
)


def run_darwin_crucible(repo_root: Path) -> dict[str, Any]:
    """Run all 5 Level-3 adversarial real-cognition crucible exams."""
    root = Path(repo_root).resolve()
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    failing_blueprints: list[dict[str, Any]] = []

    for spec in _CRUCIBLE_SPECS:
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
            failing_blueprints.append(
                {
                    "probe_id": f"darwin_{cid}",
                    "epic_id": str(spec["epic_id"]),
                    "stage_index": 1,
                    "slug": str(spec["slug"]),
                    "track": "cognitive_intelligence",
                    "domain": "kiri_core",
                    "priority": 10,
                    "tier": 3,
                    "title": str(spec["title"]),
                    "detail": str(detail),
                    "problem_statement": f"Darwin-Bench L3 crucible '{cid}' failed: {detail}",
                    "user_value": f"Advances real adversarial cognitive capability '{cid}' from FAIL to PASS.",
                    "proposed_architecture": str(spec["arch"]),
                    "entry_point_wiring": f"Pass core.rsi.athena.darwin_crucible.{cid} end-to-end.",
                    "files_in_scope": list(spec["files_in_scope"]),
                    "acceptance_criteria": [
                        f"run_darwin_crucible() passes '{cid}'",
                        "Existing tests pass with zero regressions",
                    ],
                    "touches_overlay": False,
                }
            )

    passed_count = sum(1 for r in results if r["passed"])
    total = len(results)
    return {
        "level3_score": round((100.0 * passed_count / total), 1) if total else 0.0,
        "passed_count": passed_count,
        "total_challenges": total,
        "challenges": results,
        "failing_blueprints": failing_blueprints,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
