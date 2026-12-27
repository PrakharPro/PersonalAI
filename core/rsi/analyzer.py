from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
import inspect
import json
import logging
import re
from typing import Any, Literal

from core.memory import format_activity_micro_entry
from core.rsi.config import (
    RSIConfig,
    is_forbidden_secret_path,
    is_protected_safety_path,
    sanitize_rsi_text,
)

logger = logging.getLogger(__name__)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


class ProposalRejectedError(ValueError):
    """Raised when an RSI proposal targets immutable Root-of-Trust or secret paths."""


def normalize_slug(raw_slug: str, *, fallback: str = "rsi-upgrade") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", str(raw_slug or "").strip().lower()).strip("-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:48].rstrip("-") or fallback


def _as_str_tuple(raw: Any, *, max_items: int = 30, max_item_len: int = 260) -> tuple[str, ...]:
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes, Mapping)):
        return ()
    out: list[str] = []
    for item in raw:
        val = sanitize_rsi_text(item, max_len=max_item_len, single_line=True)
        if val:
            out.append(val)
        if len(out) >= max_items:
            break
    return tuple(out)


def _parse_optional_pos_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


@dataclass(frozen=True, slots=True)
class RSIProposal:
    """Structured self-improvement proposal scoped to an isolated git worktree."""

    slug: str
    title: str
    problem_statement: str
    user_value: str
    proposed_architecture: str
    files_in_scope: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    touches_overlay: bool = False
    backlog_id: int | None = None
    entry_point_wiring: str = ""
    backlog_ids: tuple[int, ...] = ()
    bundle: dict[str, Any] | None = None

    @property
    def bundle_size(self) -> int:
        if isinstance(self.bundle, Mapping):
            raw_sz = self.bundle.get("bundle_size")
            if isinstance(raw_sz, int) and raw_sz > 0:
                return raw_sz
            steps = self.bundle.get("steps")
            if isinstance(steps, (list, tuple)) and steps:
                return len(steps)
        if self.backlog_ids:
            return max(1, len(self.backlog_ids))
        return 1

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "slug": self.slug,
            "title": self.title,
            "problem_statement": self.problem_statement,
            "user_value": self.user_value,
            "proposed_architecture": self.proposed_architecture,
            "files_in_scope": list(self.files_in_scope),
            "acceptance_criteria": list(self.acceptance_criteria),
            "touches_overlay": bool(self.touches_overlay),
        }
        if self.backlog_id is not None:
            out["backlog_id"] = int(self.backlog_id)
        if self.backlog_ids:
            out["backlog_ids"] = [int(x) for x in self.backlog_ids if int(x) > 0]
        if self.entry_point_wiring:
            out["entry_point_wiring"] = self.entry_point_wiring
        if isinstance(self.bundle, Mapping) and self.bundle:
            out["bundle"] = dict(self.bundle)
        return out

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        fallback_problem: str = "",
    ) -> RSIProposal:
        title = sanitize_rsi_text(data.get("title", ""), max_len=140, single_line=True)
        slug = normalize_slug(str(data.get("slug", "") or title))
        if not title:
            title = slug.replace("-", " ").title()
        problem = sanitize_rsi_text(data.get("problem_statement", ""), max_len=8000)
        if not problem and fallback_problem:
            problem = sanitize_rsi_text(fallback_problem, max_len=8000)
        value = sanitize_rsi_text(data.get("user_value", ""), max_len=2400)
        arch = sanitize_rsi_text(data.get("proposed_architecture", ""), max_len=16000)
        files = _as_str_tuple(data.get("files_in_scope", ()), max_items=36, max_item_len=260)
        criteria = _as_str_tuple(data.get("acceptance_criteria", ()), max_items=24, max_item_len=600)
        touches_overlay = bool(data.get("touches_overlay", False)) or any(
            f.replace("\\", "/").strip().lower() == "ui/overlay.py" for f in files
        )
        backlog_id = _parse_optional_pos_int(data.get("backlog_id"))
        raw_bids = data.get("backlog_ids")
        parsed_bids: list[int] = []
        if isinstance(raw_bids, Iterable) and not isinstance(raw_bids, (str, bytes, Mapping)):
            for rb in raw_bids:
                pb = _parse_optional_pos_int(rb)
                if pb is not None and pb not in parsed_bids:
                    parsed_bids.append(pb)
        if not parsed_bids and backlog_id is not None:
            parsed_bids.append(backlog_id)
        raw_bundle = data.get("bundle")
        bundle_dict = dict(raw_bundle) if isinstance(raw_bundle, Mapping) and raw_bundle else None
        entry_point_wiring = sanitize_rsi_text(data.get("entry_point_wiring", ""), max_len=900, single_line=True)
        if not problem:
            raise ValueError("RSIProposal missing problem_statement and no fallback_problem provided")
        if not arch:
            raise ValueError("RSIProposal missing proposed_architecture")
        return cls(
            slug=slug,
            title=title,
            problem_statement=problem,
            user_value=value or "Improves companion reliability and developer capability.",
            proposed_architecture=arch,
            files_in_scope=files,
            acceptance_criteria=criteria or ("Targeted pytest and verification checks pass.",),
            touches_overlay=touches_overlay,
            backlog_id=backlog_id,
            entry_point_wiring=entry_point_wiring,
            backlog_ids=tuple(parsed_bids),
            bundle=bundle_dict,
        )


@dataclass(frozen=True, slots=True)
class PlanReviewResult:
    """Typed review result retained for backward-compatible imports."""

    verdict: Literal["APPROVE_BUILD", "REVISE", "REJECT"]
    critique: str
    issues: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "critique": self.critique,
            "issues": list(self.issues),
        }


def validate_proposal_safety(proposal: RSIProposal) -> tuple[bool, str]:
    """Validate deterministic Minimal Root-of-Trust path boundaries on `files_in_scope`."""
    for idx, rel_path in enumerate(proposal.files_in_scope):
        if is_forbidden_secret_path(rel_path):
            return (
                False,
                f"Forbidden secret/git path in files_in_scope[{idx}]: {rel_path!r}",
            )
        if is_protected_safety_path(rel_path):
            return (
                False,
                f"Immutable Root-of-Trust path in files_in_scope[{idx}]: {rel_path!r}",
            )
    return True, "ok"


class RSIAnalyzer:
    """Lean RSI telemetry collector feeding `RSIScout` and `RSIOrchestrator` (AGY-Unified)."""

    def __init__(
        self,
        *,
        brain: Any,
        memory: Any,
        config: RSIConfig | Mapping[str, Any] | None = None,
    ) -> None:
        self.brain = brain
        self.memory = memory
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)
        self.last_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0}
        self.last_no_upgrade_reason: str = ""

    async def _collect_telemetry(
        self,
        *,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        activity_lines: list[str] = []
        tool_failures: list[str] = []
        trusted_user_turns: list[str] = []

        if self.memory is not None:
            if hasattr(self.memory, "get_activity_log"):
                log_kwargs: dict[str, Any] = {
                    "days": 7,
                    "limit": 60,
                    "now": now_utc,
                }
                try:
                    sig = inspect.signature(self.memory.get_activity_log)
                    if "exclude_untrusted" in sig.parameters:
                        log_kwargs["exclude_untrusted"] = True
                except Exception:
                    pass
                rows = await asyncio.to_thread(
                    self.memory.get_activity_log,
                    **log_kwargs,
                )
                for row in rows:
                    act_type = str(row.get("action_type", "")).strip().lower()
                    if act_type == "quiz_asked":
                        continue
                    formatted = format_activity_micro_entry(row, max_summary_len=160)
                    activity_lines.append(formatted)
                    summary_low = str(row.get("summary", "")).lower()
                    if act_type == "tool_denied" or (
                        act_type == "tool_call" and (" err:" in summary_low or " denied:" in summary_low)
                    ):
                        tool_failures.append(formatted)

            if hasattr(self.memory, "list_trusted_user_chat_turns"):
                user_rows = await asyncio.to_thread(
                    self.memory.list_trusted_user_chat_turns,
                    limit=30,
                    days=7,
                    now=now_utc,
                )
                for row in user_rows:
                    if str(row.get("role", "")).strip().lower() != "user":
                        continue
                    ts = sanitize_rsi_text(row.get("created_at", ""), max_len=32, single_line=True)
                    content = sanitize_rsi_text(row.get("content", ""), max_len=240, single_line=True)
                    if content:
                        trusted_user_turns.append(f"{ts} | {content}")

        snapshot_clean: dict[str, Any] = {}
        if isinstance(self_inspect_snapshot, Mapping):
            try:
                snap_copy = dict(self_inspect_snapshot)
                snap_copy.pop("active_window_title", None)
                snap_copy.pop("active_window_process", None)
                raw_snap = json.dumps(snap_copy, ensure_ascii=True, sort_keys=True)
                snapshot_clean = json.loads(sanitize_rsi_text(raw_snap, max_len=4000))
            except Exception:
                snapshot_clean = {}

        from core.rsi.capability_scorecard import compute_capability_scorecard

        scorecard = await asyncio.to_thread(
            compute_capability_scorecard,
            memory=self.memory,
            tool_failures_7d=len(tool_failures),
        )

        return {
            "activity_log_7d": activity_lines[:40],
            "recent_tool_failures": tool_failures[:20],
            "trusted_user_chat_turns": trusted_user_turns[:25],
            "self_inspect": snapshot_clean,
            "capability_scorecard": scorecard,
        }
