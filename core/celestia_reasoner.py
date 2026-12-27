from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

from core.belief_graph import BeliefGraph
from core.bus import Event, Priority
from core.cognition import bughunt_investigator, compute_escalator, failure_autopsy, reasoner_claim_guard
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse
from core.cognition.celestia_compute_sibling import (
    register_celestia_reasoner_tools as _register_celestia_reasoner_tools,
    resolve_compute_plan,
    resolve_reasoner_compute_plan,
)
from core.recall import DEFAULT_RECALL_DB_PATH, TemporalRecallEngine
from core.synapses.celestia_reasoner_cognition_synapse import CelestiaReasonerCognitionSynapse
from core.synapses import celestia_reasoner_reasoning_synapse as _rsyn
from core.tools import code_graph_exec_synth_sibling, code_graph_index
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.celestia_reasoner")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TREES_PATH = PROJECT_ROOT / "data" / "celestia_trees.json"

BranchRunnerFn = Callable[[str, str, str, int], Awaitable[dict[str, Any]]]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class CelestiaReasoner:
    """Tree-of-Thought Best-of-N parallel reasoner with subprocess code verification, pruning, and HTML tree export."""

    def __init__(
        self,
        *,
        trees_path: Path | str = DEFAULT_TREES_PATH,
        brain: Any = None,
        bus: Any = None,
        max_history: int = 30,
        escalator: compute_escalator.ComputeEscalator | None = None,
        belief_graph: BeliefGraph | None = None,
        belief_db_path: Path | str | None = None,
        belief_ledger: BeliefLedgerSynapse | None = None,
        autopsy_engine: failure_autopsy.FailureAutopsyEngine | None = None,
        recall_engine: TemporalRecallEngine | None = None,
        cognition_synapse: CelestiaReasonerCognitionSynapse | None = None,
    ) -> None:
        self._trees_path = Path(trees_path)
        self._brain = brain
        self._bus = bus
        self._max_history = max(5, int(max_history))
        self._escalator = escalator
        if belief_graph is not None:
            self._belief_graph = belief_graph
        elif belief_db_path is not None:
            self._belief_graph = BeliefGraph(db_path=belief_db_path)
        elif self._trees_path != DEFAULT_TREES_PATH:
            self._belief_graph = BeliefGraph(db_path=self._trees_path.with_name("belief_graph.sqlite3"))
        else:
            self._belief_graph = BeliefGraph()
        self._belief_ledger = (
            belief_ledger if belief_ledger is not None else BeliefLedgerSynapse(belief_graph=self._belief_graph)
        )
        if recall_engine is not None:
            self._recall_engine = recall_engine
        elif self._trees_path != DEFAULT_TREES_PATH:
            self._recall_engine = TemporalRecallEngine(
                db_path=self._trees_path.with_name("temporal_recall.db"),
                bus=bus,
            )
        else:
            self._recall_engine = TemporalRecallEngine(db_path=DEFAULT_RECALL_DB_PATH, bus=bus)
        self._autopsy = (
            autopsy_engine
            if autopsy_engine is not None
            else failure_autopsy.FailureAutopsyEngine(recall_engine=self._recall_engine)
        )
        self._cognition_synapse = (
            cognition_synapse
            if cognition_synapse is not None
            else CelestiaReasonerCognitionSynapse(escalator=escalator)
        )
        self._captured_tool_errors: list[dict[str, Any]] = []
        self._runs: list[dict[str, Any]] = []
        self._load()

    @property
    def belief_graph(self) -> BeliefGraph:
        return self._belief_graph

    @property
    def belief_ledger(self) -> BeliefLedgerSynapse:
        return self._belief_ledger

    @property
    def cognition_synapse(self) -> CelestiaReasonerCognitionSynapse:
        return self._cognition_synapse

    def resolve_compute_plan(
        self,
        *,
        compute_gear: str | None = None,
        route_recommendation: Mapping[str, Any] | None = None,
        autofix_test_cmd: Sequence[str] | str | None = None,
        apply_autofix: bool = False,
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
        """Resolve compute plan, run entropy-gated escalation/verification, distill errors, and register belief edges."""
        return resolve_reasoner_compute_plan(
            autopsy_engine=self._autopsy,
            belief_ledger=self._belief_ledger,
            cognition_synapse=self._cognition_synapse,
            default_repo_root=PROJECT_ROOT,
            captured_tool_errors=self._captured_tool_errors,
            default_escalator=self._escalator,
            compute_gear=compute_gear,
            route_recommendation=route_recommendation,
            branches=branches,
            depth=depth,
            verify_code=verify_code,
            tool_errors=tool_errors,
            mark_rules_injected=mark_rules_injected,
            problem=problem,
            workspace_path=workspace_path,
            hypotheses=hypotheses,
            draft_text=draft_text,
            task_kind=task_kind,
            error_streak=error_streak,
            failure_rate=failure_rate,
            failure_samples=failure_samples,
            record_voi=record_voi,
            escalator=escalator,
        )

    def _load(self) -> None:
        if not self._trees_path.is_file():
            return
        try:
            raw = json.loads(self._trees_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._runs = [dict(r) for r in raw if isinstance(r, Mapping)][-self._max_history :]
        except Exception:
            self._runs = []

    def _persist(self) -> None:
        compact = [{k: v for k, v in r.items() if k != "html_report"} for r in self._runs[-self._max_history :]]
        _write_json_atomic(self._trees_path, compact)

    @staticmethod
    def _emit(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="celestia_reasoner", priority=priority)
        if hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(bus.publish(ev))
            except Exception:
                pass

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(reversed(self._runs[-max(1, int(limit)) :]))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rid = str(run_id or "").strip()
        for r in reversed(self._runs):
            if r.get("run_id") == rid:
                return dict(r)
        return None

    def investigate_failure(
        self,
        traceback_text: str,
        *,
        repo_root: str | Path | None = None,
        belief_graph: BeliefGraph | None = None,
        max_hops: int = 4,
        topic: str = "",
        synthesize_fix: bool = False,
        test_cmd: Sequence[str] | str | None = None,
        apply_fix: bool = False,
    ) -> dict[str, Any]:
        """Run multi-hop bug-hunt localization and emit completion event."""
        eff_root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT
        eff_bg = belief_graph if belief_graph is not None else self._belief_graph
        report = bughunt_investigator.investigate_failure(
            eff_root,
            traceback_text=traceback_text,
            belief_graph=eff_bg,
            max_hops=max_hops,
            topic=topic,
            synthesize_fix=synthesize_fix,
            test_cmd=test_cmd,
            apply_fix=apply_fix,
        )
        self._emit(self._bus, "celestia.bughunt.completed", report, priority=Priority.NORMAL)
        if synthesize_fix and isinstance(report.get("autofix"), dict):
            self._emit(self._bus, "celestia.autofix.completed", report["autofix"], priority=Priority.NORMAL)
        return report

    async def _run_branch(
        self,
        problem: str,
        strategy_name: str,
        strategy_hint: str,
        depth: int,
        *,
        parent_context: str = "",
        brain: Any = None,
        branch_runner: BranchRunnerFn | None = None,
        workspace_path: str = "",
        run_id: str = "",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Tree-of-Thought cancelled")
        if branch_runner is not None:
            res = await branch_runner(problem, strategy_name, parent_context, depth)
            return dict(res)

        if brain is not None and hasattr(brain, "respond"):
            from core.brain import BrainContext

            prompt = _rsyn.build_branch_prompt(problem, strategy_name, strategy_hint, depth, parent_context=parent_context)
            resp = await brain.respond(
                prompt,
                context=BrainContext(
                    surface="chat_window",
                    thread_id=f"celestia_{run_id}_{depth}",
                    workspace_path=workspace_path,
                    effort_override="high",
                    cancel_event=cancel_event,
                ),
                mode="tutor",
                is_user_reply=False,
            )
            raw = str(getattr(resp, "bubble", "") or getattr(resp, "raw_text", "")).strip()
            parsed: dict[str, Any] | None = None
            try:
                from core.brain import _parse_json_object

                parsed = _parse_json_object(raw)
            except Exception:
                parsed = None
            if isinstance(parsed, Mapping):
                return dict(parsed)
            return {"title": strategy_name, "proposal": raw}

        return _rsyn.build_fallback_branch_payload(problem, strategy_name, strategy_hint, depth)

    @staticmethod
    def _score_branch(raw_scores: Any, verification_ok: bool | None) -> tuple[float, dict[str, int]]:
        return _rsyn.score_reasoning_branch(raw_scores, verification_ok)

    async def reason(
        self,
        problem: str,
        *,
        branches: int | None = None,
        depth: int | None = None,
        verify_code: bool | None = None,
        workspace_path: str | None = None,
        brain: Any = None,
        branch_runner: BranchRunnerFn | None = None,
        bus: Any = None,
        on_artifact: Callable[[dict[str, Any]], Any] | None = None,
        thread_id: str = "default",
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        compute_gear: str | None = None,
        route_recommendation: Mapping[str, Any] | None = None,
        autofix_test_cmd: Sequence[str] | str | None = None,
        apply_autofix: bool = False,
        escalator: compute_escalator.ComputeEscalator | None = None,
        belief_graph: BeliefGraph | None = None,
        tool_errors: Sequence[Mapping[str, Any] | str] | None = None,
    ) -> dict[str, Any]:
        clean_problem = str(problem or "").strip()
        if not clean_problem:
            raise ValueError("Problem must not be empty.")
        raw_gear = str(compute_gear or "").strip().lower()
        plan = self.resolve_compute_plan(
            compute_gear=compute_gear,
            route_recommendation=route_recommendation,
            branches=branches,
            depth=depth,
            verify_code=verify_code,
            tool_errors=tool_errors,
            mark_rules_injected=True,
            problem=clean_problem,
            workspace_path=workspace_path,
            escalator=escalator,
            record_voi=False,
        )
        avoidance_rules = plan["avoidance_rules"]
        avoidance_block = plan["avoidance_prompt_block"]
        n_branches = plan["branches"]
        n_depth = plan["depth"]
        eff_verify_code = plan["verify_code"]
        eff_brain = brain if brain is not None else self._brain
        eff_bus = bus if bus is not None else self._bus
        eff_ws = str(workspace_path or "").strip()
        eff_run_id = str(run_id or "").strip() or f"tot_{uuid.uuid4().hex[:8]}"
        t0 = time.monotonic()

        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Tree-of-Thought cancelled")

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, str]] = []

        # Depth 1: Expand N orthogonal hypotheses in parallel
        selected_strats = _rsyn.select_strategies(n_branches)
        self._emit(
            eff_bus,
            "celestia.tree.update",
            {"run_id": eff_run_id, "phase": "expand", "depth": 1, "branches": n_branches, "problem": clean_problem},
        )

        async def _eval_one(idx: int, s_name: str, s_hint: str, d: int, parent_id: str | None = None, parent_ctx: str = "") -> dict[str, Any]:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Tree-of-Thought cancelled")
            nid = f"d{d}_b{idx + 1}"
            raw = await self._run_branch(
                clean_problem,
                s_name,
                s_hint,
                d,
                parent_context=parent_ctx,
                brain=eff_brain,
                branch_runner=branch_runner,
                workspace_path=eff_ws,
                run_id=eff_run_id,
                cancel_event=cancel_event,
            )
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Tree-of-Thought cancelled")
            proposal = str(raw.get("proposal") or "").strip()
            snippet = _rsyn.extract_python_snippet(proposal, str(raw.get("code_snippet") or ""))
            avoidance_hits = (
                [h["rule_id"] for h in self._autopsy.test_candidate(f"{proposal}\n{snippet}")]
                if avoidance_rules
                else []
            )
            ver_ok: bool | None = None
            ver_out = ""
            if eff_verify_code and snippet:
                ver_ok, ver_out = await asyncio.to_thread(_rsyn.run_python_snippet_sync, snippet)
                if ver_ok is False:
                    self._captured_tool_errors.append({"tool": "python_verify", "error": ver_out})
            node_obj = _rsyn.build_branch_node(
                node_id=nid, parent_id=parent_id, depth=d, strategy_name=s_name, raw=raw,
                snippet=snippet, avoidance_hits=avoidance_hits, verification_ok=ver_ok, verification_output=ver_out,
            )
            self._emit(
                eff_bus,
                "celestia.tree.branch_done",
                {"run_id": eff_run_id, "depth": d, "node": dict(node_obj)},
            )
            return node_obj

        d1_nodes = list(
            await asyncio.gather(
                *(_eval_one(i, name, hint, 1, None, avoidance_block) for i, (name, hint) in enumerate(selected_strats))
            )
        )
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Tree-of-Thought cancelled")
        # Prune lowest-scoring branch(es), keeping top candidate(s)
        ranked_d1 = _rsyn.rank_and_prune_depth1(d1_nodes)
        nodes.extend(d1_nodes)
        for n in d1_nodes:
            edges.append({"source": "root", "target": n["id"]})

        self._emit(
            eff_bus,
            "celestia.tree.update",
            {"run_id": eff_run_id, "phase": "scored", "depth": 1, "nodes": list(nodes)},
        )

        # Deeper refinement iterations on the top candidate
        best_node = ranked_d1[0]
        for cur_d in range(2, n_depth + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Tree-of-Thought cancelled")
            refined = await _eval_one(
                0,
                f"{best_node['strategy']} (Refined)",
                "Address weaknesses from previous depth and maximize verified correctness & clarity.",
                cur_d,
                parent_id=best_node["id"],
                parent_ctx=best_node["proposal"],
            )
            nodes.append(refined)
            edges.append({"source": best_node["id"], "target": refined["id"]})
            best_node = _rsyn.select_refinement_winner(best_node, refined)
            self._emit(
                eff_bus,
                "celestia.tree.update",
                {"run_id": eff_run_id, "phase": "refined", "depth": cur_d, "winner_id": best_node["id"], "nodes": list(nodes)},
            )

        eff_escalator = escalator if escalator is not None else self._escalator
        eff_gear = plan["gear"]
        claim_ver = self._cognition_synapse.maybe_escalate_and_verify(
            problem=clean_problem,
            draft_text=best_node["proposal"],
            explicit_gear=eff_gear,
            repo_root=eff_ws or PROJECT_ROOT,
            escalator=eff_escalator,
            record_voi=False,
        )
        claim_ver_passed = claim_ver.falsified_claims == 0
        final_proposal = (
            claim_ver.adjusted_draft
            if (not claim_ver_passed or claim_ver.draft_mutated)
            else best_node["proposal"]
        )
        claim_guard = reasoner_claim_guard.verify_and_annotate_reply(
            final_proposal,
            repo_root=eff_ws or PROJECT_ROOT,
            problem=clean_problem,
            task_kind="coding",
        )
        if claim_guard.mutated:
            final_proposal = claim_guard.reply
        claim_ver_passed = claim_ver_passed and claim_guard.passed
        claim_guard_payload = claim_guard.to_dict()
        self._emit(
            eff_bus,
            "celestia.tree.claim_guard",
            {
                "run_id": eff_run_id,
                "thread_id": str(thread_id or "default"),
                "claim_guard": claim_guard_payload,
                "falsified_count": claim_guard.falsified_count,
                "verified_count": claim_guard.verified_count,
                "passed": claim_guard.passed,
                "mutated": claim_guard.mutated,
                "reply": final_proposal,
            },
            priority=Priority.HIGH if not claim_guard.passed else Priority.NORMAL,
        )
        confidence, synthesis_md = _rsyn.build_synthesis_summary(
            best_node=best_node, final_proposal=final_proposal,
            draft_verified=claim_ver.draft_verified, claim_summary=claim_ver.claim_summary,
        )

        html_report = _rsyn.render_reasoning_tree_html(
            problem=clean_problem,
            winner_id=best_node["id"],
            confidence=confidence,
            synthesis_md=synthesis_md,
            nodes=nodes,
        )

        artifact_payload = {
            "id": f"totart_{uuid.uuid4().hex[:8]}",
            "thread_id": str(thread_id or "default"),
            "kind": "html",
            "title": f"Celestia Reasoning Tree: {clean_problem[:56]}",
            "content": html_report,
            "language": "html",
            "claim_guard": claim_guard_payload,
        }
        if callable(on_artifact):
            try:
                maybe = on_artifact(artifact_payload)
                if asyncio.iscoroutine(maybe):
                    await maybe
            except Exception:
                logger.warning("CelestiaReasoner on_artifact callback failed", exc_info=True)
        elif eff_bus is not None:
            self._emit(eff_bus, "chat.artifact", artifact_payload, priority=Priority.HIGH)

        duration_ms = int((time.monotonic() - t0) * 1000)
        baseline = d1_nodes[0]
        voi_flipped = _rsyn.compute_voi_flipped(
            best_node=best_node, baseline=baseline,
            claim_draft_mutated=claim_ver.draft_mutated, claim_guard_mutated=claim_guard.mutated,
        )
        if eff_escalator is not None or eff_gear in ("verify", "branch_and_critic") or route_recommendation is not None:
            compute_escalator.record_voi_outcome(
                eff_gear,
                flipped=voi_flipped,
                task_kind="reasoning",
                latency_ms=duration_ms,
                note=(
                    f"winner={best_node['id']} entropy={plan['entropy']:.3f} "
                    f"gear={eff_gear} falsified={claim_ver.falsified_claims}"
                ),
                escalator=eff_escalator,
            )

        eff_belief_graph = belief_graph if belief_graph is not None else self._belief_graph
        belief_ledger = eff_belief_graph.record_reasoning_run(
            clean_problem,
            nodes,
            winner_id=best_node["id"],
            run_id=eff_run_id,
        )
        eff_synapse = (
            self._belief_ledger
            if eff_belief_graph is self._belief_graph
            else BeliefLedgerSynapse(belief_graph=eff_belief_graph)
        )
        ast_summary = eff_synapse.record_competing_hypotheses_ast(
            topic=clean_problem,
            nodes=nodes,
            belief_ledger=belief_ledger,
            workspace_root=eff_ws or PROJECT_ROOT,
        )
        belief_ledger["ast_call_graph"] = ast_summary
        belief_ledger["persisted_ast_edges"] = len(eff_synapse.list_hypothesis_edges(topic=clean_problem))
        if avoidance_rules and best_node["verification_ok"] is True:
            self._autopsy.record_outcome([r["rule_id"] for r in avoidance_rules], prevented_error=True)

        result = {
            "ok": True,
            "run_id": eff_run_id,
            "problem": clean_problem,
            "winner_id": best_node["id"],
            "confidence": confidence,
            "synthesis_md": synthesis_md,
            "nodes": nodes,
            "edges": edges,
            "html_report": html_report,
            "compute_gear": eff_gear,
            "voi_flipped": voi_flipped,
            "avoidance_rules": avoidance_rules,
            "pruned_rules": plan["pruned_rules"],
            "duration_ms": duration_ms,
            "created_at": time.time(),
            "belief_ledger": belief_ledger,
            "ast_belief_edges": ast_summary["edges"],
            "claim_verification_passed": claim_ver_passed,
            "adjusted_draft": final_proposal,
            "claim_verification": claim_ver.to_dict(),
            "claim_guard": claim_guard_payload,
            "workspace_sense": plan.get("workspace_sense"),
        }
        if bughunt_investigator.has_traceback(clean_problem):
            ws_root = Path(eff_ws).resolve() if eff_ws else PROJECT_ROOT
            should_autofix = bool(autofix_test_cmd) or (bool(eff_ws) and any(ws_root.glob("test_*.py")))
            bh = bughunt_investigator.investigate_failure(
                eff_ws or PROJECT_ROOT,
                traceback_text=clean_problem,
                belief_graph=eff_belief_graph,
                synthesize_fix=should_autofix,
                test_cmd=autofix_test_cmd,
                apply_fix=apply_autofix,
            )
            result["bughunt_investigation"] = bh
            if should_autofix and isinstance(bh.get("autofix"), dict):
                result["autofix"] = bh["autofix"]
                self._emit(eff_bus, "celestia.autofix.completed", bh["autofix"], priority=Priority.NORMAL)
        self._runs.append(result)
        self._runs = self._runs[-self._max_history :]
        self._persist()
        self._emit(
            eff_bus,
            "celestia.tree.finished",
            {k: v for k, v in result.items() if k != "html_report"},
            priority=Priority.HIGH,
        )
        return result


    @staticmethod
    def register_celestia_reasoner_tools(
        registry: ToolRegistry,
        reasoner: CelestiaReasoner | None = None,
        *,
        workspace_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """Register `celestia_reason`, `celestia_compute_plan`, and `celestia_code_graph` on `ToolRegistry`."""
        _register_celestia_reasoner_tools(
            registry,
            reasoner,
            reasoner_factory=CelestiaReasoner,
            reasoner_type=CelestiaReasoner,
        )
        index_root = Path(workspace_root) if workspace_root is not None else (PROJECT_ROOT / "core" / "tools")
        graph = code_graph_index.build_call_graph(index_root, max_files=64)

        async def _handle_code_graph(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            target = str(args.get("target") or "").strip()
            if not target:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "target is required."}), summary="empty target")
            ws_root = Path(ctx.active_workspace_path) if getattr(ctx, "active_workspace_path", None) else index_root
            idx_graph = await asyncio.to_thread(code_graph_index.build_call_graph, ws_root)
            res = code_graph_index.query_call_paths(
                idx_graph,
                target,
                direction=str(args.get("direction") or "both"),
                max_hops=int(args.get("max_hops") or 3),
                limit=int(args.get("limit") or 40),
            )
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "files_indexed": idx_graph["files_indexed"], **res}, ensure_ascii=False),
                summary=f"celestia_code_graph {target} callers={len(res['caller_paths'])} callees={len(res['callee_paths'])}",
            )

        registry.register(ToolSpec(
            name="celestia_code_graph",
            description="Query structural AST caller and callee paths for a symbol or file across the active workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Symbol name, qualname, or relative .py file path."},
                    "direction": {"type": "string", "enum": ["both", "callers", "callees"]},
                    "max_hops": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["target"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_code_graph,
            source="builtin",
            worker_allowed=True,
        ))

        async def _handle_code_graph_synthesize(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
            target = str(args.get("target") or "").strip()
            mode = str(args.get("mode") or "who_calls").strip().lower()
            max_variants = max(1, min(4, int(args.get("max_variants") or 2)))
            raw_graph = args.get("graph_data")
            if isinstance(raw_graph, Mapping) and raw_graph:
                eff_graph_data: dict[str, Any] = dict(raw_graph)
            else:
                ws_root = Path(ctx.active_workspace_path) if getattr(ctx, "active_workspace_path", None) else index_root
                idx_graph = await asyncio.to_thread(code_graph_index.build_call_graph, ws_root)
                paths_info = code_graph_index.query_call_paths(idx_graph, target, direction="both", max_hops=3)
                matches = [
                    {"qualname": s, "rel_path": idx_graph["symbols"][s]["rel_path"]}
                    for s in paths_info["matched_symbols"]
                    if s in idx_graph["symbols"]
                ]
                edge_records = [
                    {
                        "caller_qual": e["caller"],
                        "caller_rel": e["caller_rel"],
                        "callee_qual": e["callee"],
                        "callee_rel": e["callee_rel"],
                    }
                    for e in idx_graph["edges"]
                ]
                eff_graph_data = {
                    "matches": matches,
                    "callers": edge_records,
                    "callees": edge_records,
                    "executable_edges": edge_records,
                }
            synth = code_graph_exec_synth_sibling.synthesize_executable_from_graph(
                eff_graph_data,
                target=target,
                mode=mode,
                max_variants=max_variants,
            )
            return ToolResult(
                ok=bool(synth.get("ok")),
                output=json.dumps(synth, ensure_ascii=False),
                summary=f"celestia_code_graph_synthesize target={target} verified={synth.get('verified_count', 0)}",
            )

        registry.register(ToolSpec(
            name="celestia_code_graph_synthesize",
            description="Synthesize and behaviorally verify executable Python analysis probes from AST call-graph data or the active workspace graph.",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Symbol name, qualname, or relative .py file path."},
                    "mode": {"type": "string", "enum": ["who_calls", "callees", "blast_radius", "hotspots", "stats"]},
                    "max_variants": {"type": "integer"},
                    "graph_data": {"type": ["object", "null"], "description": "Optional precomputed graph payload (matches/callers/callees/executable_edges)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_code_graph_synthesize,
            source="builtin",
            worker_allowed=True,
        ))
        return {"ok": True, "files_indexed": graph["files_indexed"], "symbol_count": len(graph["symbols"])}


def register_celestia_reasoner_tools(
    registry: ToolRegistry,
    reasoner: CelestiaReasoner | None = None,
    *,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Register `celestia_reason`, `celestia_compute_plan`, and `celestia_code_graph` on `ToolRegistry`."""
    return CelestiaReasoner.register_celestia_reasoner_tools(
        registry,
        reasoner,
        workspace_root=workspace_root,
    )
