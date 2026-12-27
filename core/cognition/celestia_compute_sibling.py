"""Compute-plan resolution, secret-redacted AST budget sense, belief-edge registration, and tool wiring."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import re
from typing import Any

from core.cognition import compute_escalator, failure_autopsy
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse
from core.reasoner import failure_aware_reasoner
from core.synapses import claim_verifier_celestia_reasoner_synapse
from core.synapses.celestia_reasoner_cognition_synapse import CelestiaReasonerCognitionSynapse
from core.synapses.claim_verifier_reasoner_synapse import verify_reasoner_claims
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

DEFAULT_COMPUTE_GEAR_DEFAULTS: dict[str, tuple[int, int, bool]] = {
    "reflex": (2, 1, False), "verify": (2, 1, True), "branch_and_critic": (3, 2, True),
}
_GEAR_RANK: dict[str, int] = {"reflex": 0, "verify": 1, "branch_and_critic": 2}
_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|AIza[A-Za-z0-9_-]{16,}"
    r"|Bearer\s+[A-Za-z0-9._\-]{12,}"
    r"|(?i:\b(?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[^\s'\",;]{6,}['\"]?))"
)
_FILE_REF_RE = re.compile(r"(?<![\w/\\])([A-Za-z0-9_.\-]+(?:[/\\][A-Za-z0-9_.\-]+)+\.(?:py|ts|tsx|js|jsx|json|toml|md))")
_RISK_KW_RE = re.compile(
    r"\b(?:deadlock|race|concurrency|migration|rollback|transaction|schema|sqlite|async|lock|security|auth)\b", re.I
)
_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.ExceptHandler, ast.With, ast.AsyncWith)


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact common API keys, bearer tokens, and secret assignments from text."""
    return _SECRET_RE.subn("[REDACTED_SECRET]", str(text or ""))


def _analyze_python_ast(source: str) -> tuple[int, int]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0, 0
    return (
        sum(1 for n in ast.walk(tree) if isinstance(n, _DEF_NODES)),
        sum(1 for n in ast.walk(tree) if isinstance(n, _BRANCH_NODES)),
    )


def sense_problem_compute_budget(problem: str, workspace_root: Path, *, draft_text: str = "") -> dict[str, Any]:
    """Sense workspace file/AST complexity with secret redaction to ground compute-budget escalation."""
    san_problem, red_p = redact_secrets(problem)
    san_draft, red_d = redact_secrets(draft_text)
    redacted_count = red_p + red_d

    root_resolved = Path(workspace_root).resolve()
    prob_refs = [m.group(1).replace("\\", "/") for m in _FILE_REF_RE.finditer(san_problem)]
    draft_refs = [m.group(1).replace("\\", "/") for m in _FILE_REF_RE.finditer(san_draft)]
    prob_ref_set = set(prob_refs)
    seen = list(dict.fromkeys(prob_refs + draft_refs))

    grounded_files: list[dict[str, Any]] = []
    missing_files: list[str] = []
    missing_from_problem = False
    for ref in seen:
        ref_path = Path(ref)
        if ref_path.is_absolute() or ".." in ref_path.parts:
            continue
        candidate = (root_resolved / ref).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            continue
        if not candidate.is_file():
            missing_files.append(ref)
            missing_from_problem = missing_from_problem or (ref in prob_ref_set)
            continue
        try:
            src = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            missing_files.append(ref)
            continue
        loc = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
        ast_defs, ast_branches = _analyze_python_ast(src) if candidate.suffix == ".py" else (0, 0)
        grounded_files.append({"path": ref, "loc": loc, "ast_defs": ast_defs, "ast_branches": ast_branches})

    signals: list[str] = []
    risk_score = 0.0
    if any(f["loc"] >= 400 or f["ast_defs"] >= 15 for f in grounded_files):
        signals.append("large_target_file")
        risk_score += 0.30
    if any(f["ast_branches"] >= 25 for f in grounded_files):
        signals.append("high_branching_ast")
        risk_score += 0.25
    if len(grounded_files) >= 2:
        signals.append("multi_file_change")
        risk_score += 0.20
    if missing_from_problem:
        signals.append("missing_target_ref")
        risk_score += 0.20
    if _RISK_KW_RE.search(san_problem):
        signals.append("concurrency_or_state_risk")
        risk_score += 0.20
    if redacted_count > 0:
        signals.append("secrets_redacted")

    risk_score = round(min(1.0, risk_score), 3)
    recommended_gear = "branch_and_critic" if risk_score >= 0.55 else ("verify" if risk_score >= 0.25 else "reflex")
    return {
        "sanitized_problem": san_problem, "redacted_secret_count": redacted_count,
        "grounded_files": grounded_files, "missing_files": missing_files,
        "complexity_signals": signals, "risk_score": risk_score, "recommended_gear": recommended_gear,
    }


def resolve_compute_plan(
    *,
    compute_gear: str | None = None,
    route_recommendation: Mapping[str, Any] | None = None,
    branches: int | None = None,
    depth: int | None = None,
    verify_code: bool | None = None,
    avoidance_rules: Sequence[failure_autopsy.AvoidanceRule | Mapping[str, Any]] | None = None,
    tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    autopsy_engine: failure_autopsy.FailureAutopsyEngine | None = None,
    mark_rules_injected: bool = False,
    problem: str = "",
) -> dict[str, Any]:
    """Resolve effective branch/depth/verify plan from explicit args or RoutingTelemetryEngine recommendation."""
    rec = route_recommendation if isinstance(route_recommendation, Mapping) else {}
    esc_block = rec.get("compute_escalation") if isinstance(rec.get("compute_escalation"), Mapping) else {}
    rec_gear = str(rec.get("compute_gear") or esc_block.get("gear") or "").strip().lower()
    raw_gear = str(compute_gear or "").strip().lower()
    eff_gear = raw_gear or rec_gear or ("branch_and_critic" if (depth is None or int(depth) >= 2) else "verify")
    def_b, def_d, def_v = DEFAULT_COMPUTE_GEAR_DEFAULTS.get(eff_gear, (3, 2, True))
    params = esc_block.get("celestia_params") if isinstance(esc_block.get("celestia_params"), Mapping) else {}
    plan = {
        "gear": eff_gear,
        "branches": max(2, min(4, int(params.get("branches", def_b) if branches is None else branches))),
        "depth": max(1, min(3, int(params.get("depth", def_d) if depth is None else depth))),
        "verify_code": bool(params.get("verify_code", def_v) if verify_code is None else verify_code),
    }
    return failure_aware_reasoner.apply_avoidance_rules_to_compute_plan(
        plan, avoidance_rules=avoidance_rules, tool_errors=tool_errors, autopsy_engine=autopsy_engine,
        mark_rules_injected=mark_rules_injected, problem=problem, explicit_gear=compute_gear,
        explicit_branches=branches, explicit_depth=depth, explicit_verify_code=verify_code,
    )


def register_hypothesis_belief_edges(
    *,
    belief_ledger: BeliefLedgerSynapse,
    eff_topic: str,
    gear: str,
    workspace_root: Path,
    hypotheses: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Register AST-backed hypothesis belief edges (or a default plan edge) in the belief ledger."""
    ast_edges: list[dict[str, Any]] = []
    if hypotheses:
        for h in hypotheses:
            reg = belief_ledger.register_hypothesis_edge(
                topic=str(h.get("topic") or eff_topic), hypothesis_id=str(h.get("hypothesis_id") or ""),
                caller=str(h.get("caller") or ""), callee=str(h.get("callee") or ""),
                source_file=str(h.get("source_file") or ""), line_no=int(h.get("line_no") or 0),
                code_snippet=str(h.get("code_snippet") or ""), statement=str(h.get("statement") or ""),
                workspace_root=workspace_root, record_evidence=bool(h.get("record_evidence", False)),
            )
            ast_edges.extend(reg["edges"])
    else:
        reg = belief_ledger.register_hypothesis_edge(
            topic=eff_topic, hypothesis_id=f"plan:{gear}", caller="CelestiaReasoner.resolve_compute_plan",
            callee=f"compute_gear.{gear}", source_file="core/celestia_reasoner.py",
            workspace_root=workspace_root, record_evidence=False,
        )
        ast_edges.extend(reg["edges"])
    return ast_edges


def resolve_reasoner_compute_plan(
    *,
    autopsy_engine: failure_autopsy.FailureAutopsyEngine,
    belief_ledger: BeliefLedgerSynapse,
    cognition_synapse: CelestiaReasonerCognitionSynapse,
    default_repo_root: Path,
    captured_tool_errors: list[dict[str, Any]] | None = None,
    default_escalator: compute_escalator.ComputeEscalator | None = None,
    compute_gear: str | None = None,
    route_recommendation: Mapping[str, Any] | None = None,
    branches: int | None = None,
    depth: int | None = None,
    verify_code: bool | None = None,
    tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    mark_rules_injected: bool = True,
    problem: str = "",
    workspace_path: str | Path | None = None,
    hypotheses: Sequence[Mapping[str, Any]] | None = None,
    draft_text: str = "",
    task_kind: str = "coding",
    error_streak: int = 0,
    failure_rate: float = 0.0,
    failure_samples: int = 0,
    record_voi: bool = True,
    escalator: compute_escalator.ComputeEscalator | None = None,
) -> dict[str, Any]:
    """Resolve compute plan with secret-redacted AST budget sense, entropy-gated verification, and belief edges."""
    pending_errors: list[Mapping[str, Any] | str] = []
    if captured_tool_errors is not None:
        pending_errors.extend(captured_tool_errors)
        captured_tool_errors.clear()
    if tool_errors:
        pending_errors.extend(tool_errors)
    ws_root = Path(workspace_path) if workspace_path else default_repo_root
    eff_escalator = escalator if escalator is not None else default_escalator
    eff_streak = max(int(error_streak or 0), len(pending_errors))
    workspace_sense = sense_problem_compute_budget(str(problem or ""), ws_root, draft_text=draft_text)
    claim_gate = claim_verifier_celestia_reasoner_synapse.gate_compute_plan(
        problem=str(problem or ""), draft_text=draft_text, repo_root=ws_root, task_kind=task_kind,
        error_streak=eff_streak, failure_rate=failure_rate, failure_samples=failure_samples,
        explicit_gear=compute_gear, route_recommendation=route_recommendation, escalator=eff_escalator,
    )
    gated_route_rec = claim_gate.route_override if claim_gate.route_override is not None else route_recommendation
    cognition = cognition_synapse.maybe_escalate_and_verify(
        problem=str(problem or ""), draft_text=draft_text, task_kind=task_kind, error_streak=eff_streak,
        failure_rate=failure_rate, failure_samples=failure_samples, explicit_gear=compute_gear,
        route_recommendation=gated_route_rec, repo_root=ws_root, escalator=eff_escalator, record_voi=record_voi,
    )
    eff_route_rec = gated_route_rec
    if compute_gear is None and gated_route_rec is None and str(problem or "").strip():
        eff_gear, eff_params = cognition.gear, cognition.celestia_params
        sensed_gear = workspace_sense["recommended_gear"]
        if not claim_gate.escalation_capped and _GEAR_RANK.get(sensed_gear, 0) > _GEAR_RANK.get(eff_gear, 0):
            db, dd, dv = DEFAULT_COMPUTE_GEAR_DEFAULTS[sensed_gear]
            eff_gear, eff_params = sensed_gear, {"branches": db, "depth": dd, "verify_code": dv}
        eff_route_rec = {"compute_escalation": {"gear": eff_gear, "celestia_params": eff_params}}
    plan = resolve_compute_plan(
        compute_gear=compute_gear, route_recommendation=eff_route_rec, branches=branches, depth=depth,
        verify_code=verify_code, tool_errors=pending_errors, autopsy_engine=autopsy_engine,
        mark_rules_injected=mark_rules_injected, problem=str(problem or ""),
    )
    eff_topic = str(workspace_sense["sanitized_problem"] or f"compute_plan:{plan['gear']}").strip()
    claim_audit = verify_reasoner_claims(draft_text, repo_root=ws_root)
    plan.update({
        "ast_belief_edges": register_hypothesis_belief_edges(
            belief_ledger=belief_ledger, eff_topic=eff_topic, gear=plan["gear"], workspace_root=ws_root, hypotheses=hypotheses
        ),
        "workspace_sense": workspace_sense,
        "entropy": cognition.entropy,
        "adjusted_draft": cognition.adjusted_draft,
        "claim_verification_passed": cognition.falsified_claims == 0,
        "claim_summary": cognition.claim_summary,
        "cognition_verification": cognition.to_dict(),
        "claim_findings": [f.to_dict() for f in claim_audit.findings],
        "falsified_claims": [f.to_dict() for f in claim_audit.falsified],
        "claim_audit": claim_audit.to_dict(),
        "claim_gate": claim_gate.to_dict(),
    })
    for check in (claim_gate, claim_audit):
        if not check.passed:
            plan["claim_verification_passed"] = False
            if not plan.get("claim_summary") or plan["claim_summary"] == "Skipped claim verification.":
                plan["claim_summary"] = check.summary
    return plan


def register_celestia_reasoner_tools(
    registry: ToolRegistry,
    reasoner: Any = None,
    *,
    reasoner_factory: Callable[..., Any] | None = None,
    reasoner_type: type[Any] | None = None,
) -> None:
    """Register `celestia_reason` and `celestia_compute_plan` (`ToolTier.READ_ONLY`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> Any:
        if reasoner is not None:
            return reasoner
        factory, r_type = reasoner_factory, reasoner_type
        if factory is None or r_type is None:
            from core.celestia_reasoner import CelestiaReasoner

            factory, r_type = factory or CelestiaReasoner, r_type or CelestiaReasoner
        cand = getattr(ctx.state, "celestia_reasoner", None) if ctx.state is not None else None
        return cand if isinstance(cand, r_type) else factory(brain=ctx.brain, bus=ctx.bus)

    async def _route_ctx(ctx: ToolContext, problem: str) -> tuple[dict[str, Any] | None, Any]:
        tel = getattr(ctx.state, "telemetry_engine", None) if ctx.state is not None else None
        if tel is not None and hasattr(tel, "recommend_route"):
            return await asyncio.to_thread(tel.recommend_route, problem), getattr(tel, "_escalator", None)
        return None, None

    async def _handle_plan(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        problem = str(args.get("problem") or "").strip()
        if not problem:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "problem is required."}), summary="empty problem")
        route_rec, tel_esc = await _route_ctx(ctx, problem)
        plan = _resolve(ctx).resolve_compute_plan(
            problem=problem, draft_text=str(args.get("draft_text") or ""),
            branches=int(args["branches"]) if args.get("branches") is not None else None,
            depth=int(args["depth"]) if args.get("depth") is not None else None,
            verify_code=bool(args["verify_code"]) if args.get("verify_code") is not None else None,
            workspace_path=ctx.active_workspace_path, route_recommendation=route_rec, escalator=tel_esc,
        )
        ws = plan.get("workspace_sense") or {}
        return ToolResult(
            ok=True, output=json.dumps({"ok": True, **plan}, ensure_ascii=False),
            summary=f"celestia_compute_plan gear={plan['gear']} risk={ws.get('risk_score', 0.0)}",
        )

    async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if bool(args.get("plan_only")):
            return await _handle_plan(args, ctx)
        problem = str(args.get("problem") or "").strip()
        if not problem:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "problem is required."}), summary="empty problem")
        eng = _resolve(ctx)
        route_rec, tel_esc = await _route_ctx(ctx, problem)
        res = await eng.reason(
            problem,
            branches=int(args["branches"]) if args.get("branches") is not None else None,
            depth=int(args["depth"]) if args.get("depth") is not None else None,
            verify_code=bool(args["verify_code"]) if args.get("verify_code") is not None else None,
            workspace_path=ctx.active_workspace_path, brain=ctx.brain, bus=ctx.bus,
            on_artifact=ctx.on_artifact, thread_id=ctx.thread_id, route_recommendation=route_rec, escalator=tel_esc,
        )
        compact = {k: v for k, v in res.items() if k != "html_report"}
        compact["html_published"] = True
        if compact.get("workspace_sense") is None:
            ws_root = Path(ctx.active_workspace_path) if ctx.active_workspace_path else Path.cwd()
            compact["workspace_sense"] = sense_problem_compute_budget(problem, ws_root, draft_text=str(args.get("draft_text") or ""))
        return ToolResult(ok=True, output=json.dumps(compact, ensure_ascii=False), summary=f"celestia_reason winner={res['winner_id']} conf={res['confidence']}%")

    common = {
        "problem": {"type": "string", "description": "Complex engineering, algorithmic, or architectural problem."},
        "draft_text": {"type": "string", "description": "Optional draft text to audit and sense alongside the problem."},
        "branches": {"type": "integer", "description": "Parallel hypothesis branches (2-4, default 3)."},
        "depth": {"type": "integer", "description": "Refinement depth (1-3, default 2)."},
        "verify_code": {"type": "boolean", "description": "Execute extracted Python snippets to verify correctness (default true)."},
    }
    registry.register(ToolSpec(
        name="celestia_reason",
        description="Run Celestia's Tree-of-Thought Best-of-N Reasoner with secret-redacted AST compute-budget sensing, Python snippet verification, pruning, and HTML Canvas export. Pass plan_only=true to return only the grounded compute plan.",
        parameters={"type": "object", "properties": {**common, "plan_only": {"type": "boolean", "description": "Return the grounded compute plan and workspace_sense without running ToT branches."}}, "required": ["problem"]},
        tier=ToolTier.READ_ONLY, handler=_handle, source="builtin", worker_allowed=True,
    ))
    registry.register(ToolSpec(
        name="celestia_compute_plan",
        description="Analyze a problem with secret redaction and workspace AST complexity sensing to return a grounded Celestia compute plan (gear, branches, depth, verify_code, complexity_signals, risk_score) without running ToT branches.",
        parameters={"type": "object", "properties": common, "required": ["problem"]},
        tier=ToolTier.READ_ONLY, handler=_handle_plan, source="builtin", worker_allowed=True,
    ))
