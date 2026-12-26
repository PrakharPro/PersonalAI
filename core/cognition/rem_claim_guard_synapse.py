"""REM consolidation hook wired into the live Verify-Before-Speak claim guard.

Consolidates recent memory/hypothesis records via
``core.cognition.memory_consolidation.consolidate_and_supersede`` and verifies
inline backtick citations via ``core.cognition.claim_verifier.verify_draft_claims``
under a strict latency budget, excluding superseded or disproven hypotheses.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import time
from typing import Any

from core.cognition import memory_consolidation
from core.cognition.claim_verifier import ClaimFinding, verify_draft_claims
from core.cognition.reasoner_claim_guard import (
    _chunk_non_fenced_text,
    _extract_non_fenced_text,
    has_inline_backtick_citations,
    is_coding_reply,
)

_FENCED_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")
_PATH_SYM_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.(?:py|ts|tsx|js|jsx|json|toml|ya?ml|sql|md))(?:::|:)([A-Za-z_][A-Za-z0-9_.]*)", re.I)
_REL_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/\\.-])((?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|json|toml|ya?ml|sql|md))\b", re.I)
_SYMBOL_RE = re.compile(r"\b(?:[a-z]+_[a-z0-9_]{2,}|[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+)\b")
_DISPROVEN_STATUSES: frozenset[str] = frozenset({"superseded", "disproven", "refuted", "stale"})


@dataclass(frozen=True, slots=True)
class RemClaimGuardResult:
    """Structured outcome returned by ``verify_consolidated_reply``."""

    reply: str
    passed: bool
    checked: bool
    mutated: bool
    skipped_reason: str
    verified_count: int
    falsified_count: int
    superseded_count: int
    verified: tuple[dict[str, Any], ...]
    falsified: tuple[dict[str, Any], ...]
    superseded: tuple[dict[str, Any], ...]
    consolidation_stats: dict[str, Any]
    summary: str
    elapsed_ms: float
    timed_out: bool
    repo_root: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply, "passed": self.passed, "checked": self.checked, "mutated": self.mutated,
            "skipped_reason": self.skipped_reason, "verified_count": self.verified_count,
            "falsified_count": self.falsified_count, "superseded_count": self.superseded_count,
            "verified": [dict(i) for i in self.verified], "falsified": [dict(i) for i in self.falsified],
            "superseded": [dict(i) for i in self.superseded], "consolidation_stats": dict(self.consolidation_stats),
            "summary": self.summary, "elapsed_ms": self.elapsed_ms, "timed_out": self.timed_out, "repo_root": self.repo_root,
        }


def _norm_path(raw: str) -> str:
    norm = str(raw or "").strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _format_ts(raw_ts: Any) -> str:
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc).isoformat()
    return str(raw_ts or "").strip()


def _normalize_record(entry: Mapping[str, Any] | str, seq_id: int) -> dict[str, Any] | None:
    if isinstance(entry, Mapping):
        content = next((v for k in ("content", "summary", "claim", "text", "topic") if (v := str(entry.get(k) or "").strip())), "")
        if not content:
            return None
        raw_id = entry.get("id")
        try:
            rec_id = int(raw_id) if raw_id is not None and not isinstance(raw_id, bool) else seq_id
        except (TypeError, ValueError):
            rec_id = seq_id
        status = str(entry.get("status") or "").strip().lower()
        out: dict[str, Any] = {
            "id": rec_id, "content": content, "created_at": _format_ts(entry.get("created_at") or entry.get("ts") or ""),
            "kind": str(entry.get("kind") or "hypothesis"),
            "_pre_superseded": bool(entry.get("superseded")) or status in _DISPROVEN_STATUSES,
        }
        if raw_id is not None and str(raw_id) != str(rec_id):
            out["source_id"] = str(raw_id)
        for field in ("symbol", "path"):
            if val := str(entry.get(field) or "").strip():
                out[field] = val
        return out
    text = str(entry or "").strip()
    return {"id": seq_id, "content": text, "created_at": "", "kind": "memory", "_pre_superseded": False} if text else None


def _collect_hypothesis_records(
    *, records: Sequence[Mapping[str, Any] | str] | None, context: Any, brain: Any
) -> list[dict[str, Any]]:
    raw_items: list[Mapping[str, Any] | str] = list(records or ())
    if context is not None:
        for attr in ("retrieved_memories", "open_loops_lines"):
            seq = getattr(context, attr, None)
            if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes)):
                raw_items.extend(seq)
    if brain is not None:
        cache = getattr(brain, "_conclave_memory_cache", None)
        if isinstance(cache, Sequence) and not isinstance(cache, (str, bytes)):
            raw_items.extend(cache)
    return [rec for idx, item in enumerate(raw_items, start=1) if (rec := _normalize_record(item, idx)) is not None]


def _prepare_content_for_consolidation(content: str) -> str:
    """Prevent ``memory_consolidation._extract_claims`` from truncating at '.' in ``path::symbol``."""
    refs: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        orig_path, sym = match.group(1), match.group(2)
        if orig_path not in refs:
            refs.append(orig_path)
        return f"{orig_path.replace('.', '_')}::{sym}"

    rewritten = _PATH_SYM_RE.sub(_sub, str(content or ""))
    return f"{rewritten} [ref: {', '.join(refs)}]" if refs else rewritten


def _extract_record_refs(rec: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """Return ``(exact_refs, path_refs)`` normalized from a consolidated record."""
    exact: set[str] = set()
    paths: set[str] = set()
    sym_field = str(rec.get("symbol") or "").strip().removesuffix("()")
    if sym_field:
        exact.add(sym_field)
    if raw_p := str(rec.get("path") or "").strip():
        np = _norm_path(raw_p)
        paths.add(np)
        exact.add(np)
        if sym_field:
            exact.add(f"{np}::{sym_field}")
    content = str(rec.get("content") or "")
    for m in _INLINE_TICK_RE.finditer(content):
        if tok := m.group(1).strip().removesuffix("()"):
            exact.add(tok.replace("\\", "/").lstrip("./"))
    for m in _PATH_SYM_RE.finditer(content):
        np, sym = _norm_path(m.group(1)), m.group(2).removesuffix("()")
        exact.update((f"{np}::{sym}", sym))
        paths.add(np)
    for m in _REL_PATH_RE.finditer(content):
        np = _norm_path(m.group(1))
        paths.add(np)
        exact.add(np)
    for m in _SYMBOL_RE.finditer(content):
        exact.add(m.group(0))
    return exact, paths


def _build_superseded_index(
    normalized: list[dict[str, Any]], root: Path
) -> tuple[dict[str, tuple[str, Any, str]], set[str], dict[str, Any]]:
    orig_by_id = {int(r["id"]): r for r in normalized}
    pre_sup_ids = {int(r["id"]) for r in normalized if r.get("_pre_superseded")}
    clean_input = [
        {**{k: v for k, v in r.items() if k != "_pre_superseded"}, "content": _prepare_content_for_consolidation(r["content"])}
        for r in normalized
    ]
    report = memory_consolidation.consolidate_and_supersede(clean_input, workspace_root=root, include_superseded=True)
    active_recs: list[Mapping[str, Any]] = []
    superseded_recs: list[Mapping[str, Any]] = list(report.get("superseded") or ())
    for rec in report.get("active") or ():
        (superseded_recs if int(rec.get("id") or 0) in pre_sup_ids else active_recs).append(rec)

    active_exact: set[str] = set()
    for rec in active_recs:
        ex, _ = _extract_record_refs(orig_by_id.get(int(rec.get("id") or 0), rec))
        active_exact |= ex

    superseded_map: dict[str, tuple[str, Any, str]] = {}
    for rec in superseded_recs:
        rid = int(rec.get("id") or 0)
        reason = str(rec.get("supersede_reason") or "").strip() or ("disproven_hypothesis" if rid in pre_sup_ids else "superseded_by_rem")
        sup_by, conflict = rec.get("superseded_by"), str(rec.get("conflict_subject") or "").strip()
        ex, _ = _extract_record_refs(orig_by_id.get(rid, rec))
        for key in ex:
            if key not in active_exact:
                superseded_map.setdefault(key, (reason, sup_by, conflict))

    stats = dict(report.get("stats") or {})
    stats["pre_superseded_count"] = len(pre_sup_ids)
    return superseded_map, active_exact, stats


def _match_superseded(
    finding: ClaimFinding, superseded_map: Mapping[str, tuple[str, Any, str]], active_exact: set[str]
) -> tuple[str, Any, str] | None:
    raw_norm = finding.raw.strip().removesuffix("()").replace("\\", "/").lstrip("./")
    path_norm = _norm_path(finding.path)
    sym = finding.symbol.strip().removesuffix("()")
    candidates = [raw_norm]
    if path_norm and sym:
        candidates.append(f"{path_norm}::{sym}")
    if sym:
        candidates.append(sym)
        if "." in sym:
            candidates.append(sym.rsplit(".", 1)[-1])
    if path_norm and (not sym or (path_norm in superseded_map and path_norm not in active_exact)):
        candidates.append(path_norm)
    return next((superseded_map[k] for k in candidates if k and k not in active_exact and k in superseded_map), None)


def _annotate_reply(reply_text: str, falsified: Sequence[ClaimFinding], superseded: Sequence[ClaimFinding]) -> str:
    if not falsified and not superseded:
        return reply_text
    segments = _FENCED_SPLIT_RE.split(reply_text)
    repls = [(re.compile(rf"`{re.escape(f.raw)}(?:\(\))?`"), f"[superseded ref: {f.raw}]") for f in superseded if str(f.raw or "").strip()]
    repls.extend((re.compile(rf"`{re.escape(f.raw)}(?:\(\))?`"), f"[unverified ref: {f.raw}]") for f in falsified if str(f.raw or "").strip())
    for idx in range(0, len(segments), 2):
        seg = segments[idx]
        for pattern, replacement in repls:
            seg = pattern.sub(replacement, seg)
        segments[idx] = seg
    annotated = "".join(segments)
    parts: list[str] = []
    if superseded:
        parts.append(f"Excluded {len(superseded)} superseded citation(s): {'; '.join(f'{f.raw} ({f.reason})' for f in superseded[:4])}")
    if falsified and "[Verification notice:" not in reply_text:
        parts.append(f"Flagged {len(falsified)} unverified citation(s): {'; '.join(f'{f.raw} ({f.reason})' for f in falsified[:4])}")
    return f"{annotated}\n\n> **Claim Guard Notice:** {' | '.join(parts)}" if parts else annotated


def _skipped_result(reply: str, reason: str, repo_root: str, t0: float) -> RemClaimGuardResult:
    return RemClaimGuardResult(
        reply=reply, passed=True, checked=False, mutated=False, skipped_reason=reason,
        verified_count=0, falsified_count=0, superseded_count=0, verified=(), falsified=(), superseded=(),
        consolidation_stats={}, summary=f"REM claim guard skipped ({reason}).",
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2), timed_out=False, repo_root=repo_root,
    )


def _timed_out_result(
    reply: str, repo_root: str, t0: float, max_latency_ms: float, stats: dict[str, Any]
) -> RemClaimGuardResult:
    return RemClaimGuardResult(
        reply=reply, passed=True, checked=False, mutated=False, skipped_reason="latency_budget_exceeded",
        verified_count=0, falsified_count=0, superseded_count=0, verified=(), falsified=(), superseded=(),
        consolidation_stats=stats,
        summary=f"Latency cap ({max_latency_ms:.1f}ms) exceeded; returning unmutated draft.",
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2), timed_out=True, repo_root=repo_root,
    )


def _resolve_root(repo_root: str | Path | None, context: Any) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    ws = str(getattr(context, "workspace_path", "") or "").strip()
    return Path(ws).resolve() if ws and Path(ws).is_dir() else Path.cwd().resolve()


def verify_consolidated_reply(
    reply_text: str,
    *,
    repo_root: str | Path | None = None,
    problem: str = "",
    task_kind: str = "",
    records: Sequence[Mapping[str, Any] | str] | None = None,
    context: Any = None,
    brain: Any = None,
    max_latency_ms: float = 150.0,
    max_chunks: int = 16,
    require_coding_context: bool = True,
    defer_unverified_rewrite: bool = False,
) -> RemClaimGuardResult:
    """Verify inline citations against repo AST and REM-consolidated hypotheses."""
    t0 = time.monotonic()
    deadline = t0 + (max(0.0, float(max_latency_ms)) / 1000.0)
    text, root = str(reply_text or ""), _resolve_root(repo_root, context)
    root_str = str(root)
    if not text.strip():
        return _skipped_result(text, "empty_reply", root_str, t0)
    if not has_inline_backtick_citations(text):
        return _skipped_result(text, "no_inline_citations", root_str, t0)
    if require_coding_context and not is_coding_reply(text, problem=problem, task_kind=task_kind):
        return _skipped_result(text, "non_coding_reply", root_str, t0)

    if max_latency_ms <= 0.0 or time.monotonic() >= deadline:
        return _timed_out_result(text, root_str, t0, max_latency_ms, {})

    superseded_map: dict[str, tuple[str, Any, str]] = {}
    active_exact: set[str] = set()
    consolidation_stats: dict[str, Any] = {}
    if normalized := _collect_hypothesis_records(records=records, context=context, brain=brain):
        superseded_map, active_exact, consolidation_stats = _build_superseded_index(normalized, root)

    if time.monotonic() >= deadline:
        return _timed_out_result(text, root_str, t0, max_latency_ms, consolidation_stats)

    chunks = _chunk_non_fenced_text(_extract_non_fenced_text(text), max_chunks=max(1, int(max_chunks)))
    raw_verified, falsified_findings = [], []
    seen: set[tuple[str, str]] = set()
    for chunk in chunks:
        if time.monotonic() >= deadline:
            return _timed_out_result(text, root_str, t0, max_latency_ms, consolidation_stats)
        report = verify_draft_claims(chunk, repo_root=root)
        for finding in report.verified:
            if (key := (finding.kind, finding.raw)) not in seen:
                seen.add(key); raw_verified.append(finding)
        for finding in report.falsified:
            if (key := (finding.kind, finding.raw)) not in seen:
                seen.add(key); falsified_findings.append(finding)
        if time.monotonic() >= deadline:
            return _timed_out_result(text, root_str, t0, max_latency_ms, consolidation_stats)

    kept_verified, superseded_findings = [], []
    for finding in raw_verified:
        hit = _match_superseded(finding, superseded_map, active_exact) if superseded_map else None
        if hit is None:
            kept_verified.append(finding)
            continue
        reason, sup_by, conflict = hit
        detail = f"Superseded hypothesis ({reason}{f', conflict={conflict}' if conflict else ''}{f', by=#{sup_by}' if sup_by is not None else ''})."
        superseded_findings.append(ClaimFinding("superseded_hypothesis", finding.raw, "falsified", finding.path, finding.symbol, finding.line_start, finding.line_end, detail))

    annotated = _annotate_reply(
        text,
        () if defer_unverified_rewrite else falsified_findings,
        superseded_findings,
    )
    passed = not falsified_findings and not superseded_findings
    total = len(kept_verified) + len(falsified_findings) + len(superseded_findings)
    summary = (
        f"Verified {len(kept_verified)}/{total} citation(s); 0 falsified, 0 superseded."
        if passed
        else f"Flagged {len(falsified_findings)} falsified and {len(superseded_findings)} superseded citation(s) ({len(kept_verified)} verified)."
    )
    return RemClaimGuardResult(
        reply=annotated, passed=passed, checked=bool(chunks), mutated=annotated != text,
        skipped_reason="", verified_count=len(kept_verified), falsified_count=len(falsified_findings),
        superseded_count=len(superseded_findings), verified=tuple(f.to_dict() for f in kept_verified),
        falsified=tuple(f.to_dict() for f in falsified_findings), superseded=tuple(f.to_dict() for f in superseded_findings),
        consolidation_stats=consolidation_stats, summary=summary,
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2), timed_out=False, repo_root=root_str,
    )
