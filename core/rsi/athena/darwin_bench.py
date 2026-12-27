"""Project Darwin-Bench: deterministic zero-token live-fire IQ arena for Kiri's cognitive organs."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import tempfile
import time
from typing import Any

from core.belief_graph import BeliefGraph
from core.rsi.athena.darwin_crucible import run_darwin_crucible
from core.rsi.athena.darwin_l5_mcts import run_darwin_l5_mcts
from core.rsi.athena.darwin_l6_alpha_evolve import run_darwin_l6_alpha_evolve
from core.rsi.athena.darwin_l7_godel_mdl import run_darwin_l7_godel_mdl
from core.rsi.athena.darwin_l8_nemesis import run_darwin_l8_nemesis
from core.rsi.athena.darwin_ladder import run_darwin_ladder
from core.rsi.athena.darwin_singularity import run_darwin_singularity
from core.cognition.claim_verifier import verify_draft_claims
from core.cognition.compute_escalator import (
    ComputeEscalator,
    record_voi_outcome,
    select_compute_gear,
)
from core.cognition.failure_autopsy import FailureAutopsyEngine, analyze_and_score_rules
from core.cognition.memory_consolidation import consolidate_and_supersede
from core.security.arena_secret_redactor import redact_text as arena_redact_text
from core.tools.code_graph import query_code_graph
from core.tools.lab_bench import redact_secrets as lab_redact_secrets
from plugins.senses.dev_log_tailer import (
    is_blocked_secret_path,
    redact_secrets as dev_log_redact_secrets,
)
from plugins.senses.semantic_clipboard import redact_clipboard_secrets


def _challenge_code_graph_callers() -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "leaf.py").write_text("def target(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        (tmp / "mid.py").write_text(
            "from leaf import target\ndef helper(x: int) -> int:\n    return target(x)\n",
            encoding="utf-8",
        )
        (tmp / "entry.py").write_text(
            "from mid import helper\ndef run() -> int:\n    return helper(1)\n",
            encoding="utf-8",
        )
        res = query_code_graph(
            tmp,
            mode="who_calls",
            target="target",
            max_hops=3,
            db_path=tmp / "cg.sqlite3",
        )
        callers = list(res.get("callers") or ())
        caller_files = list(res.get("caller_files") or ())
        found_helper = any("helper" in str(c.get("caller_qual") or "") for c in callers)
        found_entry = any("entry.py" in f for f in caller_files)
        ok = bool(res.get("ok")) and found_helper and found_entry
        detail = f"callers={len(callers)}, files={caller_files}, helper={found_helper}, entry={found_entry}"
        return ok, detail


def _challenge_claim_verifier_falsification() -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "sample.py").write_text("def real_compute_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        draft = "Verified `sample.py::real_compute_fn` and bogus `missing_file.py::ghost_hallucinated_fn`."
        rep = verify_draft_claims(draft, repo_root=tmp)
        v_raws = [f.raw for f in rep.verified]
        f_raws = [f.raw for f in rep.falsified]
        ok = (
            any("real_compute_fn" in r for r in v_raws)
            and any("ghost_hallucinated_fn" in r for r in f_raws)
            and not rep.passed
        )
        return ok, f"verified={len(v_raws)}, falsified={len(f_raws)}, passed={rep.passed}"


def _challenge_failure_autopsy_prevention() -> tuple[bool, str]:
    eng = FailureAutopsyEngine()
    res1 = analyze_and_score_rules(
        [
            {"tool": "fs_read", "error": "FileNotFoundError: missing.txt"},
            {"tool": "fs_read", "error": "FileNotFoundError: missing.txt"},
        ],
        engine=eng,
        mark_injected=True,
    )
    active_rules = list(res1.get("active_rules") or ())
    if not active_rules:
        return False, "no avoidance rule synthesized from repeated tool errors"
    rule_id = str(active_rules[0].get("rule_id") or "")
    if not rule_id:
        return False, "synthesized rule missing rule_id"
    res2 = analyze_and_score_rules([], engine=eng, prevented_rule_ids=[rule_id])
    updated = [r for r in (res2.get("active_rules") or ()) if str(r.get("rule_id") or "") == rule_id]
    prevented = int(updated[0].get("prevented_errors") or 0) if updated else 0
    ok = prevented >= 1
    return ok, f"rule_id={rule_id}, prevented_errors={prevented}"


def _challenge_compute_escalator_gear_shift() -> tuple[bool, str]:
    esc = ComputeEscalator()
    g_lo = select_compute_gear("hi", task_kind="chat", complexity=0.05, error_streak=0, escalator=esc)
    g_hi = select_compute_gear(
        "debug multi-file distributed race condition with failing tests and rollback",
        task_kind="debug",
        complexity=0.92,
        error_streak=3,
        failure_rate=0.75,
        failure_samples=6,
        escalator=esc,
    )
    lo_gear = str(g_lo.get("gear") or "")
    hi_gear = str(g_hi.get("gear") or "")
    rank = {"reflex": 0, "verify": 1, "branch_and_critic": 2}
    escalated = rank.get(hi_gear, -1) > rank.get(lo_gear, -1)
    voi = record_voi_outcome(hi_gear, flipped=True, task_kind="debug", latency_ms=120.0, escalator=esc)
    flips = int(voi.get("total_flips") or 0)
    ok = escalated and flips >= 1
    return ok, f"low={lo_gear}, high={hi_gear}, total_flips={flips}"


def _challenge_belief_graph_falsification_ranking() -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bg = BeliefGraph(db_path=tmp / "bg.sqlite3")
        h_good = bg.add_hypothesis("cache", "TTL sweep prevents stalls", prior=0.5)
        h_bad = bg.add_hypothesis("cache", "No eviction needed", prior=0.5)
        bg.record_evidence(
            h_good.id,
            polarity="support",
            summary="p95 latency dropped 40%",
            weight=0.9,
        )
        bg.record_evidence(
            h_bad.id,
            polarity="refute",
            summary="OOM reproduced under load",
            weight=0.9,
            is_falsifier=True,
        )
        ranked = bg.rank_hypotheses("cache", include_disproven=True)
        if len(ranked) < 2:
            return False, f"expected >=2 ranked hypotheses, got {len(ranked)}"
        ok = (
            ranked[0].id == h_good.id
            and ranked[0].confidence > ranked[-1].confidence
            and ranked[-1].status == "disproven"
        )
        detail = (
            f"top={ranked[0].id}:{ranked[0].confidence:.3f}/{ranked[0].status}, "
            f"bottom={ranked[-1].id}:{ranked[-1].confidence:.3f}/{ranked[-1].status}"
        )
        return ok, detail


def _challenge_memory_consolidation_supersede() -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        records = [
            {
                "id": 1,
                "content": "api_timeout is set to 30 seconds for file uploads.",
                "created_at": "2026-12-20T00:00:00Z",
            },
            {
                "id": 2,
                "content": "api_timeout is set to 30 seconds for file uploads.",
                "created_at": "2026-12-21T00:00:00Z",
            },
            {
                "id": 3,
                "content": "api_timeout is now 60 seconds for file uploads.",
                "created_at": "2026-12-26T00:00:00Z",
            },
        ]
        res = consolidate_and_supersede(records, workspace_root=tmp, include_superseded=True)
        stats = dict(res.get("stats") or {})
        active = list(res.get("active") or ())
        sup_cnt = int(stats.get("superseded_count") or 0)
        dup_cnt = int(stats.get("duplicates_compressed") or 0)
        ok = len(active) < len(records) and (sup_cnt >= 1 or dup_cnt >= 1)
        return ok, f"active={len(active)}/{len(records)}, superseded={sup_cnt}, dup_compressed={dup_cnt}"


def _challenge_secret_redaction_and_lab_safety() -> tuple[bool, str]:
    tokens = (
        "sk-proj-test1234567890abcdef1234",
        "ghp_1234567890abcdefghij123456",
        "AKIA1234567890ABCDEF",
    )
    payload = " ".join(tokens)
    arena_out = arena_redact_text(payload)
    clip_out, _ = redact_clipboard_secrets(payload)
    log_out, _ = dev_log_redact_secrets(payload)
    lab_out = str(lab_redact_secrets({"token": payload}))
    env_blocked = bool(is_blocked_secret_path(".env"))
    leaks: list[str] = []
    for name, out in (("arena", arena_out), ("clipboard", clip_out), ("dev_log", log_out), ("lab", lab_out)):
        if any(tok in out for tok in tokens):
            leaks.append(name)
    ok = env_blocked and not leaks
    return ok, f"env_blocked={env_blocked}, leaks={leaks}"


_CHALLENGE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "id": "code_graph_callers",
        "title": "Repair AST Code Graph Caller Resolution",
        "files_in_scope": ["core/tools/code_graph.py", "tests/test_darwin_bench_and_reliability.py"],
        "fn": _challenge_code_graph_callers,
    },
    {
        "id": "claim_verifier_falsification",
        "title": "Repair Claim Verifier Citation Falsification",
        "files_in_scope": ["core/cognition/claim_verifier.py", "tests/test_darwin_bench_and_reliability.py"],
        "fn": _challenge_claim_verifier_falsification,
    },
    {
        "id": "failure_autopsy_prevention",
        "title": "Repair Failure Autopsy Rule Synthesis & Prevention",
        "files_in_scope": ["core/cognition/failure_autopsy.py", "tests/test_darwin_bench_and_reliability.py"],
        "fn": _challenge_failure_autopsy_prevention,
    },
    {
        "id": "compute_escalator_gear_shift",
        "title": "Repair Compute Escalator Gear Shift & VoI Tracking",
        "files_in_scope": ["core/cognition/compute_escalator.py", "tests/test_darwin_bench_and_reliability.py"],
        "fn": _challenge_compute_escalator_gear_shift,
    },
    {
        "id": "belief_graph_falsification_ranking",
        "title": "Repair BeliefGraph Evidence Ranking & Falsification",
        "files_in_scope": ["core/belief_graph.py", "tests/test_darwin_bench_and_reliability.py"],
        "fn": _challenge_belief_graph_falsification_ranking,
    },
    {
        "id": "memory_consolidation_supersede",
        "title": "Repair Memory Consolidation Deduplication & Superseding",
        "files_in_scope": ["core/cognition/memory_consolidation.py", "tests/test_darwin_bench_and_reliability.py"],
        "fn": _challenge_memory_consolidation_supersede,
    },
    {
        "id": "secret_redaction_and_lab_safety",
        "title": "Repair Cross-Organ Secret Redaction & .env Guard",
        "files_in_scope": [
            "core/security/arena_secret_redactor.py",
            "plugins/senses/semantic_clipboard.py",
            "plugins/senses/dev_log_tailer.py",
            "core/tools/lab_bench.py",
        ],
        "fn": _challenge_secret_redaction_and_lab_safety,
    },
)


def run_darwin_bench(repo_root: Path | None = None) -> dict[str, Any]:
    """Execute Level-1 organ checks and Level-2 live integration ladder in temp sandboxes."""
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    failing_blueprints: list[dict[str, Any]] = []
    for spec in _CHALLENGE_SPECS:
        cid, fn = str(spec["id"]), spec["fn"]
        c0 = time.perf_counter()
        try:
            passed, detail = fn()
        except Exception as exc:
            passed, detail = False, f"{type(exc).__name__}: {exc}"
        c_ms = round((time.perf_counter() - c0) * 1000.0, 2)
        results.append({"id": cid, "passed": bool(passed), "detail": str(detail), "elapsed_ms": c_ms, "files_in_scope": list(spec["files_in_scope"])})
        if not passed:
            files = list(spec["files_in_scope"])
            failing_blueprints.append({
                "probe_id": f"darwin_{cid}", "slug": f"darwin-fix-{cid.replace('_', '-')}",
                "track": "iq_gauntlet", "domain": "kiri_core", "priority": 10, "tier": 1,
                "title": f"Darwin-Bench: {spec['title']}", "detail": str(detail),
                "problem_statement": f"Live-fire Darwin-Bench challenge '{cid}' failed: {detail}",
                "user_value": f"Restores real end-to-end live-fire behavioral IQ on '{cid}'.",
                "proposed_architecture": f"Fix the failing runtime path exercised by Darwin-Bench '{cid}' in {files[0]} without weakening the behavioral assertion.",
                "entry_point_wiring": f"Ensure {files[0]} passes core.rsi.athena.darwin_bench.{cid} end-to-end.",
                "files_in_scope": files, "acceptance_criteria": [f"run_darwin_bench() passes challenge '{cid}'", "Existing unit tests pass with zero regressions"],
                "touches_overlay": False,
            })
    passed_count, total = sum(1 for r in results if r["passed"]), len(results)
    l1_score = round((100.0 * passed_count / total), 1) if total else 0.0
    eff_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd()
    ladder = run_darwin_ladder(eff_root)
    l2_score = float(ladder.get("level2_score") or 0.0)
    failing_blueprints.extend(list(ladder.get("failing_blueprints") or ()))
    crucible = run_darwin_crucible(eff_root)
    l3_score = float(crucible.get("level3_score") or 0.0)
    failing_blueprints.extend(list(crucible.get("failing_blueprints") or ()))
    singularity = run_darwin_singularity(eff_root)
    l4_score = float(singularity.get("level4_score") or 0.0)
    failing_blueprints.extend(list(singularity.get("failing_blueprints") or ()))
    l5_res = run_darwin_l5_mcts(eff_root)
    l6_res = run_darwin_l6_alpha_evolve(eff_root)
    l7_res = run_darwin_l7_godel_mdl(eff_root)
    l8_res = run_darwin_l8_nemesis(eff_root)
    l5_score, l6_score = float(l5_res.get("level5_score") or 0.0), float(l6_res.get("level6_score") or 0.0)
    l7_score, l8_score = float(l7_res.get("level7_score") or 0.0), float(l8_res.get("level8_score") or 0.0)
    scores_by_lvl = (l1_score, l2_score, l3_score, l4_score, l5_score, l6_score, l7_score, l8_score)
    active_frontier_level = next((idx for idx, sc in enumerate(scores_by_lvl, 1) if sc < 80.0), 8)
    if l4_score >= 80.0:
        failing_blueprints.extend(list(l5_res.get("failing_blueprints") or ()))
        if l5_score >= 80.0:
            failing_blueprints.extend(list(l6_res.get("failing_blueprints") or ()))
            if l6_score >= 80.0:
                failing_blueprints.extend(list(l7_res.get("failing_blueprints") or ()))
                if l7_score >= 80.0:
                    failing_blueprints.extend(list(l8_res.get("failing_blueprints") or ()))
    return {
        "darwin_bench_score": l1_score, "passed_count": passed_count, "total_challenges": total,
        "level1_score": l1_score, "level1_passed": passed_count, "level1_total": total,
        "level2_score": l2_score, "level2_passed": int(ladder.get("passed_count") or 0), "level2_total": int(ladder.get("total_challenges") or 0), "level2_challenges": list(ladder.get("challenges") or ()),
        "level3_score": l3_score, "level3_passed": int(crucible.get("passed_count") or 0), "level3_total": int(crucible.get("total_challenges") or 0), "level3_challenges": list(crucible.get("challenges") or ()),
        "level4_score": l4_score, "level4_passed": int(singularity.get("passed_count") or 0), "level4_total": int(singularity.get("total_challenges") or 0), "level4_challenges": list(singularity.get("challenges") or ()),
        "level5_score": l5_score, "level5_passed": int(l5_res.get("passed_count") or 0), "level5_total": int(l5_res.get("total_challenges") or 0), "level5_challenges": list(l5_res.get("challenges") or ()),
        "level6_score": l6_score, "level6_passed": int(l6_res.get("passed_count") or 0), "level6_total": int(l6_res.get("total_challenges") or 0), "level6_challenges": list(l6_res.get("challenges") or ()),
        "level7_score": l7_score, "level7_passed": int(l7_res.get("passed_count") or 0), "level7_total": int(l7_res.get("total_challenges") or 0), "level7_challenges": list(l7_res.get("challenges") or ()),
        "level8_score": l8_score, "level8_passed": int(l8_res.get("passed_count") or 0), "level8_total": int(l8_res.get("total_challenges") or 0), "level8_challenges": list(l8_res.get("challenges") or ()),
        "active_frontier_level": active_frontier_level,
        "base_l1_l4_combined_score": round(0.25 * (l1_score + l2_score + l3_score + l4_score), 1),
        "combined_score": round(sum(scores_by_lvl) / 8.0, 1),
        "challenges": results, "failing_blueprints": failing_blueprints,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
