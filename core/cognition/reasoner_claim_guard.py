"""Response-path claim falsification guard for CelestiaReasoner.

Verifies inline backtick path, line, and AST symbol citations in coding replies
against ``repo_root`` via ``core.cognition.claim_verifier.verify_draft_claims``
under a strict latency budget, and annotates falsified references outside
fenced code blocks before delivery.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import re
import time
from typing import Any

from core.cognition.claim_verifier import ClaimFinding, verify_draft_claims

_FENCED_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")
_CODE_HINT_RE = re.compile(
    r"(::|#L\d+|:\d+|[/\\]|\.(?:py|ts|tsx|js|jsx|json|toml|ya?ml|sql|md|ps1|sh)\b"
    r"|^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_.]*(?:\(\))?$)",
    re.IGNORECASE,
)
_CODING_KEYWORDS_RE = re.compile(
    r"\b(?:function|class|method|module|file|symbol|import|bug|error|fix|patch|"
    r"refactor|implement|test|pytest|traceback|endpoint|code|script|reasoner|pipeline)\b",
    re.IGNORECASE,
)
_CODING_TASK_KINDS: frozenset[str] = frozenset(
    {"coding", "code", "debugging", "debug", "refactor", "architecture", "engineering", "reasoning"}
)


@dataclass(frozen=True, slots=True)
class ClaimGuardResult:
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
            "summary": self.summary,
            "elapsed_ms": self.elapsed_ms,
            "timed_out": self.timed_out,
            "repo_root": self.repo_root,
        }


def _extract_non_fenced_text(text: str) -> str:
    segments = _FENCED_SPLIT_RE.split(text)
    return "\n".join(segments[idx] for idx in range(0, len(segments), 2))


def has_inline_backtick_citations(text: str) -> bool:
    """Return True if ``text`` contains at least one inline backtick span outside code fences."""
    non_fenced = _extract_non_fenced_text(str(text or ""))
    return _INLINE_TICK_RE.search(non_fenced) is not None


def is_coding_reply(reply_text: str, *, problem: str = "", task_kind: str = "") -> bool:
    """Heuristically classify whether a reply belongs to a coding or engineering context."""
    if str(task_kind or "").strip().lower() in _CODING_TASK_KINDS:
        return True
    non_fenced = _extract_non_fenced_text(str(reply_text or ""))
    for match in _INLINE_TICK_RE.finditer(non_fenced):
        token = match.group(1).strip()
        if token and _CODE_HINT_RE.search(token):
            return True
    return bool(
        _CODING_KEYWORDS_RE.search(str(problem or ""))
        or _CODING_KEYWORDS_RE.search(non_fenced)
    )


def _chunk_non_fenced_text(
    non_fenced: str,
    *,
    max_chunk_chars: int = 1600,
    max_chunks: int = 16,
) -> list[str]:
    text = str(non_fenced or "").strip()
    if not text:
        return []
    if len(text) <= max_chunk_chars:
        return [text]

    chunks: list[str] = []
    current_parts: list[str] = []
    current_len = 0
    for block in text.split("\n\n"):
        lines = [block] if len(block) <= max_chunk_chars else block.splitlines()
        for piece in lines:
            piece_len = len(piece)
            if current_parts and current_len + piece_len + 1 > max_chunk_chars:
                chunks.append("\n".join(current_parts))
                current_parts = []
                current_len = 0
                if len(chunks) >= max_chunks:
                    return chunks
            current_parts.append(piece)
            current_len += piece_len + 1
    if current_parts and len(chunks) < max_chunks:
        chunks.append("\n".join(current_parts))
    return chunks


def _annotate_falsified_reply(reply_text: str, falsified: Sequence[ClaimFinding]) -> str:
    """Replace falsified backtick citations outside fenced blocks and append a notice."""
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
    items = "; ".join(f"{f.raw} ({f.reason})" for f in falsified[:5])
    return (
        f"{annotated}\n\n"
        f"> **Claim Guard Notice:** Flagged {len(falsified)} unverified citation(s): {items}"
    )


def _skipped_result(reply: str, reason: str, repo_root: str, t0: float) -> ClaimGuardResult:
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return ClaimGuardResult(
        reply=reply,
        passed=True,
        checked=False,
        mutated=False,
        skipped_reason=reason,
        verified_count=0,
        falsified_count=0,
        verified=(),
        falsified=(),
        summary=f"Claim guard skipped ({reason}).",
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
    max_latency_ms: float = 150.0,
    max_chunks: int = 16,
    require_coding_context: bool = True,
) -> ClaimGuardResult:
    """Verify inline citations in a reply within ``max_latency_ms`` and flag fabricated refs."""
    t0 = time.perf_counter()
    text = str(reply_text or "")
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    root_str = str(root)

    if not text.strip():
        return _skipped_result(text, "empty_reply", root_str, t0)
    if not has_inline_backtick_citations(text):
        return _skipped_result(text, "no_inline_citations", root_str, t0)
    if require_coding_context and not is_coding_reply(text, problem=problem, task_kind=task_kind):
        return _skipped_result(text, "non_coding_reply", root_str, t0)

    non_fenced = _extract_non_fenced_text(text)
    chunks = _chunk_non_fenced_text(non_fenced, max_chunks=max(1, int(max_chunks)))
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
            key = (finding.kind, finding.raw)
            if key not in seen_keys:
                seen_keys.add(key)
                verified_findings.append(finding)
        for finding in report.falsified:
            key = (finding.kind, finding.raw)
            if key not in seen_keys:
                seen_keys.add(key)
                falsified_findings.append(finding)
        if (time.perf_counter() - t0) * 1000.0 >= max_latency_ms:
            timed_out = True
            break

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
    return ClaimGuardResult(
        reply=annotated,
        passed=passed,
        checked=bool(chunks) and (total_checked > 0 or not timed_out),
        mutated=mutated,
        skipped_reason="",
        verified_count=len(verified_findings),
        falsified_count=len(falsified_findings),
        verified=tuple(f.to_dict() for f in verified_findings),
        falsified=tuple(f.to_dict() for f in falsified_findings),
        summary=summary,
        elapsed_ms=elapsed_ms,
        timed_out=timed_out,
        repo_root=root_str,
    )
