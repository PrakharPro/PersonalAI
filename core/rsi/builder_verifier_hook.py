from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any

from core.rsi.config import sanitize_rsi_text
from core.rsi.verifier import inspect_worktree_safety_diff

logger = logging.getLogger(__name__)

_CLEAN_WORKTREE_NOTICE = "Worktree contains zero modified or added files."


@dataclass(frozen=True, slots=True)
class PreBuildInspectionResult:
    """Result of inspecting a worktree before running a native builder turn."""

    safety_ok: bool
    touches_overlay: bool
    changed_files: tuple[str, ...]
    violations: tuple[str, ...]
    diff_stat: str
    skipped: bool = False
    skip_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "safety_ok": self.safety_ok,
            "touches_overlay": self.touches_overlay,
            "changed_files": list(self.changed_files),
            "violations": list(self.violations),
            "diff_stat": self.diff_stat,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
        }


def inspect_before_build(
    worktree_path: Path,
    *,
    base_ref: str = "HEAD",
    rsi_mode: bool = True,
    allow_clean_worktree: bool = True,
) -> PreBuildInspectionResult:
    """Run `inspect_worktree_safety_diff` before a native worktree build starts.

    Freshly created RSI worktrees have zero edits prior to the builder's first
    turn, so `allow_clean_worktree=True` ignores only the empty-diff notice while
    still failing on secrets, protected paths, dangerous patterns, or git errors.
    """
    if not rsi_mode:
        return PreBuildInspectionResult(
            safety_ok=True,
            touches_overlay=False,
            changed_files=(),
            violations=(),
            diff_stat="",
            skipped=True,
            skip_reason="rsi_mode_disabled",
        )

    safety_ok, touches_overlay, changed_files, violations, diff_stat = inspect_worktree_safety_diff(
        worktree_path,
        base_ref=base_ref,
    )
    if allow_clean_worktree:
        blocking_violations = tuple(v for v in violations if v != _CLEAN_WORKTREE_NOTICE)
        effective_ok = len(blocking_violations) == 0
    else:
        blocking_violations = violations
        effective_ok = bool(safety_ok)

    if not effective_ok:
        logger.warning(
            "Pre-build safety inspection blocked worktree %s: %s",
            worktree_path,
            "; ".join(blocking_violations),
        )

    return PreBuildInspectionResult(
        safety_ok=effective_ok,
        touches_overlay=touches_overlay,
        changed_files=changed_files,
        violations=blocking_violations,
        diff_stat=diff_stat,
    )


def format_prebuild_rejection(result: PreBuildInspectionResult) -> str:
    """Format a concise single-line rejection message for a failed pre-build check."""
    if not result.violations:
        return "Pre-build worktree safety inspection failed."
    joined = "; ".join(result.violations)
    return sanitize_rsi_text(
        f"Pre-build worktree safety inspection failed: {joined}",
        max_len=600,
        single_line=True,
    )
