"""Event-driven synapse bridging CouncilEngine & council tools to the BeliefGraph AST ledger."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import logging
from pathlib import Path
import re
from typing import Any

from core.belief_graph import BeliefGraph, DEFAULT_BELIEF_DB_PATH, Hypothesis
from core.cognition.belief_ledger_synapse import BeliefLedgerSynapse, extract_ast_call_edges
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("kiri.synapses.council_belief")

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]{4,}")
_STOP_WORDS: frozenset[str] = frozenset({
    "this", "that", "with", "from", "have", "were", "will", "would", "could", "should",
    "into", "over", "under", "about", "after", "before", "when", "what", "where", "which",
    "while", "then", "than", "them", "they", "their", "there", "these", "those", "does",
    "done", "make", "made", "need", "needs", "using", "used", "only", "also", "some",
    "more", "most", "very", "just", "core", "file", "code", "data", "none", "true", "false",
})
_VALID_STATUSES: frozenset[str] = frozenset({"active", "supported", "disproven"})


def _tokenize(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(str(text or "")) if t.lower() not in _STOP_WORDS}


def _classify_stance(hyp: Hypothesis, ast_edge_count: int, grounded_edge_count: int) -> str:
    if hyp.status == "disproven":
        return "disproven_reject"
    if hyp.status == "supported" and hyp.confidence >= 0.75 and (grounded_edge_count >= 1 or hyp.support_count >= 2):
        return "verified_lead"
    if hyp.confidence >= 0.65 and ast_edge_count == 0 and hyp.support_count < 2:
        return "ungrounded_claim"
    if hyp.support_count > 0 and hyp.refute_count > 0:
        return "contested"
    return "open_inquiry"


def _emit_bus_event(bus: Any, topic: str, payload: dict[str, Any]) -> None:
    if bus is None:
        return
    try:
        from core.bus import Event, Priority

        bus.emit_nowait(Event(topic=topic, payload=payload, source="council_belief_synapse", priority=Priority.LOW))
    except Exception as exc:
        logger.warning("CouncilBeliefSynapse failed to emit %s: %s", topic, exc)


class CouncilBeliefSynapse:
    """Meta-governance bridge connecting Council deliberations to BeliefGraph & AST call-graph edges."""

    def __init__(
        self,
        *,
        belief_graph: BeliefGraph | None = None,
        ledger: BeliefLedgerSynapse | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        if ledger is not None:
            self._ledger = ledger
            self._belief_graph = belief_graph if belief_graph is not None else ledger._belief_graph
            self._db_path = Path(self._belief_graph._db_path)
        elif belief_graph is not None:
            self._belief_graph = belief_graph
            self._ledger = BeliefLedgerSynapse(belief_graph=belief_graph)
            self._db_path = Path(belief_graph._db_path)
        else:
            eff_db = Path(db_path) if db_path is not None else DEFAULT_BELIEF_DB_PATH
            self._belief_graph = BeliefGraph(db_path=eff_db)
            self._ledger = BeliefLedgerSynapse(belief_graph=self._belief_graph)
            self._db_path = eff_db

        self.total_queries = 0
        self.total_deliberations_recorded = 0
        self.total_governance_checks = 0

    def _enrich_hypothesis(self, hyp: Hypothesis, *, include_ast_edges: bool) -> dict[str, Any]:
        edges = self._ledger.list_hypothesis_edges(topic=hyp.topic, hypothesis_id=hyp.id, limit=50) if include_ast_edges else []
        edge_count = len(edges)
        grounded_count = sum(1 for e in edges if bool(e.get("grounded")))
        item = hyp.to_dict()
        item.update({
            "evidence_count": len(self._belief_graph.list_evidence(hyp.id)),
            "ast_edge_count": edge_count,
            "grounded_edge_count": grounded_count,
            "grounding_ratio": round(grounded_count / edge_count, 4) if edge_count > 0 else 0.0,
            "governance_stance": _classify_stance(hyp, edge_count, grounded_count),
        })
        if include_ast_edges:
            item["ast_edges"] = edges[:12]
        return item

    def query_hypotheses(
        self,
        *,
        topic: str | None = None,
        hypothesis_id: str | None = None,
        include_disproven: bool = True,
        include_ast_edges: bool = True,
        status_filter: str = "",
        min_confidence: float = 0.0,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Query BeliefGraph hypotheses enriched with AST call-graph grounding and governance stances."""
        eff_limit = max(1, min(100, int(limit)))
        clean_hid = str(hypothesis_id or "").strip()
        clean_topic = " ".join(str(topic or "").split()).strip() or None
        clean_status = str(status_filter or "").strip().lower()
        if clean_status and clean_status not in _VALID_STATUSES:
            clean_status = ""
        try:
            conf_floor = max(0.0, min(1.0, float(min_confidence)))
        except (TypeError, ValueError):
            conf_floor = 0.0

        if clean_hid:
            single = self._belief_graph.get_hypothesis(clean_hid)
            raw_hyps = [single] if single is not None else []
        else:
            raw_hyps = self._belief_graph.rank_hypotheses(topic=clean_topic, include_disproven=bool(include_disproven), limit=eff_limit)

        filtered = [
            h for h in raw_hyps
            if (include_disproven or h.status != "disproven")
            and (not clean_status or h.status == clean_status)
            and h.confidence >= conf_floor
        ]
        enriched = [self._enrich_hypothesis(h, include_ast_edges=bool(include_ast_edges)) for h in filtered]
        total = len(enriched)
        summary = {
            "total_hypotheses": total,
            "active_count": sum(1 for i in enriched if i["status"] == "active"),
            "supported_count": sum(1 for i in enriched if i["status"] == "supported"),
            "disproven_count": sum(1 for i in enriched if i["status"] == "disproven"),
            "grounded_hypothesis_count": sum(1 for i in enriched if int(i["grounded_edge_count"]) > 0),
            "mean_confidence": round(sum(float(i["confidence"]) for i in enriched) / total, 4) if total else 0.0,
            "total_ast_edges": sum(int(i["ast_edge_count"]) for i in enriched),
            "total_grounded_edges": sum(int(i["grounded_edge_count"]) for i in enriched),
            "leading_hypothesis_id": enriched[0]["id"] if enriched else None,
        }
        self.total_queries += 1
        return {"ok": True, "topic": clean_topic or (enriched[0]["topic"] if clean_hid and enriched else ""), "summary": summary, "hypotheses": enriched}

    def build_epistemic_context(self, question: str, *, limit: int = 6) -> dict[str, Any]:
        """Match prior hypotheses (exact topic or token overlap) and format a concise prompt block."""
        clean_q = " ".join(str(question or "").split()).strip()
        cap = max(1, min(20, int(limit)))
        if not clean_q:
            return {"matched_count": 0, "disproven_count": 0, "grounded_edges": 0, "hypotheses": [], "context_block": ""}

        matched = list(self._belief_graph.rank_hypotheses(topic=clean_q, include_disproven=True, limit=cap))
        if not matched:
            q_tokens = _tokenize(clean_q)
            if q_tokens:
                scored = [
                    (len(q_tokens & _tokenize(f"{h.topic} {h.title} {h.statement}")), h.confidence, h)
                    for h in self._belief_graph.rank_hypotheses(topic=None, include_disproven=True, limit=40)
                ]
                scored = [s for s in scored if s[0] >= 1]
                scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
                matched = [item[2] for item in scored[:cap]]

        enriched = [self._enrich_hypothesis(h, include_ast_edges=True) for h in matched]
        if not enriched:
            return {"matched_count": 0, "disproven_count": 0, "grounded_edges": 0, "hypotheses": [], "context_block": ""}

        lines = ["[EPISTEMIC BELIEF LEDGER CONTEXT — PRIOR HYPOTHESES]"]
        disproven_count = 0
        grounded_edges = 0
        for item in enriched:
            if item["status"] == "disproven":
                disproven_count += 1
            grounded_edges += int(item["grounded_edge_count"])
            line = (
                f"- [{item['status'].upper()} | {item['governance_stance']} | conf={item['confidence']:.2f} "
                f"| ast_grounded={item['grounded_edge_count']}/{item['ast_edge_count']}] "
                f"{item.get('title') or item['id']}: {str(item['statement'])[:140]}"
            )
            if item.get("falsification_reason"):
                line += f" (falsified: {str(item['falsification_reason'])[:100]})"
            lines.append(line)

        return {"matched_count": len(enriched), "disproven_count": disproven_count, "grounded_edges": grounded_edges, "hypotheses": enriched, "context_block": "\n".join(lines)}

    def record_deliberation_outcome(
        self,
        *,
        question: str,
        delib_id: str,
        mode: str,
        agreement_score: int,
        consensus_md: str,
        seat_outputs: Sequence[Mapping[str, Any]],
        claim_verification: Mapping[str, Any] | None = None,
        workspace_root: Path | str | None = None,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Persist council seat proposals, consensus verdict, and AST call-graph edges to the ledger."""
        topic = " ".join(str(question or "").split()).strip() or "general"
        seat_hyp_ids: list[str] = []
        ast_edges_total = 0
        grounded_total = 0

        for seat in seat_outputs:
            seat_id = str(seat.get("seat_id") or "seat")
            proposal = str(seat.get("proposal") or "").strip()
            if not proposal:
                continue
            hyp = self._belief_graph.add_hypothesis(
                topic=topic, statement=proposal[:1200], title=f"Seat: {seat.get('name') or seat_id}",
                prior=0.55 if seat_id == "skeptic" else 0.50, source_run_id=delib_id,
                metadata={"kind": "council_seat", "seat_id": seat_id, "mode": mode},
            )
            seat_hyp_ids.append(hyp.id)
            edge_res = self._ledger.register_hypothesis_edge(
                topic=topic, hypothesis_id=hyp.id, code_snippet=proposal,
                statement=proposal, workspace_root=workspace_root, record_evidence=True,
            )
            ast_edges_total += int(edge_res.get("edges_recorded", 0))
            grounded_total += int(edge_res.get("grounded_edges", 0))

        eff_score = max(0, min(100, int(agreement_score)))
        consensus_text = str(consensus_md or f"Consensus on: {topic}").strip()[:2000]
        consensus_hyp = self._belief_graph.add_hypothesis(
            topic=topic, statement=consensus_text, title=f"Council Consensus ({mode})",
            prior=round(max(0.25, min(0.75, eff_score / 100.0)), 4), source_run_id=delib_id,
            metadata={"kind": "council_consensus", "mode": mode, "agreement_score": eff_score},
        )
        if eff_score >= 75:
            self._belief_graph.record_evidence(consensus_hyp.id, polarity="support", weight=round(0.4 + 0.5 * ((eff_score - 75) / 25.0), 4), source="council_agreement", summary=f"Council reached {eff_score}% agreement in {mode} mode.")
        elif eff_score < 50:
            self._belief_graph.record_evidence(consensus_hyp.id, polarity="refute", weight=round(0.4 + 0.5 * ((50 - eff_score) / 50.0), 4), source="council_agreement", summary=f"Low council agreement ({eff_score}%) in {mode} mode.")

        if isinstance(claim_verification, Mapping):
            falsified = list(claim_verification.get("falsified") or ())
            if claim_verification.get("passed") is False and falsified:
                self._belief_graph.record_evidence(consensus_hyp.id, polarity="refute", weight=round(min(1.6, 0.5 + 0.35 * len(falsified)), 4), source="claim_verifier", is_falsifier=(len(falsified) >= 2), summary=f"Claim verifier flagged {len(falsified)} unverified citation(s).")
            elif claim_verification.get("passed") is True and (vc := int(claim_verification.get("verified_count") or 0)) > 0:
                self._belief_graph.record_evidence(consensus_hyp.id, polarity="support", weight=round(min(0.8, 0.25 + 0.1 * vc), 4), source="claim_verifier", summary=f"Claim verifier confirmed {vc} disk/AST citation(s).")

        c_edge_res = self._ledger.register_hypothesis_edge(
            topic=topic, hypothesis_id=consensus_hyp.id, code_snippet=consensus_text,
            statement=consensus_text, workspace_root=workspace_root, record_evidence=True,
        )
        ast_edges_total += int(c_edge_res.get("edges_recorded", 0))
        grounded_total += int(c_edge_res.get("grounded_edges", 0))
        ls = self._belief_graph.summarize_topic(topic, limit=20)
        outcome = {
            "topic": topic, "delib_id": delib_id, "consensus_hypothesis_id": consensus_hyp.id,
            "seat_hypothesis_ids": seat_hyp_ids, "ast_edges_recorded": ast_edges_total,
            "grounded_edges": grounded_total,
            "ledger_summary": {"total_hypotheses": ls["total_hypotheses"], "supported_count": ls["supported_count"], "disproven_count": ls["disproven_count"]},
        }
        self.total_deliberations_recorded += 1
        _emit_bus_event(bus, "synapse.council_belief.recorded", outcome)
        return outcome

    def govern_proposal(self, proposal: Mapping[str, Any], *, workspace_root: Path | str | None = None) -> dict[str, Any]:
        """Cross-check a proposal against disproven beliefs and disk AST call edges."""
        title = str(proposal.get("title") or "").strip()
        slug = str(proposal.get("slug") or "").strip()
        p_tokens = _tokenize(f"{title} {slug.replace('-', ' ')} {proposal.get('problem_statement') or ''}")
        exact_topic = title or slug
        matched = list(self._belief_graph.rank_hypotheses(topic=exact_topic, include_disproven=True, limit=20)) if exact_topic else []
        seen_ids = {h.id for h in matched}
        if p_tokens:
            for h in self._belief_graph.rank_hypotheses(topic=None, include_disproven=True, limit=50):
                if h.id not in seen_ids and len(p_tokens & _tokenize(f"{h.topic} {h.title} {h.statement}")) >= 2:
                    matched.append(h)
                    seen_ids.add(h.id)

        disproven = [h for h in matched if h.status == "disproven"]
        counter_args = [
            {
                "seat_id": "skeptic",
                "severity": "high" if (len(disproven) >= 2 or bool(h.falsification_reason)) else "medium",
                "category": "disproven_belief_conflict",
                "argument": f"Proposal overlaps disproven hypothesis '{h.title or h.id}': {h.falsification_reason or f'Previously disproven (confidence={h.confidence:.2f})'}",
                "mitigation": "Address the prior falsification evidence or narrow scope away from the disproven premise.",
            }
            for h in disproven[:4]
        ]

        grounded_ast_edges = 0
        if workspace_root is not None:
            root = Path(workspace_root).resolve()
            if root.is_dir():
                for raw_rel in proposal.get("files_in_scope") or ():
                    rel = str(raw_rel).replace("\\", "/").strip()
                    if rel.endswith(".py"):
                        target = (root / rel).resolve()
                        if target.is_relative_to(root) and target.is_file():
                            grounded_ast_edges += sum(1 for e in extract_ast_call_edges(file_path=target, rel_path=rel, max_edges=25)["edges"] if e.get("grounded"))

        risk_delta = round(min(0.56, sum(0.28 if c["severity"] == "high" else 0.14 for c in counter_args)), 3)
        self.total_governance_checks += 1
        return {"matched_hypotheses": len(matched), "disproven_conflicts": len(disproven), "grounded_ast_edges": grounded_ast_edges, "counter_arguments": counter_args, "epistemic_risk_delta": risk_delta}


def register_council_belief_tools(registry: ToolRegistry, resolve_engine: Callable[[ToolContext], Any]) -> None:
    """Register `council_query_beliefs` on `ToolRegistry`."""

    async def _handle_query(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        res = resolve_engine(ctx).query_belief_hypotheses(
            topic=str(args.get("topic") or "").strip() or None,
            hypothesis_id=str(args.get("hypothesis_id") or "").strip() or None,
            include_disproven=bool(args.get("include_disproven", True)),
            include_ast_edges=bool(args.get("include_ast_edges", True)),
            status_filter=str(args.get("status") or "").strip().lower(),
            min_confidence=float(args.get("min_confidence") or 0.0),
            limit=int(args.get("limit") or 20),
        )
        s = res["summary"]
        return ToolResult(
            ok=True, output=json.dumps(res, ensure_ascii=False),
            summary=f"belief ledger ({s['total_hypotheses']} hypotheses, {s['supported_count']} supported, {s['disproven_count']} disproven, {s['total_grounded_edges']} grounded AST edges)",
        )

    registry.register(ToolSpec(
        name="council_query_beliefs",
        description="Query the SQLite BeliefGraph hypothesis ledger and linked AST call-graph edges for council-driven epistemic meta-governance, filtering by topic, hypothesis_id, status, or confidence.",
        parameters={
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Optional exact topic filter."},
                "hypothesis_id": {"type": "string", "description": "Optional specific hypothesis ID lookup."},
                "status": {"type": "string", "enum": sorted(_VALID_STATUSES), "description": "Optional status filter."},
                "include_disproven": {"type": "boolean", "description": "Include disproven hypotheses (default true)."},
                "include_ast_edges": {"type": "boolean", "description": "Include linked AST call-graph edges (default true)."},
                "min_confidence": {"type": "number", "description": "Minimum confidence threshold [0.0, 1.0]."},
                "limit": {"type": "integer", "description": "Maximum hypotheses to return (default 20)."},
            },
        },
        tier=ToolTier.READ_ONLY, handler=_handle_query, source="builtin", worker_allowed=True,
    ))
