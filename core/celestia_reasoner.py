from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import html
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

from core.belief_graph import BeliefGraph
from core.bus import Event, Priority
from core.cognition import bughunt_investigator, compute_escalator, failure_autopsy, reasoner_claim_guard
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse
from core.reasoner import failure_aware_reasoner
from core.recall import DEFAULT_RECALL_DB_PATH, TemporalRecallEngine
from core.synapses import claim_verifier_celestia_reasoner_synapse
from core.synapses.celestia_reasoner_cognition_synapse import CelestiaReasonerCognitionSynapse
from core.synapses.claim_verifier_reasoner_synapse import verify_reasoner_claims
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.celestia_reasoner")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TREES_PATH = PROJECT_ROOT / "data" / "celestia_trees.json"

_STRATEGIES: tuple[tuple[str, str], ...] = (
    ("First-Principles Systems", "Decompose from fundamental invariants, data flow, and failure boundaries."),
    ("Minimal Pragmatic", "Find the cleanest, lowest-complexity solution with maximum reliability and zero bloat."),
    ("Edge-Case Hardened", "Optimize for concurrency, malformed inputs, scale cliffs, and graceful degradation."),
    ("Performance & Caching", "Minimize latency, allocations, I/O round-trips, and redundant work."),
)

_PY_FENCE_RE = re.compile(r"```(?:python|py)\s*\n([\s\S]*?)```", re.I)

BranchRunnerFn = Callable[[str, str, str, int], Awaitable[dict[str, Any]]]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _hidden_flags() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _run_python_snippet_sync(code: str, *, timeout_s: float = 6.0) -> tuple[bool, str]:
    clean = str(code or "").strip()
    if not clean:
        return False, "Empty snippet"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write(clean + "\n")
            tmp_path = Path(tf.name)
        proc = subprocess.run(
            [sys.executable, str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_s)),
            check=False,
            **_hidden_flags(),
        )
        out = "\n".join(p for p in ((proc.stdout or "").strip(), (proc.stderr or "").strip()) if p).strip()
        return proc.returncode == 0, (out[:1200] or f"exit={proc.returncode}")
    except subprocess.TimeoutExpired:
        return False, f"Verification timed out after {timeout_s:.1f}s"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _extract_python_snippet(proposal: str, explicit_code: str = "") -> str:
    if str(explicit_code or "").strip():
        return str(explicit_code).strip()
    m = _PY_FENCE_RE.search(str(proposal or ""))
    return m.group(1).strip() if m else ""


def _render_reasoning_tree_html(
    *,
    problem: str,
    winner_id: str,
    confidence: int,
    synthesis_md: str,
    nodes: Sequence[Mapping[str, Any]],
) -> str:
    esc = html.escape
    cards = []
    for n in nodes:
        nid = str(n.get("id", ""))
        is_win = nid == winner_id
        pruned = bool(n.get("pruned", False))
        cls = "node winner" if is_win else ("node pruned" if pruned else "node")
        badge = "WINNER" if is_win else ("PRUNED" if pruned else f"DEPTH {n.get('depth', 1)}")
        v_ok = n.get("verification_ok")
        v_badge = (
            '<span class="v-ok">VERIFIED PASS</span>'
            if v_ok is True
            else ('<span class="v-fail">VERIFY FAIL</span>' if v_ok is False else "")
        )
        sc = n.get("scores") if isinstance(n.get("scores"), Mapping) else {}
        cards.append(
            f"""
            <div class="{cls}">
              <div class="node-head">
                <div>
                  <div class="node-title">{esc(str(n.get('title') or nid))}</div>
                  <div class="node-strat">{esc(str(n.get('strategy', '')))}</div>
                </div>
                <div class="badges">
                  <span class="score">{float(n.get('score', 0)):.1f}</span>
                  <span class="pill">{esc(badge)}</span>
                  {v_badge}
                </div>
              </div>
              <div class="axes">
                <span>Correctness: {sc.get('correctness', '-')}</span>
                <span>Completeness: {sc.get('completeness', '-')}</span>
                <span>Elegance: {sc.get('elegance', '-')}</span>
                <span>Edge Cases: {sc.get('edge_cases', '-')}</span>
              </div>
              <pre>{esc(str(n.get('proposal', '')))}</pre>
            </div>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Celestia Reasoning Tree Visualizer</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; padding: 28px; font-family: 'Inter', system-ui, sans-serif;
    background: #08090e; color: #e5e7eb; line-height: 1.55;
  }}
  .wrap {{ max-width: 1140px; margin: 0 auto; }}
  .hero {{
    background: linear-gradient(135deg, rgba(245,196,81,0.16), rgba(124,108,255,0.14));
    border: 1px solid rgba(245,196,81,0.32); border-radius: 16px; padding: 22px 24px;
    display: flex; justify-content: space-between; align-items: center; gap: 18px; margin-bottom: 20px;
  }}
  .kicker {{ font-size: 11px; letter-spacing: 0.14em; text-transform: uppercase; color: #f5c451; font-weight: 700; }}
  h1 {{ margin: 6px 0 0; font-size: 20px; color: #fff; }}
  .conf {{
    min-width: 120px; text-align: center; padding: 12px 16px; border-radius: 14px;
    background: rgba(0,0,0,0.4); border: 1px solid rgba(245,196,81,0.35);
  }}
  .conf-val {{ font-size: 30px; font-weight: 800; color: #f5c451; }}
  .conf-lbl {{ font-size: 11px; color: #9ca3af; text-transform: uppercase; }}
  .synth {{
    background: #10121c; border: 1px solid rgba(245,196,81,0.22); border-radius: 14px;
    padding: 18px; margin-bottom: 20px;
  }}
  .synth h2 {{ margin: 0 0 10px; font-size: 13px; color: #f5c451; text-transform: uppercase; letter-spacing: 0.08em; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; }}
  .node {{
    background: #10121c; border: 1px solid rgba(255,255,255,0.09); border-radius: 14px; padding: 16px;
  }}
  .node.winner {{ border-color: rgba(245,196,81,0.65); box-shadow: 0 0 24px rgba(245,196,81,0.12); }}
  .node.pruned {{ opacity: 0.58; border-style: dashed; }}
  .node-head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; margin-bottom: 8px; }}
  .node-title {{ font-weight: 700; font-size: 15px; color: #fff; }}
  .node-strat {{ font-size: 12px; color: #9ca3af; }}
  .badges {{ display: flex; gap: 6px; align-items: center; flex-wrap: wrap; justify-content: flex-end; }}
  .score {{ font-weight: 800; font-size: 14px; color: #f5c451; }}
  .pill {{ font-size: 10px; padding: 2px 8px; border-radius: 999px; background: rgba(124,108,255,0.2); color: #c4b5fd; font-weight: 700; }}
  .v-ok {{ font-size: 10px; padding: 2px 8px; border-radius: 999px; background: rgba(16,185,129,0.2); color: #34d399; font-weight: 700; }}
  .v-fail {{ font-size: 10px; padding: 2px 8px; border-radius: 999px; background: rgba(239,68,68,0.2); color: #f87171; font-weight: 700; }}
  .axes {{ display: flex; gap: 10px; flex-wrap: wrap; font-size: 11px; color: #9ca3af; margin-bottom: 10px; }}
  pre {{ white-space: pre-wrap; word-break: break-word; font-family: inherit; margin: 0; font-size: 13px; color: #d1d5db; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <div class="kicker">Celestia Tree-of-Thought Best-of-N Reasoner</div>
      <h1>{esc(problem)}</h1>
    </div>
    <div class="conf">
      <div class="conf-val">{int(confidence)}%</div>
      <div class="conf-lbl">Confidence</div>
    </div>
  </div>

  <div class="synth">
    <h2>Winning Synthesis ({esc(winner_id)})</h2>
    <pre>{esc(synthesis_md)}</pre>
  </div>

  <div class="grid">
    {''.join(cards)}
  </div>
</div>
</body>
</html>"""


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
    if raw_gear:
        eff_gear = raw_gear
    elif rec_gear:
        eff_gear = rec_gear
    else:
        eff_gear = "branch_and_critic" if (depth is None or int(depth) >= 2) else "verify"

    defaults_by_gear: dict[str, tuple[int, int, bool]] = {
        "reflex": (2, 1, False),
        "verify": (2, 1, True),
        "branch_and_critic": (3, 2, True),
    }
    def_b, def_d, def_v = defaults_by_gear.get(eff_gear, (3, 2, True))
    params = esc_block.get("celestia_params") if isinstance(esc_block.get("celestia_params"), Mapping) else {}
    raw_b = params.get("branches", def_b) if branches is None else branches
    raw_d = params.get("depth", def_d) if depth is None else depth
    raw_v = params.get("verify_code", def_v) if verify_code is None else verify_code
    plan = {
        "gear": eff_gear,
        "branches": max(2, min(4, int(raw_b))),
        "depth": max(1, min(3, int(raw_d))),
        "verify_code": bool(raw_v),
    }
    return failure_aware_reasoner.apply_avoidance_rules_to_compute_plan(
        plan,
        avoidance_rules=avoidance_rules,
        tool_errors=tool_errors,
        autopsy_engine=autopsy_engine,
        mark_rules_injected=mark_rules_injected,
        problem=problem,
        explicit_gear=compute_gear,
        explicit_branches=branches,
        explicit_depth=depth,
        explicit_verify_code=verify_code,
    )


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
        pending_errors: list[Mapping[str, Any] | str] = list(self._captured_tool_errors)
        self._captured_tool_errors.clear()
        if tool_errors:
            pending_errors.extend(tool_errors)
        ws_root = Path(workspace_path) if workspace_path else PROJECT_ROOT
        eff_escalator = escalator if escalator is not None else self._escalator
        eff_streak = max(int(error_streak or 0), len(pending_errors))
        claim_gate = claim_verifier_celestia_reasoner_synapse.gate_compute_plan(
            problem=str(problem or ""),
            draft_text=draft_text,
            repo_root=ws_root,
            task_kind=task_kind,
            error_streak=eff_streak,
            failure_rate=failure_rate,
            failure_samples=failure_samples,
            explicit_gear=compute_gear,
            route_recommendation=route_recommendation,
            escalator=eff_escalator,
        )
        gated_route_rec = (
            claim_gate.route_override
            if claim_gate.route_override is not None
            else route_recommendation
        )
        cognition = self._cognition_synapse.maybe_escalate_and_verify(
            problem=str(problem or ""),
            draft_text=draft_text,
            task_kind=task_kind,
            error_streak=eff_streak,
            failure_rate=failure_rate,
            failure_samples=failure_samples,
            explicit_gear=compute_gear,
            route_recommendation=gated_route_rec,
            repo_root=ws_root,
            escalator=eff_escalator,
            record_voi=record_voi,
        )
        eff_route_rec = gated_route_rec
        if compute_gear is None and gated_route_rec is None and str(problem or "").strip():
            eff_route_rec = {
                "compute_escalation": {
                    "gear": cognition.gear,
                    "celestia_params": cognition.celestia_params,
                }
            }
        plan = resolve_compute_plan(
            compute_gear=compute_gear,
            route_recommendation=eff_route_rec,
            branches=branches,
            depth=depth,
            verify_code=verify_code,
            tool_errors=pending_errors,
            autopsy_engine=self._autopsy,
            mark_rules_injected=mark_rules_injected,
            problem=str(problem or ""),
        )
        belief_ledger = self._belief_ledger
        eff_topic = str(problem or f"compute_plan:{plan['gear']}").strip()
        ast_edges: list[dict[str, Any]] = []
        if hypotheses:
            for h in hypotheses:
                reg = belief_ledger.register_hypothesis_edge(
                    topic=str(h.get("topic") or eff_topic),
                    hypothesis_id=str(h.get("hypothesis_id") or ""),
                    caller=str(h.get("caller") or ""),
                    callee=str(h.get("callee") or ""),
                    source_file=str(h.get("source_file") or ""),
                    line_no=int(h.get("line_no") or 0),
                    code_snippet=str(h.get("code_snippet") or ""),
                    statement=str(h.get("statement") or ""),
                    workspace_root=ws_root,
                    record_evidence=bool(h.get("record_evidence", False)),
                )
                ast_edges.extend(reg["edges"])
        else:
            reg = belief_ledger.register_hypothesis_edge(
                topic=eff_topic,
                hypothesis_id=f"plan:{plan['gear']}",
                caller="CelestiaReasoner.resolve_compute_plan",
                callee=f"compute_gear.{plan['gear']}",
                source_file="core/celestia_reasoner.py",
                workspace_root=ws_root,
                record_evidence=False,
            )
            ast_edges.extend(reg["edges"])
        plan["ast_belief_edges"] = ast_edges
        plan["entropy"] = cognition.entropy
        plan["adjusted_draft"] = cognition.adjusted_draft
        plan["claim_verification_passed"] = cognition.falsified_claims == 0
        plan["claim_summary"] = cognition.claim_summary
        plan["cognition_verification"] = cognition.to_dict()
        claim_audit = verify_reasoner_claims(draft_text, repo_root=ws_root)
        plan["claim_findings"] = [f.to_dict() for f in claim_audit.findings]
        plan["falsified_claims"] = [f.to_dict() for f in claim_audit.falsified]
        plan["claim_audit"] = claim_audit.to_dict()
        plan["claim_gate"] = claim_gate.to_dict()
        if not claim_gate.passed:
            plan["claim_verification_passed"] = False
            if not plan.get("claim_summary") or plan["claim_summary"] == "Skipped claim verification.":
                plan["claim_summary"] = claim_gate.summary
        if not claim_audit.passed:
            plan["claim_verification_passed"] = False
            if not plan.get("claim_summary") or plan["claim_summary"] == "Skipped claim verification.":
                plan["claim_summary"] = claim_audit.summary
        return plan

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
        )
        self._emit(self._bus, "celestia.bughunt.completed", report, priority=Priority.NORMAL)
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

            refine_block = f"\n\nRefine & strengthen this leading hypothesis:\n{parent_context}" if parent_context else ""
            prompt = (
                f"[CELESTIA TREE-OF-THOUGHT — Strategy: {strategy_name} | Depth {depth}]\n"
                f"Guidance: {strategy_hint}\n"
                f"Problem: {problem}{refine_block}\n\n"
                "Respond with JSON: "
                '{"title": "short title", "proposal": "detailed solution", "code_snippet": "optional runnable python assert check", '
                '"scores": {"correctness": 0-100, "completeness": 0-100, "elegance": 0-100, "edge_cases": 0-100}}'
            )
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

        return {
            "title": f"{strategy_name} (Depth {depth})",
            "proposal": f"[{strategy_name}] {strategy_hint} Applied to: {problem}",
            "scores": {"correctness": 78, "completeness": 76, "elegance": 80, "edge_cases": 75},
        }

    @staticmethod
    def _score_branch(raw_scores: Any, verification_ok: bool | None) -> tuple[float, dict[str, int]]:
        sc_map = raw_scores if isinstance(raw_scores, Mapping) else {}
        axes = {
            "correctness": max(0, min(100, int(sc_map.get("correctness", 75) or 75))),
            "completeness": max(0, min(100, int(sc_map.get("completeness", 74) or 74))),
            "elegance": max(0, min(100, int(sc_map.get("elegance", 76) or 76))),
            "edge_cases": max(0, min(100, int(sc_map.get("edge_cases", 72) or 72))),
        }
        base = (axes["correctness"] * 0.35) + (axes["completeness"] * 0.25) + (axes["elegance"] * 0.15) + (axes["edge_cases"] * 0.25)
        if verification_ok is True:
            base = min(100.0, base + 12.0)
        elif verification_ok is False:
            base = max(0.0, base - 20.0)
        return round(base, 2), axes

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
        selected_strats = _STRATEGIES[:n_branches]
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
            snippet = _extract_python_snippet(proposal, str(raw.get("code_snippet") or ""))
            avoidance_hits = (
                [h["rule_id"] for h in self._autopsy.test_candidate(f"{proposal}\n{snippet}")]
                if avoidance_rules
                else []
            )
            ver_ok: bool | None = None
            ver_out = ""
            if eff_verify_code and snippet:
                ver_ok, ver_out = await asyncio.to_thread(_run_python_snippet_sync, snippet)
                if ver_ok is False:
                    self._captured_tool_errors.append({"tool": "python_verify", "error": ver_out})
            score, axes = self._score_branch(raw.get("scores"), ver_ok)
            node_obj = {
                "id": nid,
                "parent_id": parent_id,
                "depth": d,
                "title": str(raw.get("title") or s_name).strip(),
                "strategy": s_name,
                "proposal": proposal,
                "code_snippet": snippet,
                "score": score,
                "scores": axes,
                "pruned": False,
                "avoidance_hits": avoidance_hits,
                "verification_ok": ver_ok,
                "verification_output": ver_out,
            }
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
        ranked_d1 = sorted(d1_nodes, key=lambda x: x["score"], reverse=True)
        for weak in ranked_d1[max(1, len(ranked_d1) - 1) :]:
            weak["pruned"] = True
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
            if refined["score"] >= best_node["score"]:
                best_node = refined
            else:
                refined["pruned"] = True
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
        confidence = max(10, min(100, int(round(best_node["score"]))))
        synthesis_md = (
            f"### Winning Branch: {best_node['title']} (`{best_node['id']}`, score {best_node['score']}/100)\n\n"
            f"{final_proposal}"
        )
        if best_node["verification_ok"] is True:
            synthesis_md += f"\n\n**Verified Python Probe:** Passed (`{best_node['verification_output'][:200]}`)"
        if claim_ver.draft_verified and claim_ver.claim_summary:
            synthesis_md += f"\n\n**Claim Verification:** {claim_ver.claim_summary}"

        html_report = _render_reasoning_tree_html(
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
        voi_flipped = (
            (best_node["id"] != baseline["id"])
            or (best_node["verification_ok"] is True and baseline["verification_ok"] is not True)
            or (best_node["score"] > baseline["score"] + 1.0)
            or claim_ver.draft_mutated
            or claim_guard.mutated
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
        }
        if bughunt_investigator.has_traceback(clean_problem):
            result["bughunt_investigation"] = bughunt_investigator.investigate_failure(
                eff_ws or PROJECT_ROOT,
                traceback_text=clean_problem,
                belief_graph=eff_belief_graph,
            )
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


def register_celestia_reasoner_tools(registry: ToolRegistry, reasoner: CelestiaReasoner | None = None) -> None:
    """Register `celestia_reason` (`ToolTier.READ_ONLY`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> CelestiaReasoner:
        if reasoner is not None:
            return reasoner
        if ctx.state is not None:
            cand = getattr(ctx.state, "celestia_reasoner", None)
            if isinstance(cand, CelestiaReasoner):
                return cand
        return CelestiaReasoner(brain=ctx.brain, bus=ctx.bus)

    async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        problem = str(args.get("problem") or "").strip()
        if not problem:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "problem is required."}), summary="empty problem")
        eng = _resolve(ctx)
        route_rec: dict[str, Any] | None = None
        tel_escalator: compute_escalator.ComputeEscalator | None = None
        if ctx.state is not None:
            tel = getattr(ctx.state, "telemetry_engine", None)
            if tel is not None and hasattr(tel, "recommend_route"):
                route_rec = await asyncio.to_thread(tel.recommend_route, problem)
                tel_escalator = getattr(tel, "_escalator", None)
        res = await eng.reason(
            problem,
            branches=int(args["branches"]) if args.get("branches") is not None else None,
            depth=int(args["depth"]) if args.get("depth") is not None else None,
            verify_code=bool(args["verify_code"]) if args.get("verify_code") is not None else None,
            workspace_path=ctx.active_workspace_path,
            brain=ctx.brain,
            bus=ctx.bus,
            on_artifact=ctx.on_artifact,
            thread_id=ctx.thread_id,
            route_recommendation=route_rec,
            escalator=tel_escalator,
        )
        compact = {k: v for k, v in res.items() if k != "html_report"}
        compact["html_published"] = True
        return ToolResult(
            ok=True,
            output=json.dumps(compact, ensure_ascii=False),
            summary=f"celestia_reason winner={res['winner_id']} conf={res['confidence']}%",
        )

    registry.register(
        ToolSpec(
            name="celestia_reason",
            description=(
                "Run Celestia's Tree-of-Thought Best-of-N Reasoner: expands orthogonal hypotheses in parallel, "
                "verifies Python snippets in subprocess isolation, prunes weak branches, refines the winner, "
                "and publishes an interactive Reasoning Tree Visualizer HTML Canvas."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "problem": {"type": "string", "description": "Complex engineering, algorithmic, or architectural problem."},
                    "branches": {"type": "integer", "description": "Parallel hypothesis branches (2-4, default 3)."},
                    "depth": {"type": "integer", "description": "Refinement depth (1-3, default 2)."},
                    "verify_code": {"type": "boolean", "description": "Execute extracted Python snippets to verify correctness (default true)."},
                },
                "required": ["problem"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle,
            source="builtin",
            worker_allowed=True,
        )
    )
