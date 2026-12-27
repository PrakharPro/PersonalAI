"""Belief-Ledger stale-fact supersession and noisy episode causal consolidation.

Detects stale hypotheses (missing disk files, missing Python AST symbols,
contradicting subject-value claims, and TTL expiration), records falsifying
evidence trails, and consolidates noisy episodes into typed causal edges on
top of :class:`core.belief_graph.BeliefGraph`.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import time
from typing import Any

from core.belief_graph import BeliefGraph, Hypothesis

_EXT_PATTERN = r"(?:py|ts|tsx|js|jsx|json|md|ya?ml|toml)"
_PATH_SYM_RE = re.compile(rf"([A-Za-z0-9_./\\-]+\.{_EXT_PATTERN})::([A-Za-z_][A-Za-z0-9_.]*)", re.I)
_REL_PATH_RE = re.compile(rf"(?<![A-Za-z0-9_:/\\.-])((?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.{_EXT_PATTERN})\b", re.I)
_ASSIGN_CLAIM_RE = re.compile(
    r"(?<!\w)([A-Za-z][A-Za-z0-9_./-]{1,40})\s*(?:=|:=|->|=>)\s*([^\n;,|]{1,64}?)(?=$|[;,|.]|\s+(?:and|but|while|after|before)\b)",
    re.I,
)
_PRED_CLAIM_RE = re.compile(
    r"(?<!\w)([A-Za-z][A-Za-z0-9_./-]{1,40})\s+(?:is now|is set to|is|uses|runs on|defaults to|points to)\s+([^\n;,|.]{1,64})",
    re.I,
)
_CAUSE_CUE_RE = re.compile(r"\b(?:caused by|due to|because of|because)\s+([^\n;|.]{3,120})", re.I)
_FIX_CUE_RE = re.compile(r"\b(?:fixed by|resolved by|mitigated by|patched by)\s+([^\n;|.]{3,120})", re.I)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_SKIP_SUBJECTS = frozenset("it this that there here note status update todo error warning fix cause root step info http https".split())
_STOPWORDS = frozenset("the and for with that this from have what when where which into your was were been are not but all can had has its now old new use run".split())


@dataclass(frozen=True, slots=True)
class SupersessionRecord:
    """Immutable audit record for a single superseded hypothesis."""

    old_hypothesis_id: str
    new_hypothesis_id: str
    reason: str
    stale_kind: str
    evidence_summary: str
    confidence_before: float
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_hypothesis_id": self.old_hypothesis_id,
            "new_hypothesis_id": self.new_hypothesis_id,
            "reason": self.reason,
            "stale_kind": self.stale_kind,
            "evidence_summary": self.evidence_summary,
            "confidence_before": round(self.confidence_before, 4),
            "created_at": self.created_at,
        }


def _norm_path(raw: str) -> str:
    clean = str(raw or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean


def _extract_disk_refs(statement: str, metadata: Mapping[str, Any] | None = None) -> tuple[list[str], list[tuple[str, str]]]:
    """Return ``(file_paths, path_symbol_pairs)`` extracted from statement and metadata."""
    chunks: list[str] = [str(statement or "")]
    meta = metadata or {}
    for key in ("path", "file", "source_file", "target_file"):
        if val := str(meta.get(key) or "").strip():
            chunks.append(val)
    if (mp := str(meta.get("path") or meta.get("file") or "").strip()) and (ms := str(meta.get("symbol") or "").strip()):
        chunks.append(f"{mp}::{ms}")
    blob = "\n".join(chunks)

    files: list[str] = []
    seen_files: set[str] = set()
    sym_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for match in _PATH_SYM_RE.finditer(blob):
        np, sym = _norm_path(match.group(1)), match.group(2).strip().removesuffix("()")
        if np and np not in seen_files:
            seen_files.add(np); files.append(np)
        if np and sym and (np, sym) not in seen_pairs:
            seen_pairs.add((np, sym)); sym_pairs.append((np, sym))
    for match in _REL_PATH_RE.finditer(blob):
        np = _norm_path(match.group(1))
        if np and np not in seen_files:
            seen_files.add(np); files.append(np)
    return files, sym_pairs


def _python_defined_symbols(path: Path) -> set[str]:
    """Parse a Python source file with ``ast.parse`` and collect defined symbols."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return set()
    symbols: set[str] = set()

    def _visit(stmts: list[ast.stmt], prefix: str = "") -> None:
        for node in stmts:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{prefix}.{node.name}" if prefix else node.name
                symbols.update((node.name, qname))
                _visit(node.body, qname)

    _visit(tree.body)
    return symbols


def _extract_subject_claim(statement: str) -> tuple[str, str] | None:
    """Extract a canonical ``(subject, value)`` claim for contradiction detection."""
    text = str(statement or "").strip()
    for pattern in (_ASSIGN_CLAIM_RE, _PRED_CLAIM_RE):
        if match := pattern.search(text):
            subj = re.sub(r"\s+", "_", match.group(1).strip().lower())
            val = re.sub(r"\s+", " ", match.group(2).strip().lower()).strip("\"'` ")
            if subj and val and subj not in _SKIP_SUBJECTS and len(val) <= 64:
                return subj, val
    return None


def _signature(text: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(str(text or "").lower()) if len(t) > 2 and t not in _STOPWORDS]
    canonical = " ".join(sorted(set(tokens))[:8]) or str(text or "").strip().lower()[:64]
    return hashlib.sha1(canonical.encode("utf-8", errors="replace")).hexdigest()[:12]


def _normalize_episode(entry: Mapping[str, Any] | str) -> dict[str, str] | None:
    if isinstance(entry, Mapping):
        symptom = next((v for k in ("symptom", "error", "observation", "summary", "text", "content") if (v := str(entry.get(k) or "").strip())), "")
        cause = next((v for k in ("root_cause", "cause", "reason") if (v := str(entry.get(k) or "").strip())), "")
        fix = next((v for k in ("fix", "resolution", "remedy", "mitigation") if (v := str(entry.get(k) or "").strip())), "")
    else:
        symptom, cause, fix = str(entry or "").strip(), "", ""
    if not symptom and not cause and not fix:
        return None
    if symptom and not cause and (m := _CAUSE_CUE_RE.search(symptom)):
        cause = m.group(1).strip()
    if symptom and not fix and (m := _FIX_CUE_RE.search(symptom)):
        fix = m.group(1).strip()
    return {"symptom": symptom or cause or fix, "cause": cause, "fix": fix}


def _ensure_hypothesis(
    bg: BeliefGraph, *, topic: str, hypothesis_id: str, statement: str,
    title: str, prior: float, source: str, metadata: Mapping[str, Any] | None = None,
) -> tuple[Hypothesis, bool]:
    if (existing := bg.get_hypothesis(hypothesis_id)) is not None:
        return existing, False
    created = bg.add_hypothesis(
        topic=topic, statement=statement, title=title, prior=prior,
        hypothesis_id=hypothesis_id, source_run_id=source, metadata=metadata,
    )
    return created, True


def consolidate_episodes_to_causal_edges(
    episodes: Sequence[Mapping[str, Any] | str], *, belief_graph: BeliefGraph,
    topic: str, source: str = "episode_consolidation",
) -> dict[str, Any]:
    """Cluster noisy episodes and persist typed causal edges in ``belief_graph``."""
    eff_topic = str(topic or "general").strip() or "general"
    clusters: dict[str, dict[str, Any]] = {}
    for raw in episodes or ():
        if (norm := _normalize_episode(raw)) is None:
            continue
        sig = _signature(f"{norm['symptom']} {norm['cause']} {norm['fix']}")
        bucket = clusters.get(sig)
        if bucket is None:
            clusters[sig] = {"sig": sig, **norm, "count": 1}
        else:
            bucket["count"] += 1
            bucket["cause"] = bucket["cause"] or norm["cause"]
            bucket["fix"] = bucket["fix"] or norm["fix"]

    created_ids: list[str] = []
    causal_edges: list[dict[str, Any]] = []
    seen_edges = {(e.source_id, e.target_id, e.relation) for e in belief_graph.list_edges(limit=500)}

    def _link(src_id: str, dst_id: str, relation: str, weight: float, count: int) -> None:
        if (src_id, dst_id, relation) not in seen_edges:
            edge = belief_graph.add_edge(src_id, dst_id, relation=relation, weight=weight, metadata={"source": source, "cluster_count": count})
            seen_edges.add((src_id, dst_id, relation))
            causal_edges.append(edge.to_dict())

    for bucket in clusters.values():
        sig, count = bucket["sig"], int(bucket["count"])
        weight = round(min(2.0, 0.4 + 0.25 * count), 4)
        sym_h, is_new = _ensure_hypothesis(
            belief_graph, topic=eff_topic, hypothesis_id=f"ep_sym_{sig}", statement=bucket["symptom"],
            title=f"Symptom ({count}x)", prior=0.55, source=source, metadata={"kind": "symptom", "count": count},
        )
        if is_new:
            created_ids.append(sym_h.id)
        belief_graph.record_evidence(sym_h.id, polarity="support", weight=weight, source=source, summary=f"Consolidated {count} noisy episode(s): {bucket['symptom'][:140]}")
        for field, prefix, label, rel, prior in (
            ("cause", "ep_cause_", "Consolidated cause", "causes", 0.6),
            ("fix", "ep_fix_", "Consolidated fix", "mitigates", 0.65),
        ):
            if val := bucket[field]:
                node_h, node_new = _ensure_hypothesis(
                    belief_graph, topic=eff_topic, hypothesis_id=f"{prefix}{_signature(val)}",
                    statement=val, title=label, prior=prior, source=source, metadata={"kind": field, "count": count},
                )
                if node_new:
                    created_ids.append(node_h.id)
                belief_graph.record_evidence(node_h.id, polarity="support", weight=weight, source=source, summary=f"Linked {field} from {count} episode(s): {val[:140]}")
                _link(node_h.id, sym_h.id, rel, weight, count)

    return {"topic": eff_topic, "clusters": len(clusters), "hypotheses_created": created_ids, "edges_created": len(causal_edges), "causal_edges": causal_edges}


def _detect_disk_staleness(hyp: Hypothesis, root: Path) -> tuple[str, str] | None:
    files, sym_pairs = _extract_disk_refs(hyp.statement, hyp.metadata)
    for rel in files:
        target = Path(rel) if Path(rel).is_absolute() else (root / rel)
        if not target.exists():
            return "missing_file", f"Referenced file no longer exists on disk: {rel}"
    sym_cache: dict[Path, set[str]] = {}
    for rel, sym in sym_pairs:
        target = Path(rel) if Path(rel).is_absolute() else (root / rel)
        if not target.is_file() or target.suffix.lower() != ".py":
            continue
        sym_cache.setdefault(target, _python_defined_symbols(target))
        if sym not in sym_cache[target] and sym.rsplit(".", 1)[-1] not in sym_cache[target]:
            return "missing_symbol", f"Referenced symbol '{sym}' not found in {rel}"
    return None


def supersede_stale_claims(
    belief_graph: BeliefGraph | None = None, *, topic: str | None = None, domain: str | None = None,
    workspace_root: Path | str | None = None, episodes: Sequence[Mapping[str, Any] | str] | None = None,
    max_age_seconds: float | None = None, now: float | None = None, db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Detect and supersede stale BeliefGraph claims with a full falsification trail."""
    bg = belief_graph if belief_graph is not None else (BeliefGraph(db_path=db_path) if db_path is not None else BeliefGraph())
    eff_topic = str(topic).strip() if (topic is not None and str(topic).strip()) else (
        f"prompt_evolution:{str(domain).strip().lower()}" if (domain is not None and str(domain).strip()) else None
    )
    eff_now = float(now) if now is not None else time.time()
    ws_root = Path(workspace_root).resolve() if workspace_root is not None else None
    consolidation = consolidate_episodes_to_causal_edges(episodes, belief_graph=bg, topic=eff_topic or "general") if episodes else None

    live = bg.rank_hypotheses(eff_topic, include_disproven=False, limit=200)
    stale_actions: dict[str, tuple[str, str, str | None]] = {}
    by_topic_subject: dict[tuple[str, str], list[tuple[Hypothesis, str]]] = {}
    for hyp in live:
        if parsed := _extract_subject_claim(hyp.statement):
            by_topic_subject.setdefault((hyp.topic, parsed[0]), []).append((hyp, parsed[1]))

    competing: list[dict[str, Any]] = []
    for (t_key, subj), entries in by_topic_subject.items():
        if len(entries) < 2:
            continue
        ordered = sorted(entries, key=lambda pair: (pair[0].updated_at, pair[0].created_at, pair[0].id))
        newest_h, newest_val = ordered[-1]
        for old_h, old_val in ordered[:-1]:
            if old_val != newest_val and old_h.id != newest_h.id:
                stale_actions[old_h.id] = ("contradicted", f"Contradicted claim for '{subj}': '{old_val}' superseded by '{newest_val}'", newest_h.id)
                competing.append({"topic": t_key, "subject": subj, "winner_id": newest_h.id, "stale_id": old_h.id})

    for hyp in live:
        if hyp.id in stale_actions:
            continue
        if ws_root is not None and (disk_hit := _detect_disk_staleness(hyp, ws_root)):
            stale_actions[hyp.id] = (disk_hit[0], disk_hit[1], None)
        elif max_age_seconds is not None and float(max_age_seconds) > 0 and (eff_now - float(hyp.updated_at)) > float(max_age_seconds):
            age_s = eff_now - float(hyp.updated_at)
            stale_actions[hyp.id] = ("ttl_expired", f"Hypothesis exceeded TTL ({age_s:.0f}s > {float(max_age_seconds):.0f}s)", None)

    by_id = {h.id: h for h in live}
    evidence_trail: list[dict[str, Any]] = []
    superseded_ids: list[str] = []
    for old_id, (stale_kind, reason, target_id) in stale_actions.items():
        old_hyp = by_id[old_id]
        eff_target_id = target_id
        if eff_target_id is None:
            retract_h, _ = _ensure_hypothesis(
                bg, topic=old_hyp.topic, hypothesis_id=f"retract_{old_id}",
                statement=f"Retracted stale claim {old_id}: {reason}", title=f"Retraction of {old_id}",
                prior=0.8, source="belief_ledger_supersession", metadata={"retracted_hypothesis_id": old_id, "stale_kind": stale_kind},
            )
            eff_target_id = retract_h.id
        bg.record_evidence(old_id, polarity="refute", weight=1.2, source="belief_ledger_supersession", is_falsifier=True, summary=reason)
        bg.supersede_hypothesis(old_id, eff_target_id, reason=reason, source="belief_ledger_supersession")
        superseded_ids.append(old_id)
        evidence_trail.append(SupersessionRecord(old_id, eff_target_id, reason, stale_kind, reason, old_hyp.confidence, eff_now).to_dict())

    return {
        "ok": True,
        "topic": eff_topic or "*",
        "scanned": len(live),
        "superseded_count": len(superseded_ids),
        "superseded_ids": superseded_ids,
        "evidence_trail": evidence_trail,
        "causal_consolidation": consolidation,
        "competing_hypotheses": competing,
        "summary": (
            f"Superseded {len(superseded_ids)}/{len(live)} stale claim(s) for {eff_topic or '*'}"
            if superseded_ids else f"Scanned {len(live)} claim(s) for {eff_topic or '*'}; none stale"
        ),
    }
