"""Event-driven synapse bridging core/brain.py island methods to cognition verification.

On high-entropy or error-prone turns, pulls bounded recall context ranked via
``HybridContextCache.cosine_similarity``, verifies inline path/line/AST claims via
``core.cognition.claim_verifier.verify_draft_claims``, runs failure autopsy rule
scoring via ``core.cognition.failure_autopsy``, inspects model inventory via
``HybridBrain.list_available_models``, and records compact verification snapshots
via ``HybridBrain.record_conclave_memory``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import logging
import math
from pathlib import Path
import re
import time
from typing import Any

from core.cognition.claim_verifier import verify_draft_claims
from core.cognition.failure_autopsy import FailureAutopsyEngine, analyze_and_score_rules

logger = logging.getLogger("kiri.synapses.brain_cognition_recall")

DEFAULT_ENTROPY_THRESHOLD = 0.30
_MAX_RECALL_CANDIDATES = 24
_TOP_RECALL_MATCHES = 3
_EMBED_DIM = 128

_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)
_BACKTICK_REF_RE = re.compile(r"`[^`\n]*(?:[/\\]|::|\.py\b|\.tsx?\b|\.json\b|\.md\b|:L?\d+)[^`\n]*`")
_DEF_CUE_RE = re.compile(r"\b(?:def|class|function|method)\s+`?[A-Za-z_][A-Za-z0-9_.]*", re.IGNORECASE)
_ERROR_AUDIT_RE = re.compile(r"\b(?:error|exception|traceback|failed|failure|bug|crash|regression|audit|verify|falsif\w*|why\s+did)\b", re.IGNORECASE)
_UNCERTAINTY_RE = re.compile(r"\b(?:probably|i\s+think|might\s+be|not\s+sure|guess|uncertain|maybe)\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class RecallVerificationResult:
    """Structured result emitted by ``recall_into_verification``."""

    triggered: bool
    entropy_score: float
    entropy_reasons: tuple[str, ...]
    adjusted_bubble: str
    verified_claims: int = 0
    falsified_claims: int = 0
    falsified_details: tuple[dict[str, Any], ...] = ()
    autopsy_rules: tuple[dict[str, Any], ...] = ()
    recalled_context: tuple[dict[str, Any], ...] = ()
    max_recall_similarity: float = 0.0
    available_model_count: int = 0
    recorded_memory: bool = False
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "entropy_score": self.entropy_score,
            "entropy_reasons": list(self.entropy_reasons),
            "adjusted_bubble": self.adjusted_bubble,
            "verified_claims": self.verified_claims,
            "falsified_claims": self.falsified_claims,
            "falsified_details": list(self.falsified_details),
            "autopsy_rules": list(self.autopsy_rules),
            "recalled_context": list(self.recalled_context),
            "max_recall_similarity": self.max_recall_similarity,
            "available_model_count": self.available_model_count,
            "recorded_memory": self.recorded_memory,
            "elapsed_ms": self.elapsed_ms,
        }


def compute_turn_entropy(
    user_text: str,
    draft_text: str,
    *,
    mode: str = "banter",
    finish_reason: str = "",
    error_text: str = "",
) -> tuple[float, tuple[str, ...]]:
    """Score turn entropy/risk in [0.0, 1.0] using deterministic lexical and structural cues."""
    user, draft, err = str(user_text or "").strip(), str(draft_text or "").strip(), str(error_text or "").strip()
    eff_mode, finish = str(mode or "banter").strip().lower(), str(finish_reason or "").strip().lower()
    score = 0.0
    reasons: list[str] = []

    if _BACKTICK_REF_RE.search(draft) or _BACKTICK_REF_RE.search(user) or _DEF_CUE_RE.search(draft):
        score += 0.35
        reasons.append("code_citations")
    if _ERROR_AUDIT_RE.search(user) or _ERROR_AUDIT_RE.search(draft) or _ERROR_AUDIT_RE.search(err):
        score += 0.30
        reasons.append("error_or_audit_cue")
    if finish == "length" or bool(err):
        score += 0.35
        reasons.append("degraded_or_truncated")
    if eff_mode == "tutor" or (len(draft) >= 120 and _UNCERTAINTY_RE.search(draft)):
        score += 0.20
        reasons.append("uncertainty_or_tutor")
    if user.count("?") >= 2 or len(_WORD_RE.findall(user)) >= 30:
        score += 0.15
        reasons.append("complex_query")
    return round(max(0.0, min(1.0, score)), 3), tuple(reasons)


def _hash_embed_text(text: str, dim: int = _EMBED_DIM) -> tuple[float, ...]:
    """Pure-stdlib L2-normalized signed word + char-3gram feature hashing embedding."""
    normalized = " ".join(str(text or "").lower().split())
    if not normalized or dim <= 0:
        return ()
    vec = [0.0] * dim

    def _project(feature: str, weight: float) -> None:
        h = int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "little")
        vec[h % dim] += (1.0 if ((h >> 63) & 1) == 0 else -1.0) * weight

    for word in _WORD_RE.findall(normalized):
        _project(f"w:{word}", 1.5)
        padded = f" {word} "
        for i in range(len(padded) - 2):
            _project(f"wc3:{padded[i : i + 3]}", 0.75)
    stream = f" {normalized} "
    for i in range(len(stream) - 2):
        _project(f"c3:{stream[i : i + 3]}", 1.0)
    norm_sq = sum(v * v for v in vec)
    if norm_sq <= 1e-24:
        return ()
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv for v in vec)


def _embed_text(text: str, cache: Any) -> tuple[float, ...]:
    if cache is not None and callable(getattr(cache, "_embed_text", None)):
        try:
            raw = cache._embed_text(text)
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) > 0:
                return tuple(float(v) for v in raw)
        except Exception:
            logger.debug("Context cache _embed_text failed; using hash embedder", exc_info=True)
    return _hash_embed_text(text)


def _collect_recall_candidates(brain: Any, context: Any, thread_id: str) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []

    def _add(source: str, raw: Any) -> None:
        if len(candidates) < _MAX_RECALL_CANDIDATES and (text := str(raw or "").strip()):
            candidates.append({"source": source, "text": text[:360]})

    retrieved = getattr(context, "retrieved_memories", None)
    if isinstance(retrieved, Sequence) and not isinstance(retrieved, (str, bytes)):
        for item in retrieved:
            _add("retrieved_memory", (item.get("text") or item.get("content") or item.get("summary")) if isinstance(item, Mapping) else item)

    conclave_cache = getattr(brain, "_conclave_memory_cache", None) if brain is not None else None
    if isinstance(conclave_cache, Sequence) and not isinstance(conclave_cache, (str, bytes)):
        for mtg in reversed(list(conclave_cache)):
            if not isinstance(mtg, Mapping):
                continue
            parts = [str(mtg.get(k) or "").strip() for k in ("summary", "topic", "title") if str(mtg.get(k) or "").strip()]
            refs = mtg.get("falsified_refs")
            if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
                if ref_text := ", ".join(str(r) for r in refs if str(r).strip()):
                    parts.append(ref_text)
            if parts:
                _add("conclave_memory", " | ".join(parts))

    histories = getattr(brain, "_histories", None) if brain is not None else None
    if isinstance(histories, Mapping):
        for turn in reversed(list(histories.get(thread_id) or ())):
            _add("history", f"{turn[0]} {turn[1]}" if isinstance(turn, (tuple, list)) and len(turn) >= 2 else turn)
    return candidates


def _resolve_cosine_fn(cache: Any) -> Any:
    if cache is not None and callable(getattr(cache, "cosine_similarity", None)):
        return cache.cosine_similarity
    from core.brain import HybridContextCache

    return HybridContextCache.cosine_similarity


def _rank_recall_candidates(
    query_text: str, candidates: Sequence[Mapping[str, str]], cache: Any
) -> tuple[tuple[dict[str, Any], ...], float]:
    if not query_text.strip() or not candidates or not (q_vec := _embed_text(query_text, cache)):
        return (), 0.0
    cosine_fn = _resolve_cosine_fn(cache)
    scored: list[dict[str, Any]] = []
    for item in candidates:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        c_vec = _embed_text(text, cache)
        if not c_vec or len(c_vec) != len(q_vec):
            continue
        sim = float(cosine_fn(q_vec, c_vec))
        scored.append({"source": str(item.get("source") or "recall"), "text": text[:200], "similarity": round(sim if math.isfinite(sim) else 0.0, 4)})
    scored.sort(key=lambda r: r["similarity"], reverse=True)
    top = tuple(scored[:_TOP_RECALL_MATCHES])
    return top, (top[0]["similarity"] if top else 0.0)


def _resolve_repo_root(context: Any, repo_root: str | Path | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    ws = str(getattr(context, "workspace_path", "") or "").strip()
    if ws and (ws_path := Path(ws)).is_dir():
        return ws_path.resolve()
    return Path.cwd().resolve()


class BrainCognitionRecallSynapse:
    """Adaptive verification-recall bridge connecting brain islands to cognition engines."""

    def __init__(self, *, autopsy_engine: FailureAutopsyEngine | None = None) -> None:
        self._autopsy_engine = autopsy_engine if autopsy_engine is not None else FailureAutopsyEngine()
        self.total_runs: int = 0
        self.total_triggered: int = 0
        self.total_falsified: int = 0
        self.dead_letters: deque[dict[str, Any]] = deque(maxlen=32)
        self.last_report: dict[str, Any] | None = None

    def recall_into_verification(
        self,
        brain: Any,
        *,
        user_text: str,
        draft_text: str,
        context: Any = None,
        mode: str = "banter",
        thread_id: str = "default",
        finish_reason: str = "",
        error_text: str = "",
        repo_root: str | Path | None = None,
        entropy_threshold: float = DEFAULT_ENTROPY_THRESHOLD,
        force: bool = False,
    ) -> RecallVerificationResult:
        """Rank recall context, verify citations, score failure autopsy rules, and persist snapshots."""
        t0 = time.perf_counter()
        self.total_runs += 1
        draft = str(draft_text or "")
        entropy_score, entropy_reasons = compute_turn_entropy(
            user_text, draft, mode=mode, finish_reason=finish_reason, error_text=error_text
        )
        if not force and entropy_score < float(entropy_threshold):
            return RecallVerificationResult(False, entropy_score, entropy_reasons, draft, elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2))

        self.total_triggered += 1
        eff_root = _resolve_repo_root(context, repo_root)
        cache = getattr(brain, "_context_cache", None) if brain is not None else None
        recalled_context, max_sim = _rank_recall_candidates(
            f"{user_text}\n{draft[:400]}".strip(), _collect_recall_candidates(brain, context, thread_id), cache
        )
        claim_report = verify_draft_claims(draft, repo_root=eff_root)
        falsified_details = tuple(f.to_dict() for f in claim_report.falsified)
        self.total_falsified += len(falsified_details)

        error_records: list[dict[str, Any]] = []
        if str(error_text or "").strip():
            error_records.append({"tool": "brain_respond", "error": str(error_text).strip()})
        for finding in claim_report.falsified:
            error_records.append({"tool": "claim_verifier", "error": f"AssertionError: {finding.kind} '{finding.raw}' - {finding.reason}"})

        merged_rules: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        if error_records:
            analysis = analyze_and_score_rules(error_records, engine=self._autopsy_engine, mark_injected=True, max_rules=4)
            for rule in analysis.get("active_rules") or ():
                if (rid := str(rule.get("rule_id") or "")) and rid not in seen_ids:
                    seen_ids.add(rid)
                    merged_rules.append(dict(rule))
        for matched in self._autopsy_engine.test_candidate(draft):
            if (rid := str(matched.get("rule_id") or "")) and rid not in seen_ids:
                seen_ids.add(rid)
                merged_rules.append(dict(matched))
        autopsy_rules = tuple(merged_rules)

        available_model_count = 0
        if brain is not None and callable(getattr(brain, "list_available_models", None)):
            try:
                models = brain.list_available_models()
                if isinstance(models, Sequence) and not isinstance(models, (str, bytes)):
                    available_model_count = len(models)
            except Exception as exc:
                self.dead_letters.append({"stage": "list_available_models", "error": f"{type(exc).__name__}: {exc}"})

        recorded_memory = False
        if (claim_report.falsified or autopsy_rules or claim_report.verified) and brain is not None and callable(getattr(brain, "record_conclave_memory", None)):
            snapshot = {
                "id": f"verify_{thread_id}_{hashlib.sha1(draft.encode('utf-8', errors='replace')).hexdigest()[:10]}",
                "kind": "verification_recall",
                "thread_id": str(thread_id or "default"),
                "entropy_score": entropy_score,
                "verified_claims": len(claim_report.verified),
                "falsified_claims": len(claim_report.falsified),
                "falsified_refs": [f.raw for f in claim_report.falsified[:6]],
                "autopsy_rule_ids": [str(r.get("rule_id") or "") for r in autopsy_rules[:4] if r.get("rule_id")],
                "max_recall_similarity": max_sim,
                "available_model_count": available_model_count,
                "summary": claim_report.summary,
                "ts": time.time(),
            }
            try:
                brain.record_conclave_memory(snapshot)
                recorded_memory = True
            except Exception as exc:
                self.dead_letters.append({"stage": "record_conclave_memory", "error": f"{type(exc).__name__}: {exc}"})

        adjusted_bubble = draft
        if claim_report.falsified:
            flagged = ", ".join(f.raw for f in claim_report.falsified[:3])
            adjusted_bubble = f"{draft}\n\n[Verification notice: {len(claim_report.falsified)} unverified citation(s) flagged: {flagged}]"

        if isinstance(stats := getattr(brain, "stats", None) if brain is not None else None, dict):
            stats["verification_recall_runs"] = int(stats.get("verification_recall_runs", 0)) + 1
            if falsified_details:
                stats["verification_claims_falsified"] = int(stats.get("verification_claims_falsified", 0)) + len(falsified_details)
            if autopsy_rules:
                stats["verification_autopsy_hits"] = int(stats.get("verification_autopsy_hits", 0)) + len(autopsy_rules)

        result = RecallVerificationResult(
            True, entropy_score, entropy_reasons, adjusted_bubble,
            len(claim_report.verified), len(claim_report.falsified), falsified_details,
            autopsy_rules, recalled_context, max_sim, available_model_count, recorded_memory,
            round((time.perf_counter() - t0) * 1000.0, 2),
        )
        self.last_report = result.to_dict()
        return result


_DEFAULT_SYNAPSE = BrainCognitionRecallSynapse()


def recall_into_verification(brain: Any, **kwargs: Any) -> RecallVerificationResult:
    """Invoke the default BrainCognitionRecallSynapse on a live or test brain instance."""
    return _DEFAULT_SYNAPSE.recall_into_verification(brain, **kwargs)
