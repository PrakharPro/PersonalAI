from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import html
import json
import logging
from pathlib import Path
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.cognition import claim_verifier, memory_consolidation
from core.synapses import council_rem_consolidation_sibling
from core.synapses.council_belief_synapse import CouncilBeliefSynapse, register_council_belief_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.council")

VALID_COUNCIL_MODES: tuple[str, ...] = ("consensus", "adversarial", "code_audit")


@dataclass(frozen=True, slots=True)
class CouncilSeat:
    seat_id: str
    name: str
    perspective: str
    model_tier: str  # "deep" | "agent" | "fast"
    effort: str
    provider: str = ""
    model: str = ""
    system_prompt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "name": self.name,
            "perspective": self.perspective,
            "model_tier": self.model_tier,
            "effort": self.effort,
            "provider": self.provider,
            "model": self.model,
        }


DEFAULT_COUNCIL_SEATS: tuple[CouncilSeat, ...] = (
    CouncilSeat(
        seat_id="architect",
        name="Architect (Deep)",
        perspective="First-principles architecture, scalability, interfaces, and long-term correctness",
        model_tier="deep",
        effort="high",
        system_prompt="Think from first principles as a Principal Architect. Prioritize clean boundaries, invariants, and long-term leverage.",
    ),
    CouncilSeat(
        seat_id="pragmatist",
        name="Pragmatist (Agent)",
        perspective="Execution velocity, simplicity, operational reliability, and minimal blast radius",
        model_tier="agent",
        effort="medium",
        system_prompt="Think as a Pragmatic Staff Engineer. Optimize for shipping quickly, keeping complexity low, and avoiding over-engineering.",
    ),
    CouncilSeat(
        seat_id="skeptic",
        name="Skeptic (Critic)",
        perspective="Adversarial risk analysis, edge cases, failure modes, and hidden assumptions",
        model_tier="deep",
        effort="high",
        system_prompt="Think as an Adversarial Reviewer & Red-Teamer. Hunt for race conditions, subtle bugs, cost traps, and invalid assumptions.",
    ),
)

SeatRunnerFn = Callable[[CouncilSeat, str, str], Awaitable[str]]


def _markdown_to_safe_html(md_text: str) -> str:
    """Convert basic Markdown into escaped, safe HTML without relying on external libraries."""
    import re as _re

    raw = str(md_text or "").replace("\r\n", "\n")
    parts: list[str] = []
    pos = 0
    fence_re = _re.compile(r"```([a-zA-Z0-9_-]*)\n([\s\S]*?)```")

    def _inline(s: str) -> str:
        out = html.escape(s)
        out = _re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
        out = _re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
        out = _re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", out)
        return out

    def _render_block(block: str) -> str:
        out_lines: list[str] = []
        in_ul = False
        in_ol = False

        def _close_lists() -> None:
            nonlocal in_ul, in_ol
            if in_ul:
                out_lines.append("</ul>")
                in_ul = False
            if in_ol:
                out_lines.append("</ol>")
                in_ol = False

        for line in block.split("\n"):
            st = line.strip()
            if not st:
                _close_lists()
                continue
            hm = _re.match(r"^(#{1,4})\s+(.*)$", st)
            if hm:
                _close_lists()
                lvl = min(4, max(2, len(hm.group(1)) + 1))
                out_lines.append(f"<h{lvl}>{_inline(hm.group(2))}</h{lvl}>")
                continue
            if st.startswith(">"):
                _close_lists()
                out_lines.append(f"<blockquote>{_inline(st[1:].strip())}</blockquote>")
                continue
            ulm = _re.match(r"^[-*]\s+(.*)$", st)
            if ulm:
                if in_ol:
                    out_lines.append("</ol>")
                    in_ol = False
                if not in_ul:
                    out_lines.append("<ul>")
                    in_ul = True
                out_lines.append(f"<li>{_inline(ulm.group(1))}</li>")
                continue
            olm = _re.match(r"^\d+\.\s+(.*)$", st)
            if olm:
                if in_ul:
                    out_lines.append("</ul>")
                    in_ul = False
                if not in_ol:
                    out_lines.append("<ol>")
                    in_ol = True
                out_lines.append(f"<li>{_inline(olm.group(1))}</li>")
                continue
            _close_lists()
            out_lines.append(f"<p>{_inline(st)}</p>")
        _close_lists()
        return "\n".join(out_lines)

    for m in fence_re.finditer(raw):
        if m.start() > pos:
            parts.append(_render_block(raw[pos : m.start()]))
        lang = html.escape(m.group(1) or "")
        code = html.escape(m.group(2).rstrip("\n"))
        parts.append(f'<pre class="code-fence" data-lang="{lang}"><code>{code}</code></pre>')
        pos = m.end()
    if pos < len(raw):
        parts.append(_render_block(raw[pos:]))
    return "\n".join(p for p in parts if p.strip())


def _render_decision_matrix_html(
    *,
    question: str,
    mode: str,
    agreement_score: int,
    consensus_md: str,
    key_agreements: Sequence[str],
    dissent_and_risks: Sequence[str],
    seat_outputs: Sequence[Mapping[str, Any]],
    critique_text: str,
    claim_verification: Mapping[str, Any] | None = None,
) -> str:
    esc = html.escape
    score_color = "#34d399" if agreement_score >= 75 else ("#fbbf24" if agreement_score >= 50 else "#f87171")

    seat_cards = []
    for s in seat_outputs:
        prov_badge = f"{s.get('provider') or 'active'} · {s.get('model') or s.get('model_tier', 'agent')}"
        seat_cards.append(
            f"""
            <div class="card">
              <div class="card-head">
                <div>
                  <div class="seat-name">{esc(str(s.get('name', s.get('seat_id', 'Seat'))))}</div>
                  <div class="seat-persp">{esc(str(s.get('perspective', '')))}</div>
                </div>
                <span class="pill">{esc(prov_badge)}</span>
              </div>
              <div class="prose seat-body">{_markdown_to_safe_html(str(s.get('proposal', '')))}</div>
            </div>
            """
        )

    agreements_li = "".join(f"<li>{esc(str(a))}</li>" for a in key_agreements) or "<li>No explicit agreements extracted.</li>"
    dissent_li = "".join(f"<li>{esc(str(d))}</li>" for d in dissent_and_risks) or "<li>No major dissent recorded.</li>"

    cv_card = ""
    if isinstance(claim_verification, Mapping):
        cv_passed = bool(claim_verification.get("passed", True))
        cv_falsified = list(claim_verification.get("falsified") or ())
        cv_badge = "VERIFIED" if cv_passed else f"GATED · {len(cv_falsified)} FALSIFIED"
        cv_color = "#34d399" if cv_passed else "#f87171"
        cv_summary = esc(str(claim_verification.get("summary") or ""))
        cv_items = "".join(
            f"<li><code>{esc(str(f.get('raw', '')))}</code> — {esc(str(f.get('reason', '')))}</li>"
            for f in cv_falsified[:8]
        )
        cv_list_html = f"<ul style=\"margin-top:8px;\">{cv_items}</ul>" if cv_items else ""
        cv_card = (
            f'<div class="card" style="margin-bottom:20px;border-color:{cv_color}55;">'
            f'<div class="card-head"><h2>Code-Fact Claim Verification</h2>'
            f'<span class="pill" style="background:{cv_color}22;color:{cv_color};">{esc(cv_badge)}</span></div>'
            f'<p style="margin:0;font-size:13px;color:#d1d5db;">{cv_summary}</p>{cv_list_html}</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Council Decision Matrix</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; padding: 28px; font-family: 'Inter', system-ui, -apple-system, sans-serif;
    background: #090a0f; color: #e5e7eb; line-height: 1.55;
  }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  .hero {{
    background: linear-gradient(135deg, rgba(124,108,255,0.16), rgba(16,185,129,0.08));
    border: 1px solid rgba(255,255,255,0.1); border-radius: 16px; padding: 22px 24px;
    display: flex; justify-content: space-between; align-items: center; gap: 20px; margin-bottom: 20px;
  }}
  .kicker {{ font-size: 11px; letter-spacing: 0.12em; text-transform: uppercase; color: #a5b4fc; font-weight: 600; }}
  h1 {{ margin: 6px 0 0; font-size: 20px; color: #fff; }}
  .score-box {{
    text-align: center; min-width: 120px; background: rgba(0,0,0,0.35);
    border: 1px solid rgba(255,255,255,0.12); border-radius: 14px; padding: 12px 16px;
  }}
  .score-val {{ font-size: 30px; font-weight: 800; color: {score_color}; }}
  .score-lbl {{ font-size: 11px; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.08em; }}
  .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 20px; }}
  .grid-3 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; margin-bottom: 20px; }}
  .card {{
    background: #11131c; border: 1px solid rgba(255,255,255,0.08);
    border-radius: 14px; padding: 16px 18px;
  }}
  .card h2 {{ margin: 0 0 10px; font-size: 14px; color: #c7d2fe; text-transform: uppercase; letter-spacing: 0.06em; }}
  .card-head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 10px; }}
  .seat-name {{ font-weight: 700; color: #fff; font-size: 15px; }}
  .seat-persp {{ font-size: 12px; color: #9ca3af; margin-top: 2px; }}
  .pill {{
    font-size: 11px; padding: 3px 9px; border-radius: 999px;
    background: rgba(124,108,255,0.18); color: #c4b5fd; white-space: nowrap;
  }}
  .prose {{ font-size: 13px; color: #d1d5db; line-height: 1.55; }}
  .prose h2, .prose h3, .prose h4 {{ margin: 10px 0 6px; font-size: 13.5px; color: #f3f4f6; text-transform: none; letter-spacing: normal; }}
  .prose p {{ margin: 6px 0; }}
  .prose ul, .prose ol {{ margin: 6px 0; padding-left: 18px; }}
  .prose li {{ margin-bottom: 4px; }}
  .prose code {{ background: rgba(255,255,255,0.08); padding: 1px 5px; border-radius: 4px; font-family: ui-monospace, SFMono-Regular, monospace; font-size: 12px; color: #e9d5ff; }}
  .prose pre.code-fence {{ background: #07080d; border: 1px solid rgba(255,255,255,0.1); border-radius: 8px; padding: 10px 12px; overflow-x: auto; margin: 8px 0; }}
  .prose pre.code-fence code {{ background: none; padding: 0; color: #d1d5db; }}
  .prose blockquote {{ border-left: 2px solid #818cf8; margin: 8px 0; padding: 2px 10px; color: #a5b4fc; }}
  pre {{
    white-space: pre-wrap; word-break: break-word; font-family: inherit;
    margin: 0; font-size: 13px; color: #d1d5db;
  }}
  ul {{ margin: 0; padding-left: 18px; font-size: 13px; color: #d1d5db; }}
  li {{ margin-bottom: 6px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <div class="kicker">Kiri Multi-Model Cognitive Council · {esc(mode.upper())}</div>
      <h1>{esc(question)}</h1>
    </div>
    <div class="score-box">
      <div class="score-val">{int(agreement_score)}%</div>
      <div class="score-lbl">Agreement</div>
    </div>
  </div>

  <div class="card" style="margin-bottom:20px;">
    <h2>Consensus Recommendation</h2>
    <div class="prose">{_markdown_to_safe_html(consensus_md)}</div>
  </div>
  {cv_card}

  <div class="grid-2">
    <div class="card">
      <h2>Key Agreements</h2>
      <ul>{agreements_li}</ul>
    </div>
    <div class="card">
      <h2>Dissent &amp; Risks</h2>
      <ul>{dissent_li}</ul>
    </div>
  </div>

  <div class="grid-3">
    {''.join(seat_cards)}
  </div>

  <div class="card">
    <h2>Round 2 Cross-Critique</h2>
    <div class="prose">{_markdown_to_safe_html(critique_text)}</div>
  </div>
</div>
</body>
</html>"""


class CouncilEngine:
    """Multi-Model Cognitive Council & Cross-Critique Deliberation Engine."""

    def __init__(
        self,
        *,
        brain: Any = None,
        bus: Any = None,
        belief_synapse: CouncilBeliefSynapse | None = None,
        belief_db_path: Path | str | None = None,
    ) -> None:
        self._brain = brain
        self._bus = bus
        self._belief_synapse = belief_synapse
        self._belief_db_path = belief_db_path
        self._history: list[dict[str, Any]] = []

    def get_belief_synapse(self) -> CouncilBeliefSynapse:
        if self._belief_synapse is None:
            self._belief_synapse = CouncilBeliefSynapse(db_path=self._belief_db_path)
        return self._belief_synapse

    def query_belief_hypotheses(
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
        return self.get_belief_synapse().query_hypotheses(
            topic=topic,
            hypothesis_id=hypothesis_id,
            include_disproven=include_disproven,
            include_ast_edges=include_ast_edges,
            status_filter=status_filter,
            min_confidence=min_confidence,
            limit=limit,
        )

    def list_deliberations(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(reversed(self._history[-max(1, int(limit)) :]))

    def decide(
        self,
        verdict: Mapping[str, Any],
        *,
        workspace_root: Path | str | None = None,
        bus: Any = None,
        belief_graph: Any = None,
        belief_db_path: Path | str | None = None,
        memory_store: Any = None,
        record_history: bool = True,
    ) -> dict[str, Any]:
        """Finalize a council verdict, consolidate claims via REM, and record history."""
        result = dict(verdict)
        if not result.get("verdict"):
            if bool(result.get("claim_gated")):
                result["verdict"] = "gated"
            else:
                try:
                    score = int(result.get("agreement_score", 70))
                except (TypeError, ValueError):
                    score = 70
                result["verdict"] = "approved" if score >= 70 else ("caution" if score >= 45 else "contested")
        eff_bus = bus if bus is not None else self._bus
        rem = council_rem_consolidation_sibling.consolidate_council_claims(
            result,
            prior_history=self._history,
            workspace_root=workspace_root,
            belief_graph=belief_graph,
            belief_db_path=belief_db_path,
            bus=eff_bus,
            memory_store=memory_store,
        )
        causal_edges = list(rem.get("causal_edges") or ())
        active_records = list(rem.get("active") or rem.get("active_claims") or ())
        superseded_records = list(rem.get("superseded") or rem.get("superseded_claims") or ())
        rem_summary = dict(rem.get("rem_summary") or {})
        stale_supersession: dict[str, Any] | None = None
        if superseded_records:
            sup_direct = memory_consolidation.supersede_stale_claims(
                superseded_records,
                workspace_root=workspace_root,
                belief_graph=belief_graph,
                belief_db_path=belief_db_path,
                belief_topic=str(rem.get("topic") or ""),
            )
            stale_supersession = {
                "superseded_count": int(sup_direct.get("superseded_count", len(superseded_records))),
                "superseded_ids": list(sup_direct.get("superseded_ids") or ()),
                "stats": dict(sup_direct.get("stats") or {}),
            }
        result["rem_consolidation"] = {
            **rem,
            "causal_edges": causal_edges,
            "active": active_records,
            "superseded": superseded_records,
            "rem_summary": rem_summary,
            "stale_claim_supersession": stale_supersession,
        }
        result["causal_rem_edges"] = causal_edges
        self._emit(
            eff_bus,
            "council.rem.consolidated",
            {
                "id": result.get("id"),
                "verdict": result.get("verdict"),
                "topic": rem.get("topic"),
                "causal_edges": causal_edges,
                "superseded_ids": list(rem.get("superseded_ids") or ()),
                "rem_summary": rem_summary,
                "belief_updates_count": len(rem.get("belief_updates") or ()),
            },
            priority=Priority.NORMAL,
        )
        if record_history:
            self._history.append({k: v for k, v in result.items() if k != "html_report"})
            self._history = self._history[-40:]
        return result

    @staticmethod
    def _emit(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="council", priority=priority)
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

    def _resolve_seats(self, brain: Any, custom_seats: Sequence[Any] | None = None) -> list[CouncilSeat]:
        if custom_seats:
            out: list[CouncilSeat] = []
            for idx, item in enumerate(custom_seats):
                if isinstance(item, CouncilSeat):
                    out.append(item)
                elif isinstance(item, Mapping):
                    out.append(
                        CouncilSeat(
                            seat_id=str(item.get("seat_id") or f"seat_{idx + 1}"),
                            name=str(item.get("name") or f"Seat {idx + 1}"),
                            perspective=str(item.get("perspective") or "General engineering analysis"),
                            model_tier=str(item.get("model_tier") or "agent"),
                            effort=str(item.get("effort") or "medium"),
                            provider=str(item.get("provider") or ""),
                            model=str(item.get("model") or ""),
                            system_prompt=str(item.get("system_prompt") or ""),
                        )
                    )
            if out:
                return out

        # Discover configured cloud providers on brain so multi-provider users get true cross-model diversity
        configured_providers: list[str] = []
        if brain is not None and hasattr(brain, "_ordered_cloud_providers"):
            try:
                raw_provs = list(brain._ordered_cloud_providers())
                configured_providers = [
                    str(item[0]).strip().lower()
                    if isinstance(item, (tuple, list)) and item
                    else str(item).strip().lower()
                    for item in raw_provs
                    if (item[0] if isinstance(item, (tuple, list)) and item else item)
                ]
            except Exception:
                configured_providers = []

        seats: list[CouncilSeat] = []
        for idx, base in enumerate(DEFAULT_COUNCIL_SEATS):
            prov = configured_providers[idx % len(configured_providers)] if configured_providers else ""
            model = ""
            if prov and brain is not None and hasattr(brain, "config"):
                try:
                    from core.providers import resolve_provider_tier_model

                    model = resolve_provider_tier_model(prov, tier=base.model_tier, brain_config=brain.config)
                except Exception:
                    model = ""
            seats.append(
                CouncilSeat(
                    seat_id=base.seat_id,
                    name=base.name,
                    perspective=base.perspective,
                    model_tier=base.model_tier,
                    effort=base.effort,
                    provider=prov,
                    model=model,
                    system_prompt=base.system_prompt,
                )
            )
        return seats

    async def _invoke_seat(
        self,
        seat: CouncilSeat,
        phase: str,
        prompt: str,
        *,
        brain: Any,
        seat_runner: SeatRunnerFn | None,
        workspace_path: str,
        delib_id: str,
    ) -> str:
        if seat_runner is not None:
            return str(await seat_runner(seat, phase, prompt) or "").strip()
        if brain is not None and hasattr(brain, "respond"):
            from core.brain import BrainContext

            resp = await brain.respond(
                prompt,
                context=BrainContext(
                    surface="chat_window",
                    thread_id=f"council_{delib_id}_{seat.seat_id}_{phase}",
                    workspace_path=workspace_path,
                    provider_override=seat.provider,
                    model_override=seat.model,
                    effort_override=seat.effort,
                    key_lane="auto",
                ),
                mode="tutor",
                is_user_reply=False,
            )
            return str(getattr(resp, "bubble", "") or getattr(resp, "raw_text", "")).strip()
        return f"[{seat.name} | {phase}] Structured perspective on: {prompt[:160]}"

    async def deliberate(
        self,
        question: str,
        *,
        mode: str = "consensus",
        seats: Sequence[Any] | None = None,
        workspace_path: str | None = None,
        brain: Any = None,
        seat_runner: SeatRunnerFn | None = None,
        bus: Any = None,
        on_artifact: Callable[[dict[str, Any]], Any] | None = None,
        thread_id: str = "default",
        belief_synapse: CouncilBeliefSynapse | None = None,
        record_beliefs: bool = True,
    ) -> dict[str, Any]:
        clean_q = str(question or "").strip()
        if not clean_q:
            raise ValueError("Council question must not be empty.")
        eff_mode = str(mode or "consensus").strip().lower()
        if eff_mode not in VALID_COUNCIL_MODES:
            eff_mode = "consensus"

        eff_brain = brain if brain is not None else self._brain
        eff_bus = bus if bus is not None else self._bus
        eff_ws = str(workspace_path or "").strip()
        delib_id = f"council_{uuid.uuid4().hex[:8]}"
        t0 = time.monotonic()

        active_seats = self._resolve_seats(eff_brain, seats)
        eff_syn = belief_synapse if belief_synapse is not None else (
            self._belief_synapse if self._belief_synapse is not None else (
                self.get_belief_synapse() if (record_beliefs and self._belief_db_path is not None) else None
            )
        )
        epistemic_ctx = eff_syn.build_epistemic_context(clean_q) if eff_syn is not None else {"context_block": ""}
        ctx_suffix = f"\n\n{epistemic_ctx['context_block']}" if epistemic_ctx.get("context_block") else ""

        # Round 1: Parallel Proposals
        self._emit(
            eff_bus,
            "council.progress",
            {
                "id": delib_id,
                "phase": "proposals",
                "mode": eff_mode,
                "seats": [s.to_dict() for s in active_seats],
                "message": f"Convening {len(active_seats)} council seats in parallel...",
            },
        )

        async def _propose(seat: CouncilSeat) -> dict[str, Any]:
            p = (
                f"[COUNCIL ROUND 1 — {seat.name}]\n"
                f"Mode: {eff_mode}\n"
                f"Your Mandate: {seat.system_prompt or seat.perspective}\n"
                f"Question:\n{clean_q}{ctx_suffix}\n\n"
                "Provide your concrete position, key reasoning, and recommended approach."
            )
            txt = await self._invoke_seat(
                seat, "proposals", p, brain=eff_brain, seat_runner=seat_runner, workspace_path=eff_ws, delib_id=delib_id
            )
            return {**seat.to_dict(), "proposal": txt}

        seat_outputs = list(await asyncio.gather(*(_propose(s) for s in active_seats)))

        # Round 2: Cross-Critique
        self._emit(
            eff_bus,
            "council.progress",
            {
                "id": delib_id,
                "phase": "critique",
                "mode": eff_mode,
                "message": "Running adversarial cross-critique across proposals...",
            },
        )
        proposals_blob = "\n\n---\n\n".join(
            f"### {so['name']} ({so['perspective']})\n{so['proposal']}" for so in seat_outputs
        )
        critic_seat = next((s for s in active_seats if s.seat_id == "skeptic"), active_seats[-1])
        critique_prompt = (
            f"[COUNCIL ROUND 2 — CROSS-CRITIQUE]\n"
            f"Mode: {eff_mode}\n"
            f"Question: {clean_q}\n\n"
            f"Round 1 Proposals:\n{proposals_blob}\n\n"
            "Expose contradictions, blind spots, hidden risks, and concrete trade-offs across all proposals."
        )
        critique_text = await self._invoke_seat(
            critic_seat, "critique", critique_prompt, brain=eff_brain, seat_runner=seat_runner, workspace_path=eff_ws, delib_id=delib_id
        )

        # Round 3: Consensus Synthesis
        self._emit(
            eff_bus,
            "council.progress",
            {
                "id": delib_id,
                "phase": "synthesis",
                "mode": eff_mode,
                "message": "Synthesizing consensus recommendation & decision matrix...",
            },
        )
        chair_seat = active_seats[0]
        synth_prompt = (
            f"[COUNCIL ROUND 3 — FINAL CONSENSUS SYNTHESIS]\n"
            f"Mode: {eff_mode}\n"
            f"Question: {clean_q}\n\n"
            f"Proposals:\n{proposals_blob}\n\n"
            f"Cross-Critique:\n{critique_text}\n\n"
            "Respond as JSON: "
            '{"agreement_score": 0-100, "consensus_md": "clear final recommendation in Markdown", '
            '"key_agreements": ["..."], "dissent_and_risks": ["..."]}'
        )
        synth_raw = await self._invoke_seat(
            chair_seat, "synthesis", synth_prompt, brain=eff_brain, seat_runner=seat_runner, workspace_path=eff_ws, delib_id=delib_id
        )

        parsed_synth: dict[str, Any] | None = None
        try:
            from core.brain import _parse_json_object

            parsed_synth = _parse_json_object(synth_raw)
        except Exception:
            parsed_synth = None

        if isinstance(parsed_synth, Mapping) and ("consensus_md" in parsed_synth or "agreement_score" in parsed_synth):
            try:
                agreement_score = max(0, min(100, int(parsed_synth.get("agreement_score", 78))))
            except (TypeError, ValueError):
                agreement_score = 78
            consensus_md = str(parsed_synth.get("consensus_md") or synth_raw).strip()
            key_agreements = [str(x).strip() for x in (parsed_synth.get("key_agreements") or []) if str(x).strip()]
            dissent_and_risks = [str(x).strip() for x in (parsed_synth.get("dissent_and_risks") or []) if str(x).strip()]
        else:
            agreement_score = 72 if eff_mode == "adversarial" else 82
            consensus_md = synth_raw or f"Council consensus on: {clean_q}"
            key_agreements = [f"{so['name']}: {so['proposal'][:140]}" for so in seat_outputs]
            dissent_and_risks = [critique_text[:240]] if critique_text else []

        verify_root = Path(eff_ws) if eff_ws and Path(eff_ws).is_dir() else Path(__file__).resolve().parent.parent
        claim_report = claim_verifier.verify_draft_claims(consensus_md, verify_root)
        claim_repair_attempted = False
        claim_repair_succeeded = False
        if not claim_report.passed:
            self._emit(
                eff_bus,
                "council.progress",
                {
                    "id": delib_id,
                    "phase": "claim_verification",
                    "mode": eff_mode,
                    "passed": False,
                    "falsified_count": len(claim_report.falsified),
                    "message": f"Claim verifier flagged {len(claim_report.falsified)} unverified citation(s); attempting repair...",
                },
            )
            falsified_lines = [
                f"- `{f.raw}` ({f.kind}): {f.reason}" for f in claim_report.falsified[:8]
            ]
            if seat_runner is not None or (eff_brain is not None and hasattr(eff_brain, "respond")):
                claim_repair_attempted = True
                repair_prompt = (
                    "[COUNCIL CLAIM REPAIR — FALSIFIED CITATIONS DETECTED]\n"
                    f"Question: {clean_q}\n\n"
                    f"Draft consensus_md:\n{consensus_md}\n\n"
                    "Falsified citations (disk/AST verification failed):\n"
                    + "\n".join(falsified_lines)
                    + "\n\nRewrite consensus_md removing or correcting every falsified path, line ref, or symbol. "
                    'Respond with JSON {"consensus_md": "..."} or corrected Markdown.'
                )
                repaired_raw = await self._invoke_seat(
                    chair_seat,
                    "claim_repair",
                    repair_prompt,
                    brain=eff_brain,
                    seat_runner=seat_runner,
                    workspace_path=eff_ws,
                    delib_id=delib_id,
                )
                repaired_md = repaired_raw.strip()
                if repaired_md:
                    try:
                        from core.brain import _parse_json_object

                        parsed_rep = _parse_json_object(repaired_md)
                        if isinstance(parsed_rep, Mapping) and str(parsed_rep.get("consensus_md") or "").strip():
                            repaired_md = str(parsed_rep["consensus_md"]).strip()
                    except Exception:
                        pass
                    consensus_md = repaired_md
                    claim_report = claim_verifier.verify_draft_claims(consensus_md, verify_root)
                    claim_repair_succeeded = claim_report.passed

            if not claim_report.passed:
                gate_lines = [
                    f"> **Claim Verification Gate (Unverified Citations Flagged):** "
                    f"{len(claim_report.falsified)} cited reference(s) failed disk/AST verification "
                    f"against `{verify_root.name}` and must be verified before relying on them:"
                ]
                for finding in claim_report.falsified[:8]:
                    gate_lines.append(f"> - `{finding.raw}`: {finding.reason}")
                    dissent_and_risks.append(f"Claim falsifier: {finding.raw} — {finding.reason}")
                consensus_md = "\n".join(gate_lines) + "\n\n" + consensus_md
                agreement_score = max(0, agreement_score - min(30, 10 * len(claim_report.falsified)))

        claim_verification_dict: dict[str, Any] = {
            **claim_report.to_dict(),
            "gated": not claim_report.passed,
            "repair_attempted": claim_repair_attempted,
            "repair_succeeded": claim_repair_succeeded,
        }

        html_report = _render_decision_matrix_html(
            question=clean_q,
            mode=eff_mode,
            agreement_score=agreement_score,
            consensus_md=consensus_md,
            key_agreements=key_agreements,
            dissent_and_risks=dissent_and_risks,
            seat_outputs=seat_outputs,
            critique_text=critique_text,
            claim_verification=claim_verification_dict,
        )

        artifact_payload = {
            "id": f"cart_{uuid.uuid4().hex[:8]}",
            "thread_id": str(thread_id or "default"),
            "kind": "html",
            "title": f"Council Decision Matrix: {clean_q[:64]}",
            "content": html_report,
            "language": "html",
        }
        if callable(on_artifact):
            try:
                maybe_coro = on_artifact(artifact_payload)
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
            except Exception:
                logger.warning("Council on_artifact callback failed", exc_info=True)
        elif eff_bus is not None:
            self._emit(eff_bus, "chat.artifact", artifact_payload, priority=Priority.HIGH)

        result = {
            "ok": True,
            "id": delib_id,
            "question": clean_q,
            "mode": eff_mode,
            "agreement_score": agreement_score,
            "consensus_md": consensus_md,
            "key_agreements": key_agreements,
            "dissent_and_risks": dissent_and_risks,
            "seat_outputs": seat_outputs,
            "critique": critique_text,
            "claim_gated": not claim_report.passed,
            "claim_verification": claim_verification_dict,
            "html_report": html_report,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "created_at": time.time(),
        }
        if eff_syn is not None and record_beliefs:
            result["belief_ledger"] = eff_syn.record_deliberation_outcome(
                question=clean_q,
                delib_id=delib_id,
                mode=eff_mode,
                agreement_score=agreement_score,
                consensus_md=consensus_md,
                seat_outputs=seat_outputs,
                claim_verification=claim_verification_dict,
                workspace_root=verify_root,
                bus=eff_bus,
            )
        result = self.decide(
            result,
            workspace_root=verify_root,
            bus=eff_bus,
            belief_graph=(eff_syn._belief_graph if eff_syn is not None and record_beliefs else None),
            record_history=True,
        )
        finished_payload = {k: v for k, v in result.items() if k != "html_report"}
        finished_payload["causal_edges"] = list(result.get("causal_rem_edges") or ())
        self._emit(eff_bus, "council.finished", finished_payload, priority=Priority.HIGH)
        return result

    def stress_test_proposal(
        self,
        proposal: Mapping[str, Any],
        *,
        mode: str = "adversarial",
        seats: Sequence[Any] | None = None,
        repo_root: Path | str | None = None,
        bus: Any = None,
        belief_synapse: CouncilBeliefSynapse | None = None,
    ) -> dict[str, Any]:
        """Run a deterministic, zero-latency Council counter-argument stress test on a proposal."""
        t0 = time.monotonic()
        eff_mode = str(mode or "adversarial").strip().lower()
        if eff_mode not in VALID_COUNCIL_MODES:
            eff_mode = "adversarial"
        eff_bus = bus if bus is not None else self._bus
        active_seats = self._resolve_seats(self._brain, seats)
        seat_ids = [s.seat_id for s in active_seats]

        slug = str(proposal.get("slug") or "").strip()
        title = str(proposal.get("title") or slug or "untitled proposal").strip()
        problem_statement = str(proposal.get("problem_statement") or "").strip()
        proposed_architecture = str(proposal.get("proposed_architecture") or "").strip()
        raw_files = proposal.get("files_in_scope") or ()
        files_in_scope = [str(f).replace("\\", "/").strip() for f in raw_files if str(f).strip()]
        raw_criteria = proposal.get("acceptance_criteria") or ()
        acceptance_criteria = [str(c).strip() for c in raw_criteria if str(c).strip()]
        try:
            priority = int(proposal.get("priority", 5))
        except (TypeError, ValueError):
            priority = 5
        try:
            gap_score = float(proposal.get("gap_score", 0.5))
        except (TypeError, ValueError):
            gap_score = 0.5
        touches_overlay = bool(proposal.get("touches_overlay", False))

        def _is_test_file(rel: str) -> bool:
            low = rel.lower()
            return low.startswith("tests/") or "/test_" in low or low.endswith((".test.ts", ".test.tsx"))

        non_test_files = [f for f in files_in_scope if not _is_test_file(f)]
        has_test_file = len(files_in_scope) > len(non_test_files)
        findings: list[dict[str, str]] = []

        def _add(seat_id: str, severity: str, category: str, argument: str, mitigation: str) -> None:
            findings.append({"seat_id": seat_id, "severity": severity, "category": category, "argument": argument, "mitigation": mitigation})

        # Architect seat: file size / monolith risk, architecture spec depth, subsystem fan-out
        root_path: Path | None = None
        if repo_root:
            try:
                cand_root = Path(repo_root).resolve()
                if cand_root.is_dir():
                    root_path = cand_root
            except OSError:
                root_path = None

        if root_path is not None:
            for rel in non_test_files:
                target = (root_path / rel).resolve()
                try:
                    if not target.is_relative_to(root_path) or not target.is_file():
                        continue
                    loc = sum(1 for _ in target.open("r", encoding="utf-8", errors="replace"))
                except OSError:
                    continue
                if loc >= 2000:
                    _add(
                        "architect",
                        "high",
                        "monolith_bloat",
                        f"Target '{rel}' is a {loc}-LOC monolith; direct appends risk tight coupling and regression.",
                        f"Extract new logic into a dedicated sibling module and leave a thin hook in '{rel}'.",
                    )
                elif loc >= 800:
                    _add(
                        "architect",
                        "medium",
                        "large_file_growth",
                        f"Target '{rel}' is already {loc} LOC; verify additions stay lean and cohesive.",
                        f"Keep changes in '{rel}' minimal or factor helpers into a sibling module.",
                    )

        if len(proposed_architecture) < 35:
            _add(
                "architect",
                "medium",
                "underspecified_architecture",
                "Proposed architecture lacks concrete interface boundaries or ownership details.",
                "Specify owner module(s), entry-point wiring, and data contracts before execution.",
            )

        dirs = {"/".join(f.split("/")[:2]) if "/" in f else f for f in non_test_files}
        if len(dirs) >= 4:
            _add(
                "architect",
                "medium",
                "high_coupling",
                f"Scope spans {len(dirs)} distinct directories ({', '.join(sorted(dirs)[:4])}), raising cross-module coupling.",
                "Narrow scope to the primary owner subsystem or split into staged upgrades.",
            )

        # Pragmatist seat: overlay boundary, blast radius, tests, acceptance criteria
        if touches_overlay:
            _add(
                "pragmatist",
                "high",
                "overlay_budget_risk",
                "Change touches the PySide6 overlay; risks exceeding the 60 MB RSS budget or violating import restrictions.",
                "Keep overlay changes minimal and restrict imports to stdlib/PySide6/ui protocol modules.",
            )

        if len(files_in_scope) == 0:
            _add(
                "pragmatist",
                "high",
                "unbounded_scope",
                "No files_in_scope declared; blast radius cannot be bounded prior to execution.",
                "Enumerate explicit target production and test files before running the upgrade.",
            )
        elif len(files_in_scope) > 5:
            _add(
                "pragmatist",
                "medium",
                "broad_blast_radius",
                f"Scope lists {len(files_in_scope)} files, increasing merge conflict and rollback surface.",
                "Trim non-essential files or split the change into smaller sequential tasks.",
            )

        if files_in_scope and not has_test_file:
            _add(
                "pragmatist",
                "medium",
                "missing_test_scope",
                "No test file is included in files_in_scope to lock in regression coverage.",
                "Add a targeted tests/test_*.py module verifying both nominal and edge-case paths.",
            )

        if len(acceptance_criteria) < 2:
            _add(
                "pragmatist",
                "medium",
                "weak_acceptance_criteria",
                f"Only {len(acceptance_criteria)} acceptance criterion provided; exit verification is too thin.",
                "Define at least 2 concrete, verifiable acceptance criteria including failure handling.",
            )

        # Skeptic seat: proportionality for high-confidence upgrades & resilience blind spots
        if (priority >= 8 or gap_score >= 0.75) and (
            len(problem_statement) < 30 or len(acceptance_criteria) < 2 or not has_test_file
        ):
            _add(
                "skeptic",
                "high",
                "unverified_high_confidence",
                f"High-priority/confidence proposal (priority={priority}, gap_score={gap_score:.2f}) lacks proportional verification rigor.",
                "Require explicit failure-mode criteria, a clear problem statement, and dedicated test coverage.",
            )

        combined_text = f"{problem_statement} {proposed_architecture} {' '.join(acceptance_criteria)}".lower()
        resilience_terms = ("error", "fallback", "rollback", "regression", "deterministic", "exception", "fail")
        if not any(term in combined_text for term in resilience_terms):
            _add(
                "skeptic",
                "low",
                "resilience_blind_spot",
                "Proposal does not mention error handling, fallback behavior, rollback, or deterministic verification.",
                "Document how the change degrades gracefully and stays deterministic under unexpected input.",
            )

        eff_syn = belief_synapse if belief_synapse is not None else (
            self._belief_synapse if self._belief_synapse is not None else (
                self.get_belief_synapse() if self._belief_db_path is not None else None
            )
        )
        belief_gov: dict[str, Any] | None = None
        if eff_syn is not None:
            belief_gov = eff_syn.govern_proposal(proposal, workspace_root=root_path)
            findings.extend(belief_gov["counter_arguments"])

        weights = {"high": 0.28, "medium": 0.14, "low": 0.06}
        raw_risk = sum(weights.get(f["severity"], 0.06) for f in findings)
        risk_score = round(min(1.0, raw_risk), 3)
        agreement_score = max(15, min(96, int(round(94 - risk_score * 75))))
        high_count = sum(1 for f in findings if f["severity"] == "high")

        if risk_score >= 0.70 or high_count >= 2:
            verdict = "challenged"
        elif risk_score >= 0.20 or high_count >= 1:
            verdict = "caution"
        else:
            verdict = "cleared"

        confidence_adjustment = round(0.03 - risk_score * 0.35, 3)
        dissent_and_risks = [f"[{f['seat_id']}:{f['severity']}] {f['argument']}" for f in findings]

        result: dict[str, Any] = {
            "ok": True,
            "id": f"council_stress_{uuid.uuid4().hex[:8]}",
            "slug": slug,
            "title": title,
            "mode": eff_mode,
            "verdict": verdict,
            "agreement_score": agreement_score,
            "risk_score": risk_score,
            "confidence_adjustment": confidence_adjustment,
            "counter_arguments": findings,
            "dissent_and_risks": dissent_and_risks,
            "seats_consulted": seat_ids,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "created_at": time.time(),
        }
        if belief_gov is not None:
            result["belief_governance"] = belief_gov
        result = self.decide(
            result,
            workspace_root=root_path,
            bus=eff_bus,
            record_history=True,
        )
        self._emit(eff_bus, "council.counter_argument.checked", result, priority=Priority.LOW)
        return result


def register_council_tools(registry: ToolRegistry, engine: CouncilEngine | None = None) -> None:
    """Register `council_deliberate(question, mode='consensus')` on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> CouncilEngine:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "council_engine", None)
            if isinstance(cand, CouncilEngine):
                return cand
        return CouncilEngine(brain=ctx.brain, bus=ctx.bus)

    async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        question = str(args.get("question") or "").strip()
        if not question:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "question is required."}), summary="empty question")
        mode = str(args.get("mode") or "consensus").strip().lower()
        eng = _resolve(ctx)
        res = await eng.deliberate(
            question,
            mode=mode,
            workspace_path=ctx.active_workspace_path,
            brain=ctx.brain,
            bus=ctx.bus,
            on_artifact=ctx.on_artifact,
            thread_id=ctx.thread_id,
        )
        compact = {k: v for k, v in res.items() if k != "html_report"}
        compact["html_published"] = True
        cv = res.get("claim_verification") or {}
        cv_passed = bool(cv.get("passed", True))
        falsified_n = len(cv.get("falsified") or ())
        if not cv_passed:
            compact["action_required"] = (
                "Falsified code citations detected; do not quote flagged paths or symbols "
                "from claim_verification.falsified without verifying on disk."
            )
        claim_tag = "claims=verified" if cv_passed else f"claims=BLOCKED:{falsified_n}"
        return ToolResult(
            ok=True,
            output=json.dumps(compact, ensure_ascii=False),
            summary=f"council ({mode}, agreement={res['agreement_score']}%, {claim_tag})",
        )

    registry.register(
        ToolSpec(
            name="council_deliberate",
            description=(
                "Convene Kiri's 3-seat Multi-Model Cognitive Council (Architect/Deep, Pragmatist/Agent, Skeptic/Critic) "
                "for parallel proposals, adversarial cross-critique, consensus synthesis, and an interactive Decision Matrix HTML Canvas."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Architecture, debugging, or strategy question to deliberate."},
                    "mode": {"type": "string", "enum": list(VALID_COUNCIL_MODES), "description": "Deliberation mode (default consensus)."},
                },
                "required": ["question"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle,
            source="builtin",
            worker_allowed=True,
        )
    )
    register_council_belief_tools(registry, _resolve)
