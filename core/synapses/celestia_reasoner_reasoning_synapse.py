"""Pure Tree-of-Thought reasoning, verification, ranking, synthesis, and HTML rendering helpers.

Extracted from ``core.celestia_reasoner`` so ``CelestiaReasoner`` stays a focused
orchestrator while pure domain logic is independently testable.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import html
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REASONING_STRATEGIES: tuple[tuple[str, str], ...] = (
    ("First-Principles Systems", "Decompose from fundamental invariants, data flow, and failure boundaries."),
    ("Minimal Pragmatic", "Find the cleanest, lowest-complexity solution with maximum reliability and zero bloat."),
    ("Edge-Case Hardened", "Optimize for concurrency, malformed inputs, scale cliffs, and graceful degradation."),
    ("Performance & Caching", "Minimize latency, allocations, I/O round-trips, and redundant work."),
)

PY_FENCE_RE = re.compile(r"```(?:python|py)\s*\n([\s\S]*?)```", re.I)


def _hidden_subprocess_flags() -> dict[str, Any]:
    """Return platform kwargs that suppress console windows on Windows."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def extract_python_snippet(proposal: str, explicit_code: str = "") -> str:
    """Return explicit Python code or extract the first fenced Python block."""
    if str(explicit_code or "").strip():
        return str(explicit_code).strip()
    m = PY_FENCE_RE.search(str(proposal or ""))
    return m.group(1).strip() if m else ""


def run_python_snippet_sync(code: str, *, timeout_s: float = 6.0) -> tuple[bool, str]:
    """Execute a temporary Python verification snippet with a hard timeout."""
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
            **_hidden_subprocess_flags(),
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


def select_strategies(n_branches: int) -> tuple[tuple[str, str], ...]:
    """Return a clamped non-empty slice of orthogonal reasoning strategies."""
    count = max(1, min(len(REASONING_STRATEGIES), int(n_branches)))
    return REASONING_STRATEGIES[:count]


def build_branch_prompt(
    problem: str,
    strategy_name: str,
    strategy_hint: str,
    depth: int,
    *,
    parent_context: str = "",
) -> str:
    """Build the structured JSON branch prompt for an LLM backend."""
    refine_block = f"\n\nRefine & strengthen this leading hypothesis:\n{parent_context}" if parent_context else ""
    return (
        f"[CELESTIA TREE-OF-THOUGHT — Strategy: {strategy_name} | Depth {depth}]\n"
        f"Guidance: {strategy_hint}\n"
        f"Problem: {problem}{refine_block}\n\n"
        "Respond with JSON: "
        '{"title": "short title", "proposal": "detailed solution", "code_snippet": "optional runnable python assert check", '
        '"scores": {"correctness": 0-100, "completeness": 0-100, "elegance": 0-100, "edge_cases": 0-100}}'
    )


def build_fallback_branch_payload(
    problem: str,
    strategy_name: str,
    strategy_hint: str,
    depth: int,
) -> dict[str, Any]:
    """Return a deterministic offline branch payload when no brain/runner is attached."""
    return {
        "title": f"{strategy_name} (Depth {depth})",
        "proposal": f"[{strategy_name}] {strategy_hint} Applied to: {problem}",
        "scores": {"correctness": 78, "completeness": 76, "elegance": 80, "edge_cases": 75},
    }


def score_reasoning_branch(raw_scores: Any, verification_ok: bool | None) -> tuple[float, dict[str, int]]:
    """Compute weighted branch score adjusted by subprocess verification outcome."""
    sc_map = raw_scores if isinstance(raw_scores, Mapping) else {}
    axes = {
        "correctness": max(0, min(100, int(sc_map.get("correctness", 75) or 75))),
        "completeness": max(0, min(100, int(sc_map.get("completeness", 74) or 74))),
        "elegance": max(0, min(100, int(sc_map.get("elegance", 76) or 76))),
        "edge_cases": max(0, min(100, int(sc_map.get("edge_cases", 72) or 72))),
    }
    base = (
        (axes["correctness"] * 0.35)
        + (axes["completeness"] * 0.25)
        + (axes["elegance"] * 0.15)
        + (axes["edge_cases"] * 0.25)
    )
    if verification_ok is True:
        base = min(100.0, base + 12.0)
    elif verification_ok is False:
        base = max(0.0, base - 20.0)
    return round(base, 2), axes


def build_branch_node(
    *,
    node_id: str,
    parent_id: str | None,
    depth: int,
    strategy_name: str,
    raw: Mapping[str, Any],
    snippet: str,
    avoidance_hits: Sequence[str],
    verification_ok: bool | None,
    verification_output: str,
) -> dict[str, Any]:
    """Assemble a normalized Tree-of-Thought node dictionary with weighted score."""
    score, axes = score_reasoning_branch(raw.get("scores"), verification_ok)
    proposal = str(raw.get("proposal") or "").strip()
    return {
        "id": node_id,
        "parent_id": parent_id,
        "depth": depth,
        "title": str(raw.get("title") or strategy_name).strip(),
        "strategy": strategy_name,
        "proposal": proposal,
        "code_snippet": snippet,
        "score": score,
        "scores": axes,
        "pruned": False,
        "avoidance_hits": list(avoidance_hits),
        "verification_ok": verification_ok,
        "verification_output": verification_output,
    }


def rank_and_prune_depth1(d1_nodes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort depth-1 nodes descending by score and mark the weakest branch pruned."""
    ranked = sorted(d1_nodes, key=lambda x: x["score"], reverse=True)
    for weak in ranked[max(1, len(ranked) - 1) :]:
        weak["pruned"] = True
    return ranked


def select_refinement_winner(best_node: dict[str, Any], refined: dict[str, Any]) -> dict[str, Any]:
    """Promote refined node if it matches/beats best_node; otherwise mark it pruned."""
    if refined["score"] >= best_node["score"]:
        return refined
    refined["pruned"] = True
    return best_node


def compute_voi_flipped(
    *,
    best_node: Mapping[str, Any],
    baseline: Mapping[str, Any],
    claim_draft_mutated: bool,
    claim_guard_mutated: bool,
) -> bool:
    """Determine whether escalated reasoning flipped the baseline outcome."""
    return bool(
        (best_node["id"] != baseline["id"])
        or (best_node["verification_ok"] is True and baseline["verification_ok"] is not True)
        or (best_node["score"] > baseline["score"] + 1.0)
        or claim_draft_mutated
        or claim_guard_mutated
    )


def build_synthesis_summary(
    *,
    best_node: Mapping[str, Any],
    final_proposal: str,
    draft_verified: bool,
    claim_summary: str,
) -> tuple[int, str]:
    """Compute clamped confidence score and formatted Markdown synthesis."""
    confidence = max(10, min(100, int(round(best_node["score"]))))
    synthesis_md = (
        f"### Winning Branch: {best_node['title']} (`{best_node['id']}`, score {best_node['score']}/100)\n\n"
        f"{final_proposal}"
    )
    if best_node["verification_ok"] is True:
        synthesis_md += f"\n\n**Verified Python Probe:** Passed (`{best_node['verification_output'][:200]}`)"
    if draft_verified and claim_summary:
        synthesis_md += f"\n\n**Claim Verification:** {claim_summary}"
    return confidence, synthesis_md


def render_reasoning_tree_html(
    *,
    problem: str,
    winner_id: str,
    confidence: int,
    synthesis_md: str,
    nodes: Sequence[Mapping[str, Any]],
) -> str:
    """Render a self-contained dark-themed HTML visualizer for a reasoning tree run."""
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
  body {{ margin: 0; padding: 28px; font-family: 'Inter', system-ui, sans-serif; background: #08090e; color: #e5e7eb; line-height: 1.55; }}
  .wrap {{ max-width: 1140px; margin: 0 auto; }}
  .hero {{ background: linear-gradient(135deg, rgba(245,196,81,0.16), rgba(124,108,255,0.14)); border: 1px solid rgba(245,196,81,0.32); border-radius: 16px; padding: 22px 24px; display: flex; justify-content: space-between; align-items: center; gap: 18px; margin-bottom: 20px; }}
  .kicker {{ font-size: 11px; letter-spacing: 0.14em; text-transform: uppercase; color: #f5c451; font-weight: 700; }}
  h1 {{ margin: 6px 0 0; font-size: 20px; color: #fff; }}
  .conf {{ min-width: 120px; text-align: center; padding: 12px 16px; border-radius: 14px; background: rgba(0,0,0,0.4); border: 1px solid rgba(245,196,81,0.35); }}
  .conf-val {{ font-size: 30px; font-weight: 800; color: #f5c451; }}
  .conf-lbl {{ font-size: 11px; color: #9ca3af; text-transform: uppercase; }}
  .synth {{ background: #10121c; border: 1px solid rgba(245,196,81,0.22); border-radius: 14px; padding: 18px; margin-bottom: 20px; }}
  .synth h2 {{ margin: 0 0 10px; font-size: 13px; color: #f5c451; text-transform: uppercase; letter-spacing: 0.08em; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; }}
  .node {{ background: #10121c; border: 1px solid rgba(255,255,255,0.09); border-radius: 14px; padding: 16px; }}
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
