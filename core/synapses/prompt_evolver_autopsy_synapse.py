"""Pareto evolution, zero-ROI pruning, and failure-autopsy synapse for PromptEvolverEngine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any

from core.belief_graph import BeliefGraph
from core.cognition.failure_autopsy import FailureAutopsyEngine, get_default_engine

__all__ = [
    "ParetoCandidate",
    "VariantAutopsyReport",
    "autopsy_failed_variant",
    "compute_pareto_frontier",
    "identify_zero_roi_lines",
    "prune_dominated_genomes",
    "record_zero_roi_pruning_in_ledger",
]

_BLOAT_MARKERS: tuple[str, ...] = (
    "as an ai language model", "cannot assist", "sorry, i cannot", "policy violation",
    "disclaimer:", "please note that", "remember to always be helpful",
    "in conclusion", "as previously mentioned", "it is important to note",
)
_SIGNAL_WORDS: frozenset[str] = frozenset({
    "verify", "pytest", "test", "assert", "compile", "reproduce", "cite", "evidence",
    "check", "validate", "parallel", "atomic", "minimal", "root cause", "contract",
    "invariant", "fs_edit", "code_search", "code_symbols", "git", "diff", "fix", "avoid", "guard",
})
_STOP_WORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "your", "will", "have",
    "been", "should", "could", "would", "when", "then", "just", "very", "also", "more",
    "some", "make", "sure", "note", "always", "please", "here", "there", "about", "which", "their",
})
_WORD_RE = re.compile(r"[a-z0-9_]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _approx_tokens(text: str) -> int:
    return max(1, int(round(len(re.findall(r"\S+", str(text or ""))) * 1.32)))


def _content_tokens(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(str(text or "").lower()) if len(w) >= 3 and w not in _STOP_WORDS}


def _jaccard(a: set[str], b: set[str]) -> float:
    return (len(a & b) / float(len(a | b))) if (a and b) else 0.0


def _split_clauses(prompt_text: str) -> list[str]:
    raw = str(prompt_text or "").strip()
    if not raw:
        return []
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return lines if len(lines) > 1 else [p.strip() for p in _SENTENCE_SPLIT_RE.split(raw) if p.strip()]


@dataclass(frozen=True)
class ParetoCandidate:
    """Normalized prompt candidate annotated with MDL ROI and Pareto dominance."""

    candidate_id: str
    fitness_score: float
    avg_tokens: int
    mdl_roi: float
    pareto_dominated: bool = False
    dominated_by: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.payload,
            "fitness_score": self.fitness_score,
            "avg_tokens": self.avg_tokens,
            "mdl_roi": self.mdl_roi,
            "pareto_dominated": self.pareto_dominated,
            "dominated_by": self.dominated_by,
        }


@dataclass(frozen=True)
class VariantAutopsyReport:
    """Structured summary of a post-evolution autopsy, MDL pruning, and ledger update."""

    domain: str
    run_id: int | None
    failed_variants_count: int
    pruned_genome_ids: list[int]
    zero_roi_lines_removed: list[str]
    tokens_reclaimed: int
    autopsy_rule_ids: list[str]
    failure_reasons: list[str]
    pareto_frontier_count: int
    pareto_dominated_count: int
    belief_ledger: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain, "run_id": self.run_id,
            "failed_variants_count": self.failed_variants_count,
            "pruned_genome_ids": list(self.pruned_genome_ids),
            "zero_roi_lines_removed": list(self.zero_roi_lines_removed),
            "tokens_reclaimed": self.tokens_reclaimed,
            "autopsy_rule_ids": list(self.autopsy_rule_ids),
            "failure_reasons": list(self.failure_reasons),
            "pareto_frontier_count": self.pareto_frontier_count,
            "pareto_dominated_count": self.pareto_dominated_count,
            "belief_ledger": self.belief_ledger,
        }


def identify_zero_roi_lines(prompt_text: str, *, champion_text: str = "") -> tuple[list[str], str, int]:
    """Identify boilerplate, near-duplicate, and pure-filler lines with zero MDL ROI."""
    clauses = _split_clauses(prompt_text)
    if not clauses:
        return [], "", 0
    zero_roi: list[str] = []
    kept: list[str] = []
    seen_sets: list[set[str]] = []
    reclaimed = 0
    multi = len(clauses) > 1
    _ = champion_text
    for clause in clauses:
        low = clause.lower()
        words = re.findall(r"\S+", clause)
        tokens = _content_tokens(clause)
        is_bloat = any(m in low for m in _BLOAT_MARKERS)
        is_dup = bool(tokens and any(_jaccard(tokens, prev) >= 0.85 for prev in seen_sets))
        has_sig = any(s in low for s in _SIGNAL_WORDS)
        is_filler = (len(words) > 16 and not has_sig) or (multi and len(tokens) <= 2 and not has_sig)
        if is_bloat or is_dup or is_filler:
            zero_roi.append(clause)
            reclaimed += _approx_tokens(clause)
        else:
            kept.append(clause)
            if tokens:
                seen_sets.append(tokens)
    joiner = "\n" if "\n" in str(prompt_text or "") else " "
    return zero_roi, joiner.join(kept).strip(), reclaimed


def compute_pareto_frontier(
    candidates: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute 2-objective Pareto frontier: maximize fitness_score, minimize avg_tokens."""
    parsed = [
        (
            str(item.get("id") if item.get("id") is not None else f"cand_{idx}"),
            float(item.get("fitness_score") or 0.0),
            max(1, int(item.get("avg_tokens") or _approx_tokens(str(item.get("prompt_text") or "")))),
            dict(item),
        )
        for idx, item in enumerate(candidates)
        if isinstance(item, Mapping)
    ]
    frontier: list[dict[str, Any]] = []
    dominated: list[dict[str, Any]] = []
    for i, (cid, fit, tok, raw) in enumerate(parsed):
        dom_by = next(
            (oid for j, (oid, ofit, otok, _) in enumerate(parsed)
             if i != j and ofit >= fit and otok <= tok and (ofit > fit or otok < tok)),
            None,
        )
        node = ParetoCandidate(
            candidate_id=cid, fitness_score=round(fit, 2), avg_tokens=tok,
            mdl_roi=round(fit / max(1.0, float(tok)), 4),
            pareto_dominated=dom_by is not None, dominated_by=dom_by, payload=raw,
        ).to_dict()
        (dominated if dom_by is not None else frontier).append(node)
    return frontier, dominated


def prune_dominated_genomes(
    evolver: Any,
    domain: str,
    *,
    protected_ids: set[int] | frozenset[int] = frozenset(),
    force_prune_ids: set[int] | frozenset[int] = frozenset(),
) -> list[int]:
    """Delete strictly Pareto-dominated or force-pruned non-champion genomes from prompt_genomes."""
    tx_fn = getattr(evolver, "_tx", None)
    if not callable(tx_fn):
        return []
    dom = str(domain or "general").strip().lower() or "general"
    protected = {int(i) for i in protected_ids if i is not None}
    forced = {int(i) for i in force_prune_ids if i is not None}
    deleted: list[int] = []
    with tx_fn() as conn:
        rows = conn.execute(
            "SELECT id, parent_id, prompt_text, fitness_score, avg_tokens, is_champion "
            "FROM prompt_genomes WHERE domain = ?", (dom,),
        ).fetchall()
        if len(rows) <= 1:
            return []
        records: list[dict[str, Any]] = []
        champ_ids: set[int] = set()
        for row in rows:
            gid, is_champ = int(row["id"]), bool(row["is_champion"])
            if is_champ:
                champ_ids.add(gid)
                if row["parent_id"] is not None:
                    protected.add(int(row["parent_id"]))
            records.append({
                "id": gid, "prompt_text": str(row["prompt_text"] or ""),
                "fitness_score": float(row["fitness_score"] or 0.0),
                "avg_tokens": int(row["avg_tokens"] or _approx_tokens(str(row["prompt_text"] or ""))),
                "is_champion": is_champ,
            })
        _frontier, dominated = compute_pareto_frontier(records)
        cand_ids = {int(d["id"]) for d in dominated if d.get("id") is not None} | forced
        to_delete = sorted(gid for gid in cand_ids if gid not in champ_ids and gid not in protected)
        to_delete = to_delete[: max(0, len(records) - 1)]
        if to_delete:
            ph = ",".join("?" for _ in to_delete)
            conn.execute(
                f"DELETE FROM prompt_genomes WHERE domain = ? AND is_champion = 0 AND id IN ({ph})",
                (dom, *to_delete),
            )
            deleted = to_delete
    refresh_fn = getattr(evolver, "_refresh_champion_cache", None)
    if deleted and callable(refresh_fn):
        refresh_fn()
    return deleted


def record_zero_roi_pruning_in_ledger(
    belief_graph: BeliefGraph | None, *, domain: str, run_id: int | None,
    pruned_genome_ids: Sequence[int], zero_roi_lines: Sequence[str],
    tokens_reclaimed: int, autopsy_rule_ids: Sequence[str], failure_reasons: Sequence[str],
) -> dict[str, Any]:
    """Record zero-ROI pruning evidence in BeliefGraph under prompt_evolution_autopsy:<domain>."""
    dom = str(domain or "general").strip().lower() or "general"
    topic = f"prompt_evolution_autopsy:{dom}"
    pruned_list, lines_list = [int(i) for i in pruned_genome_ids], [str(ln) for ln in zero_roi_lines if str(ln).strip()]
    if belief_graph is None:
        return {"topic": topic, "recorded_hypotheses": 0, "evidence_count": 0, "pruned_genome_ids": pruned_list,
                "zero_roi_lines_count": len(lines_list), "tokens_reclaimed": int(tokens_reclaimed), "ledger": None}
    digest_src = f"{dom}|{run_id}|{pruned_list}|{sorted(set(autopsy_rule_ids))}|{tokens_reclaimed}"
    hid = f"hyp_zero_roi_prune_{dom}_{hashlib.sha1(digest_src.encode('utf-8', 'replace')).hexdigest()[:12]}"
    recorded_hyps = 0
    if belief_graph.get_hypothesis(hid) is None:
        belief_graph.add_hypothesis(
            topic, f"Pruned {len(pruned_list)} genome(s) and {len(lines_list)} zero-ROI line(s) reclaiming {int(tokens_reclaimed)} token(s) in domain {dom}.",
            title=f"Zero-ROI prune run={run_id}", hypothesis_id=hid,
            metadata={"domain": dom, "run_id": run_id, "pruned_genome_ids": pruned_list, "zero_roi_lines": lines_list[:12],
                      "tokens_reclaimed": int(tokens_reclaimed), "autopsy_rule_ids": list(autopsy_rule_ids), "failure_reasons": list(failure_reasons)},
        )
        recorded_hyps += 1
    belief_graph.record_evidence(
        hid, polarity="support", weight=min(1.0, 0.5 + 0.1 * len(pruned_list) + 0.05 * len(lines_list)),
        source="prompt_evolver_autopsy",
        summary=f"MDL zero-ROI pruning: pruned={pruned_list}, lines={len(lines_list)}, tokens_reclaimed={int(tokens_reclaimed)}",
    )
    evidence_count = 1
    for gid in pruned_list:
        ghid = f"prompt_genome_{dom}_{gid}"
        prev = belief_graph.get_hypothesis(ghid)
        if prev is not None:
            belief_graph.record_evidence(ghid, polarity="refute", weight=0.7, source="prompt_evolver_autopsy",
                summary=f"Pruned from genome pool (run={run_id}, tokens_reclaimed={int(tokens_reclaimed)}).", is_falsifier=False)
            if prev.status == "superseded":
                with belief_graph._connect() as conn:
                    conn.execute("UPDATE hypotheses SET status = ?, falsification_reason = ? WHERE id = ?",
                                 ("superseded", prev.falsification_reason, ghid))
                    conn.commit()
            evidence_count += 1
    return {"topic": topic, "recorded_hypotheses": recorded_hyps, "evidence_count": evidence_count, "pruned_genome_ids": pruned_list,
            "zero_roi_lines_count": len(lines_list), "tokens_reclaimed": int(tokens_reclaimed), "ledger": belief_graph.summarize_topic(topic)}


def autopsy_failed_variant(
    evolver: Any, *, domain: str, champion: Mapping[str, Any], champion_score: float,
    scored_challengers: Sequence[Mapping[str, Any]] = (), best_challenger: Mapping[str, Any] | None = None,
    new_genome: Mapping[str, Any] | None = None, promoted: bool = False, replay_rejected: bool = False,
    replay_reason: str = "", run_id: int | None = None, autopsy_engine: FailureAutopsyEngine | None = None,
    belief_graph: BeliefGraph | None = None, workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Autopsy failed/dominated prompt variants, prune bloat from SQLite, and log MDL pruning in BeliefGraph."""
    dom = str(domain or "general").strip().lower() or "general"
    champ_text = str(champion.get("prompt_text") or "")
    champ_node = {
        "id": champion.get("id", "champion"), "prompt_text": champ_text,
        "fitness_score": float(champion_score),
        "avg_tokens": int(champion.get("avg_tokens") or _approx_tokens(champ_text)),
        "_is_champion": True,
    }
    challengers = [
        {**dict(c), "id": c.get("id", f"challenger_{i}"), "_is_champion": False}
        for i, c in enumerate(scored_challengers) if isinstance(c, Mapping)
    ]
    frontier, dominated = compute_pareto_frontier([champ_node, *challengers])
    dom_ids = {str(d.get("id")) for d in dominated if not d.get("_is_champion")}
    best_text = str((best_challenger or {}).get("prompt_text") or "")
    new_gid = int(new_genome["id"]) if isinstance(new_genome, Mapping) and new_genome.get("id") is not None else None
    eng = autopsy_engine if autopsy_engine is not None else get_default_engine()

    failed_count = 0
    all_zero_roi: list[str] = []
    total_reclaimed = 0
    rule_ids: list[str] = []
    reasons: list[str] = []
    force_prune_ids: set[int] = set()
    for node in challengers:
        c_text, c_score = str(node.get("prompt_text") or ""), float(node.get("fitness_score") or 0.0)
        is_dom, is_best = str(node.get("id")) in dom_ids, bool(best_text and c_text == best_text)
        if not (c_score <= float(champion_score) or is_dom or (not promoted and is_best)):
            continue
        failed_count += 1
        z_lines, _pt, reclaimed = identify_zero_roi_lines(c_text, champion_text=champ_text)
        reason = (
            f"replay_rejected:{replay_reason or 'gate_failed'}" if (replay_rejected and is_best)
            else "zero_roi_bloat" if (z_lines and c_score <= float(champion_score))
            else "pareto_dominated" if is_dom else "below_champion_fitness"
        )
        vid = new_gid if (is_best and not promoted) else (int(node["id"]) if isinstance(node.get("id"), int) else None)
        aut = eng.autopsy_prompt_variant(
            domain=dom, prompt_text=c_text, failure_reason=reason, fitness_score=c_score,
            champion_score=float(champion_score), variant_id=vid, zero_roi_lines=z_lines,
            belief_graph=None, workspace_root=workspace_root,
        )
        rid = str((aut.get("rule") or {}).get("rule_id") or "")
        if rid and rid not in rule_ids:
            rule_ids.append(rid)
        if reason not in reasons:
            reasons.append(reason)
        all_zero_roi.extend(z_lines)
        total_reclaimed += reclaimed
        if not promoted and vid is not None and (replay_rejected or z_lines or is_dom):
            force_prune_ids.add(vid)

    protected = {int(v) for v in (champion.get("id"), champion.get("parent_id")) if v is not None}
    get_champ = getattr(evolver, "get_champion", None)
    active = get_champ(dom) if callable(get_champ) else None
    if isinstance(active, Mapping):
        protected.update(int(v) for v in (active.get("id"), active.get("parent_id")) if v is not None)
    pruned_ids = prune_dominated_genomes(evolver, dom, protected_ids=protected, force_prune_ids=force_prune_ids)
    ledger = (
        record_zero_roi_pruning_in_ledger(
            belief_graph, domain=dom, run_id=run_id, pruned_genome_ids=pruned_ids,
            zero_roi_lines=all_zero_roi, tokens_reclaimed=total_reclaimed,
            autopsy_rule_ids=rule_ids, failure_reasons=reasons,
        )
        if belief_graph is not None and (failed_count or pruned_ids or all_zero_roi)
        else None
    )
    return VariantAutopsyReport(
        domain=dom, run_id=run_id, failed_variants_count=failed_count, pruned_genome_ids=pruned_ids,
        zero_roi_lines_removed=all_zero_roi, tokens_reclaimed=total_reclaimed, autopsy_rule_ids=rule_ids,
        failure_reasons=reasons, pareto_frontier_count=len(frontier), pareto_dominated_count=len(dominated),
        belief_ledger=ledger,
    ).to_dict()
