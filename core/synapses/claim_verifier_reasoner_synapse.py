"""Lean claim-verification synapse bridging ``claim_verifier`` into ``CelestiaReasoner``.

Wraps ``core.cognition.claim_verifier.verify_draft_claims`` and adds real
filesystem-backed verification for inline quantitative line-count/LOC claims
so high-stakes reasoner outputs surface falsified ``ClaimFinding`` records
before delivery.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from core.cognition.claim_verifier import (
    ClaimFinding,
    verify_draft_claims,
)

_FENCED_RE = re.compile(r"```[\s\S]*?```")
_DRIVE_OR_UNC_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\|//)")
_PATH_THEN_LOC_RE = re.compile(
    r"`([^`\n]+)`\s*(?:\(\s*(?:~|approx\.?\s*)?(\d+)\s*(?:lines?|loc)\s*\)"
    r"|\b(?:has|contains|is|with)\s+(?:~|approx\.?\s*)?(\d+)\s*(?:lines?|loc)\b)",
    re.IGNORECASE,
)
_LOC_THEN_PATH_RE = re.compile(
    r"\b(\d+)\s*(?:lines?|loc)\s+(?:in|of)\s+`([^`\n]+)`",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ReasonerClaimAudit:
    """Structured claim-audit result returned to ``CelestiaReasoner`` callers."""

    repo_root: str
    passed: bool
    checked_count: int
    verified: tuple[ClaimFinding, ...]
    falsified: tuple[ClaimFinding, ...]
    findings: tuple[ClaimFinding, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "passed": self.passed,
            "checked_count": self.checked_count,
            "verified_count": len(self.verified),
            "falsified_count": len(self.falsified),
            "verified": [f.to_dict() for f in self.verified],
            "falsified": [f.to_dict() for f in self.falsified],
            "findings": [f.to_dict() for f in self.findings],
            "summary": self.summary,
        }


def _strip_fenced_blocks(text: str) -> str:
    return _FENCED_RE.sub("", str(text or ""))


def _resolve_safe_path(root: Path, raw_path: str) -> tuple[Path | None, str, str | None]:
    raw = str(raw_path or "").strip()
    if "\x00" in raw:
        return None, raw, "Path contains NUL byte."
    norm = raw.replace("\\", "/")
    if _DRIVE_OR_UNC_RE.match(raw) or _DRIVE_OR_UNC_RE.match(norm) or norm.startswith("/"):
        return None, norm, "Path escapes repo_root (absolute path not allowed)."
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return None, raw, "Empty path reference."
    try:
        resolved = (root / norm).resolve(strict=False)
    except (OSError, ValueError) as exc:
        return None, norm, f"Invalid path syntax: {exc}"
    if resolved != root and not resolved.is_relative_to(root):
        return None, norm, "Path escapes repo_root via traversal."
    return resolved, norm, None


def _check_quantitative_line_claims(
    stripped_text: str,
    root: Path,
    seen_keys: set[tuple[str, str]],
) -> list[ClaimFinding]:
    extra: list[ClaimFinding] = []
    candidates: list[tuple[str, str, int]] = []

    for match in _PATH_THEN_LOC_RE.finditer(stripped_text):
        raw_path = match.group(1).strip()
        count_str = match.group(2) or match.group(3)
        if raw_path and count_str:
            candidates.append((match.group(0).strip(), raw_path, int(count_str)))

    for match in _LOC_THEN_PATH_RE.finditer(stripped_text):
        count_str = match.group(1)
        raw_path = match.group(2).strip()
        if raw_path and count_str:
            candidates.append((match.group(0).strip(), raw_path, int(count_str)))

    for raw_claim, raw_path, claimed_lines in candidates:
        resolved, norm_path, err = _resolve_safe_path(root, raw_path)
        if err or resolved is None:
            finding = ClaimFinding(
                kind="path_escape",
                raw=raw_path,
                status="falsified",
                path=norm_path,
                reason=err or "Path escapes repo_root.",
            )
        elif not resolved.is_file():
            finding = ClaimFinding(
                kind="missing_path",
                raw=raw_path,
                status="falsified",
                path=norm_path,
                reason="File does not exist for line-count claim.",
            )
        else:
            try:
                actual_lines = len(resolved.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError as exc:
                finding = ClaimFinding(
                    kind="line_count_claim",
                    raw=raw_claim,
                    status="falsified",
                    path=norm_path,
                    reason=f"Unable to read file to verify line count: {exc}",
                )
            else:
                if actual_lines == claimed_lines:
                    finding = ClaimFinding(
                        kind="line_count_claim",
                        raw=raw_claim,
                        status="verified",
                        path=norm_path,
                        line_start=1,
                        line_end=actual_lines,
                        reason=f"Line count verified ({actual_lines} lines).",
                    )
                else:
                    finding = ClaimFinding(
                        kind="line_count_claim",
                        raw=raw_claim,
                        status="falsified",
                        path=norm_path,
                        line_start=1,
                        line_end=actual_lines,
                        reason=f"Claimed {claimed_lines} line(s), actual {actual_lines} line(s).",
                    )
        key = (finding.kind, finding.raw)
        if key not in seen_keys:
            seen_keys.add(key)
            extra.append(finding)
    return extra


def verify_reasoner_claims(
    draft_text: str,
    *,
    repo_root: str | Path | None = None,
    check_line_counts: bool = True,
) -> ReasonerClaimAudit:
    """Verify cited paths, AST symbols, and quantitative line-count claims in a reasoner draft."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    text = str(draft_text or "")
    if not text.strip():
        return ReasonerClaimAudit(
            repo_root=str(root),
            passed=True,
            checked_count=0,
            verified=(),
            falsified=(),
            findings=(),
            summary="No draft claims to verify.",
        )

    report = verify_draft_claims(text, repo_root=root)
    merged_verified: list[ClaimFinding] = list(report.verified)
    merged_falsified: list[ClaimFinding] = list(report.falsified)
    seen_keys: set[tuple[str, str]] = {(f.kind, f.raw) for f in merged_verified}
    seen_keys.update((f.kind, f.raw) for f in merged_falsified)

    if check_line_counts:
        stripped = _strip_fenced_blocks(text)
        for finding in _check_quantitative_line_claims(stripped, root, seen_keys):
            if finding.status == "verified":
                merged_verified.append(finding)
            else:
                merged_falsified.append(finding)

    verified = tuple(merged_verified)
    falsified = tuple(merged_falsified)
    findings = verified + falsified
    passed = len(falsified) == 0
    summary = (
        f"Verified {len(verified)}/{len(findings)} citation(s); 0 falsified."
        if passed
        else f"Falsified {len(falsified)}/{len(findings)} citation(s) ({len(verified)} verified)."
    )
    return ReasonerClaimAudit(
        repo_root=str(root),
        passed=passed,
        checked_count=len(findings),
        verified=verified,
        falsified=falsified,
        findings=findings,
        summary=summary,
    )
