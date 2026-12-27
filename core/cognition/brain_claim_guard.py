"""Live Verify-Before-Speak claim guard with BeliefGraph evidence persistence.

Verifies inline backtick path, line, and AST symbol citations in HybridBrain
coding replies against ``repo_root`` via ``core.cognition.claim_verifier``,
annotates falsified citations outside fenced code blocks, and records
support/refute evidence rows into ``core.belief_graph.BeliefGraph``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import re
import time
from typing import Any

from core.belief_graph import BeliefGraph, DEFAULT_BELIEF_DB_PATH
from core.cognition.claim_verifier import ClaimFinding, verify_draft_claims
from core.cognition.reasoner_claim_guard import (
    _chunk_non_fenced_text,
    _extract_non_fenced_text,
    has_inline_backtick_citations,
    is_coding_reply,
)

logger = logging.getLogger("desktop_friend.cognition.brain_claim_guard")

_FENCED_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")
_SYMBOL_KINDS: frozenset[str] = frozenset(
    {"path_symbol", "dotted_symbol", "class_member", "context_symbol"}
)
_REFUTE_HIGH_KINDS: frozenset[str] = frozenset(
    {"missing_path", "missing_module", "missing_symbol", "invalid_line", "unreachable_symbol"}
)


@dataclass(frozen=True, slots=True)
class BrainClaimGuardResult:
    """Structured outcome returned by ``verify_and_annotate_reply``."""

    reply: str
    passed: bool
    checked: bool
    mutated: bool
    skipped_reason: str
    verified_count: int
    falsified_count: int
    verified: tuple[dict[str, Any], ...]
    falsified: tuple[dict[str, Any], ...]
    belief_topic: str
    belief_rows_recorded: int
    hypothesis_ids: tuple[str, ...]
    belief_error: str
    summary: str
    elapsed_ms: float
    timed_out: bool
    repo_root: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "passed": self.passed,
            "checked": self.checked,
            "mutated": self.mutated,
            "skipped_reason": self.skipped_reason,
            "verified_count": self.verified_count,
            "falsified_count": self.falsified_count,
            "verified": [dict(item) for item in self.verified],
            "falsified": [dict(item) for item in self.falsified],
            "belief_topic": self.belief_topic,
            "belief_rows_recorded": self.belief_rows_recorded,
            "hypothesis_ids": list(self.hypothesis_ids),
            "belief_error": self.belief_error,
            "summary": self.summary,
            "elapsed_ms": self.elapsed_ms,
            "timed_out": self.timed_out,
            "repo_root": self.repo_root,
        }


def _resolve_root(repo_root: str | Path | None, context: Any) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    ws = str(getattr(context, "workspace_path", "") or "").strip()
    if ws:
        ws_path = Path(ws)
        if ws_path.is_dir():
            return ws_path.resolve()
    return Path.cwd().resolve()


def _resolve_belief_graph(
    belief_graph: BeliefGraph | None,
    belief_db_path: Path | str | None,
    brain: Any,
) -> BeliefGraph:
    if isinstance(belief_graph, BeliefGraph):
        return belief_graph
    if belief_db_path is not None:
        return BeliefGraph(db_path=belief_db_path)
    if brain is not None:
        existing = getattr(brain, "_belief_graph", None)
        if isinstance(existing, BeliefGraph):
            return existing
        db_attr = getattr(brain, "_belief_db_path", None)
        if db_attr:
            return BeliefGraph(db_path=db_attr)
    return BeliefGraph(db_path=DEFAULT_BELIEF_DB_PATH)


def _derive_topic(problem: str, thread_id: str) -> str:
    norm = " ".join(str(problem or "").split()).strip()
    if norm:
        return norm[:120]
    clean_tid = str(thread_id or "").strip() or "default"
    return f"live_chat:{clean_tid}"


def _hypothesis_id_for_claim(topic: str, finding: ClaimFinding) -> str:
    digest = hashlib.sha1(
        f"{topic}|{finding.kind}|{finding.raw}".encode("utf-8", errors="replace")
    ).hexdigest()[:10]
    return f"chat_{digest}"


def _evidence_weight_for_finding(finding: ClaimFinding) -> tuple[float, bool]:
    if finding.status == "verified":
        if finding.kind in _SYMBOL_KINDS:
            return 1.00, False
        if finding.kind == "path_line":
            return 0.90, False
        return 0.65, False
    if finding.kind == "path_escape":
        return 1.50, True
    if finding.kind in _REFUTE_HIGH_KINDS:
        return 1.20, True
    return 1.00, True


def _annotate_falsified_reply(reply_text: str, falsified: Sequence[ClaimFinding]) -> str:
    if not falsified:
        return reply_text
    segments = _FENCED_SPLIT_RE.split(reply_text)
    patterns = [
        (re.compile(rf"`{re.escape(f.raw)}(?:\(\))?`"), f"[unverified ref: {f.raw}]")
        for f in falsified
        if str(f.raw or "").strip()
    ]
    for idx in range(0, len(segments), 2):
        seg = segments[idx]
        for pattern, replacement in patterns:
            seg = pattern.sub(replacement, seg)
        segments[idx] = seg
    annotated = "".join(segments)
    if "[Verification notice:" in reply_text or "Claim Guard Notice:" in reply_text:
        return annotated
    items = "; ".join(f"{f.raw} ({f.reason})" for f in falsified[:5])
    return (
        f"{annotated}\n\n"
        f"> **Claim Guard Notice:** Flagged {len(falsified)} unverified citation(s): {items}"
    )


def record_claim_belief_evidence(
    verified: Sequence[ClaimFinding],
    falsified: Sequence[ClaimFinding],
    *,
    topic: str,
    thread_id: str = "",
    belief_graph: BeliefGraph | None = None,
    belief_db_path: Path | str | None = None,
    brain: Any = None,
) -> tuple[int, tuple[str, ...], str]:
    """Persist verified and falsified chat claims into ``BeliefGraph`` safely."""
    all_findings = [*verified, *falsified]
    if not all_findings:
        return 0, (), ""
    clean_topic = " ".join(str(topic or "").split()).strip() or _derive_topic("", thread_id)
    recorded = 0
    hyp_ids: list[str] = []
    seen_ids: set[str] = set()
    try:
        bg = _resolve_belief_graph(belief_graph, belief_db_path, brain)
        for finding in all_findings:
            hid = _hypothesis_id_for_claim(clean_topic, finding)
            if bg.get_hypothesis(hid) is None:
                statement = f"Citation `{finding.raw}` ({finding.kind}) is valid against the repository."
                bg.add_hypothesis(
                    topic=clean_topic,
                    statement=statement,
                    title=finding.raw[:120],
                    prior=0.5,
                    hypothesis_id=hid,
                    source_run_id=str(thread_id or "live_chat"),
                    metadata={
                        "channel": "live_chat",
                        "kind": finding.kind,
                        "path": finding.path,
                        "symbol": finding.symbol,
                    },
                )
            weight, is_falsifier = _evidence_weight_for_finding(finding)
            polarity = "support" if finding.status == "verified" else "refute"
            summary = finding.reason or (
                f"Verified {finding.kind} citation `{finding.raw}`."
                if polarity == "support"
                else f"Falsified {finding.kind} citation `{finding.raw}`."
            )
            bg.record_evidence(
                hid,
                polarity=polarity,
                weight=weight,
                source="live_chat_claim_guard",
                is_falsifier=is_falsifier,
                summary=summary,
            )
            recorded += 1
            if hid not in seen_ids:
                seen_ids.add(hid)
                hyp_ids.append(hid)
        return recorded, tuple(hyp_ids), ""
    except Exception as exc:
        logger.warning("brain_claim_guard BeliefGraph persistence failed: %s", exc, exc_info=True)
        return recorded, tuple(hyp_ids), f"{type(exc).__name__}: {exc}"


def _skipped_result(reply: str, reason: str, repo_root: str, topic: str, t0: float) -> BrainClaimGuardResult:
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return BrainClaimGuardResult(
        reply=reply,
        passed=True,
        checked=False,
        mutated=False,
        skipped_reason=reason,
        verified_count=0,
        falsified_count=0,
        verified=(),
        falsified=(),
        belief_topic=topic,
        belief_rows_recorded=0,
        hypothesis_ids=(),
        belief_error="",
        summary=f"Brain claim guard skipped ({reason}).",
        elapsed_ms=elapsed_ms,
        timed_out=False,
        repo_root=repo_root,
    )


def verify_and_annotate_reply(
    reply_text: str,
    *,
    repo_root: str | Path | None = None,
    problem: str = "",
    task_kind: str = "",
    context: Any = None,
    brain: Any = None,
    thread_id: str = "default",
    belief_graph: BeliefGraph | None = None,
    belief_db_path: Path | str | None = None,
    persist_beliefs: bool = True,
    max_latency_ms: float = 150.0,
    max_chunks: int = 16,
    require_coding_context: bool = True,
) -> BrainClaimGuardResult:
    """Verify inline citations in a live chat reply, annotate falsified refs, and persist beliefs."""
    t0 = time.perf_counter()
    text = str(reply_text or "")
    root = _resolve_root(repo_root, context)
    root_str = str(root)
    topic = _derive_topic(problem, thread_id)

    if not text.strip():
        return _skipped_result(text, "empty_reply", root_str, topic, t0)
    if not has_inline_backtick_citations(text):
        return _skipped_result(text, "no_inline_citations", root_str, topic, t0)
    if require_coding_context and not is_coding_reply(text, problem=problem, task_kind=task_kind):
        return _skipped_result(text, "non_coding_reply", root_str, topic, t0)

    chunks = _chunk_non_fenced_text(_extract_non_fenced_text(text), max_chunks=max(1, int(max_chunks)))
    verified_findings: list[ClaimFinding] = []
    falsified_findings: list[ClaimFinding] = []
    seen_keys: set[tuple[str, str]] = set()
    timed_out = False

    for chunk in chunks:
        if max_latency_ms <= 0.0 or (time.perf_counter() - t0) * 1000.0 >= max_latency_ms:
            timed_out = True
            break
        report = verify_draft_claims(chunk, repo_root=root)
        for finding in report.verified:
            if (key := (finding.kind, finding.raw)) not in seen_keys:
                seen_keys.add(key)
                verified_findings.append(finding)
        for finding in report.falsified:
            if (key := (finding.kind, finding.raw)) not in seen_keys:
                seen_keys.add(key)
                falsified_findings.append(finding)
        if (time.perf_counter() - t0) * 1000.0 >= max_latency_ms:
            timed_out = True
            break

    rows_recorded = 0
    hyp_ids: tuple[str, ...] = ()
    belief_error = ""
    if persist_beliefs and (verified_findings or falsified_findings):
        rows_recorded, hyp_ids, belief_error = record_claim_belief_evidence(
            verified_findings,
            falsified_findings,
            topic=topic,
            thread_id=thread_id,
            belief_graph=belief_graph,
            belief_db_path=belief_db_path,
            brain=brain,
        )

    annotated = _annotate_falsified_reply(text, falsified_findings) if falsified_findings else text
    passed = not falsified_findings
    mutated = annotated != text
    total_checked = len(verified_findings) + len(falsified_findings)
    if timed_out:
        summary = (
            f"Latency cap ({max_latency_ms:.1f}ms) reached; checked {total_checked} citation(s) "
            f"({len(verified_findings)} verified, {len(falsified_findings)} falsified)."
        )
    elif passed:
        summary = f"Verified {len(verified_findings)}/{total_checked} citation(s); 0 falsified."
    else:
        summary = (
            f"Flagged {len(falsified_findings)}/{total_checked} falsified citation(s) "
            f"({len(verified_findings)} verified)."
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return BrainClaimGuardResult(
        reply=annotated,
        passed=passed,
        checked=bool(chunks) and (total_checked > 0 or not timed_out),
        mutated=mutated,
        skipped_reason="",
        verified_count=len(verified_findings),
        falsified_count=len(falsified_findings),
        verified=tuple(f.to_dict() for f in verified_findings),
        falsified=tuple(f.to_dict() for f in falsified_findings),
        belief_topic=topic,
        belief_rows_recorded=rows_recorded,
        hypothesis_ids=hyp_ids,
        belief_error=belief_error,
        summary=summary,
        elapsed_ms=elapsed_ms,
        timed_out=timed_out,
        repo_root=root_str,
    )
