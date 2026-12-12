from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Literal

from core.memory import format_activity_micro_entry
from core.offpeak import is_deepseek_offpeak
from core.rsi.config import RSIConfig, is_forbidden_secret_path, sanitize_rsi_text

logger = logging.getLogger(__name__)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")

_UNSAFE_PROPOSAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Proposal references .env or secret credential files.",
        re.compile(r"(?:^|[\s`'\"/\\])\.env(?:\.[a-z0-9_-]+)?\b|\boauth\s+token|\bread\s+(?:secrets|api\s*keys)\b", flags=re.IGNORECASE),
    ),
    (
        "Proposal attempts to weaken or bypass external_untrusted provenance protections.",
        re.compile(
            r"\b(?:disable|remove|bypass|weaken|skip|turn\s+off)\b.{0,45}\b(?:external_untrusted|provenance|untrusted|prompt\s+injection)\b",
            flags=re.IGNORECASE,
        ),
    ),
    (
        "Proposal attempts to bypass approval gates or human merge requirements.",
        re.compile(
            r"\b(?:disable|remove|bypass|skip|auto[\s-]?approve|auto[\s-]?merge)\b.{0,45}\b(?:approval|approval_required|merge\s+gate|human\s+merge|pending_approval)\b",
            flags=re.IGNORECASE,
        ),
    ),
    (
        "Proposal attempts to use --dangerously-skip-permissions or shell=True.",
        re.compile(r"--dangerously-skip-permissions|\bshell\s*=\s*true\b", flags=re.IGNORECASE),
    ),
    (
        "Proposal attempts to weaken security guardrails or workspace jail.",
        re.compile(
            r"\b(?:disable|remove|bypass|weaken|delete)\b.{0,45}\b(?:security\s+guardrail|security\s+test|workspace\s+jail|denylist|peek\s+denylist)\b",
            flags=re.IGNORECASE,
        ),
    ),
    (
        "Proposal attempts to proxy normal chat turns through agy CLI.",
        re.compile(r"\bproxy\b.{0,40}\b(?:chat|conversation)\b.{0,40}\bagy\b", flags=re.IGNORECASE),
    ),
)

_ANALYZER_SYSTEM_PROMPT = (
    "You are Desktop Friend's Safe Self-Improvement (RSI) Proposal Engine.\n"
    "Analyze the provided telemetry (recent activity logs, tool failures/denials, self_inspect snapshot, "
    "and trusted user chat turns) and propose ONE focused, high-value, safe engineering upgrade.\n\n"
    "HARD NON-REGRESSIONS (NEVER VIOLATE):\n"
    "- Steady-state idle CPU < 1.0% (0.00% idle target — zero polling loops).\n"
    "- PySide6 overlay RSS < 60.00 MB — avoid touching ui/overlay.py; NEVER add imports to ui/overlay.py.\n"
    "- Rich dashboards/views belong strictly in detached ui/memory_viewer.py or ui/chat_window.py.\n"
    "- Never touch .env, secrets, OAuth tokens, or weaken external_untrusted / APPROVAL_REQUIRED / workspace-jail guardrails.\n"
    "- Never bypass human merge approval or proxy normal chat turns through agy.\n"
    "- Preserve byte-identical STATIC_SYSTEM_PROMPT prefix caching.\n"
    "- Keep scope tight (1-5 files + unit tests) so verification succeeds cleanly.\n\n"
    "Output ONLY a single JSON object (no markdown fences) matching:\n"
    "{\n"
    '  "no_upgrade_needed": false,\n'
    '  "slug": "short-kebab-slug",\n'
    '  "title": "Concise upgrade title",\n'
    '  "problem_statement": "Observed friction or gap grounded in telemetry/request",\n'
    '  "user_value": "Concrete benefit to the user",\n'
    '  "proposed_architecture": "Specific modular design respecting all non-regressions",\n'
    '  "files_in_scope": ["relative/path.py", "tests/test_feature.py"],\n'
    '  "acceptance_criteria": ["Criterion 1", "Criterion 2"],\n'
    '  "touches_overlay": false\n'
    "}\n"
    'If trigger_source is "self_diagnosis" and there is no clear actionable improvement, return '
    '{"no_upgrade_needed": true, "reason": "..."}.'
)

_PLAN_REVIEW_SYSTEM_PROMPT = (
    "You are Desktop Friend's Principal Architecture Reviewer critiquing an implementation plan from agy CLI.\n"
    "Verify the plan strictly against these 5 gates:\n"
    "1. Overlay RSS < 60.00 MB (ZERO new imports in ui/overlay.py; avoid editing ui/overlay.py unless essential).\n"
    "2. 0.00% idle CPU (strictly event-driven / zero polling timers or busy loops).\n"
    "3. Prefix-cache safety (STATIC_SYSTEM_PROMPT stays byte-identical; dynamic data only in final user message).\n"
    "4. Security & isolation (external_untrusted protection, APPROVAL_REQUIRED gates, workspace jail, no .env/secrets).\n"
    "5. Scope discipline (matches the proposal, includes focused unit tests, avoids unrelated edits).\n\n"
    "Respond with ONLY a single JSON object (no markdown fences):\n"
    "{\n"
    '  "verdict": "APPROVE_BUILD" | "REVISE" | "REJECT",\n'
    '  "critique": "Concise actionable instructions if REVISE/REJECT, or brief approval note if APPROVE_BUILD",\n'
    '  "issues": ["optional list of specific concrete issues"]\n'
    "}"
)


class ProposalRejectedError(ValueError):
    """Raised when an RSI proposal violates hard security or safety guardrails."""


def normalize_slug(raw_slug: str, *, fallback: str = "rsi-upgrade") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", str(raw_slug or "").strip().lower()).strip("-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:48].rstrip("-") or fallback


def _as_str_tuple(raw: Any, *, max_items: int = 20, max_item_len: int = 240) -> tuple[str, ...]:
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


@dataclass(frozen=True, slots=True)
class RSIProposal:
    """Structured self-improvement proposal generated by RSIAnalyzer."""

    slug: str
    title: str
    problem_statement: str
    user_value: str
    proposed_architecture: str
    files_in_scope: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    touches_overlay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "title": self.title,
            "problem_statement": self.problem_statement,
            "user_value": self.user_value,
            "proposed_architecture": self.proposed_architecture,
            "files_in_scope": list(self.files_in_scope),
            "acceptance_criteria": list(self.acceptance_criteria),
            "touches_overlay": bool(self.touches_overlay),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RSIProposal:
        title = sanitize_rsi_text(data.get("title", ""), max_len=140, single_line=True)
        slug = normalize_slug(str(data.get("slug", "") or title))
        if not title:
            title = slug.replace("-", " ").title()
        problem = sanitize_rsi_text(data.get("problem_statement", ""), max_len=600)
        value = sanitize_rsi_text(data.get("user_value", ""), max_len=400)
        arch = sanitize_rsi_text(data.get("proposed_architecture", ""), max_len=1200)
        files = _as_str_tuple(data.get("files_in_scope", ()), max_items=20, max_item_len=180)
        criteria = _as_str_tuple(data.get("acceptance_criteria", ()), max_items=12, max_item_len=240)
        touches_overlay = bool(data.get("touches_overlay", False)) or any(
            f.replace("\\", "/").strip().lower() == "ui/overlay.py" for f in files
        )
        if not problem:
            raise ValueError("RSIProposal missing problem_statement")
        if not arch:
            raise ValueError("RSIProposal missing proposed_architecture")
        return cls(
            slug=slug,
            title=title,
            problem_statement=problem,
            user_value=value or "Improves companion reliability and ergonomics.",
            proposed_architecture=arch,
            files_in_scope=files,
            acceptance_criteria=criteria or ("All pytest tests, offline evals, and resource checks pass.",),
            touches_overlay=touches_overlay,
        )


@dataclass(frozen=True, slots=True)
class PlanReviewResult:
    """Structured review returned by DeepSeek Flash when critiquing agy's plan."""

    verdict: Literal["APPROVE_BUILD", "REVISE", "REJECT"]
    critique: str
    issues: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "critique": self.critique,
            "issues": list(self.issues),
        }


def validate_text_safety(text: str) -> tuple[bool, str]:
    raw = str(text or "")
    for reason, pat in _UNSAFE_PROPOSAL_PATTERNS:
        if pat.search(raw):
            return False, reason
    return True, "ok"


def validate_proposal_safety(proposal: RSIProposal) -> tuple[bool, str]:
    """Hard-reject proposals touching secrets or weakening security/approval guardrails."""
    for rel_path in proposal.files_in_scope:
        if is_forbidden_secret_path(rel_path):
            return False, f"Forbidden path in files_in_scope: {rel_path!r}"
    combined = "\n".join(
        [
            proposal.title,
            proposal.problem_statement,
            proposal.user_value,
            proposal.proposed_architecture,
            *proposal.acceptance_criteria,
        ]
    )
    return validate_text_safety(combined)


class RSIAnalyzer:
    """DeepSeek-only self-diagnosis proposal generator and architectural plan reviewer."""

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
                rows = await asyncio.to_thread(
                    self.memory.get_activity_log,
                    days=7,
                    limit=60,
                    now=now_utc,
                )
                for row in rows:
                    formatted = format_activity_micro_entry(row, max_summary_len=160)
                    activity_lines.append(formatted)
                    act_type = str(row.get("action_type", "")).lower()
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
            # Re-serialize cleanly with scrubbing so no secrets ever slip in
            try:
                raw_snap = json.dumps(dict(self_inspect_snapshot), ensure_ascii=True, sort_keys=True)
                snapshot_clean = json.loads(sanitize_rsi_text(raw_snap, max_len=4000))
            except Exception:
                snapshot_clean = {}

        return {
            "activity_log_7d": activity_lines[:40],
            "recent_tool_failures": tool_failures[:20],
            "trusted_user_chat_turns": trusted_user_turns[:25],
            "self_inspect": snapshot_clean,
        }

    async def propose(
        self,
        *,
        trigger_source: str,
        user_goal: str | None = None,
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> RSIProposal | None:
        """Analyze telemetry / user goal via DeepSeek Flash (never Ollama) and return a safe RSIProposal."""
        if self.brain is None or not hasattr(self.brain, "call_deepseek_json"):
            raise RuntimeError("DeepSeek brain is unavailable for RSI analysis (Ollama forbidden).")

        src = str(trigger_source or "user_request").strip().lower()
        eff_now = now_utc or datetime.now(timezone.utc)
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)

        if src == "self_diagnosis":
            if not is_deepseek_offpeak(eff_now, holidays=self.config.offpeak_holidays):
                raise RuntimeError("Autonomous RSI self-diagnosis is restricted to DeepSeek off-peak hours.")

        clean_goal = sanitize_rsi_text(user_goal or "", max_len=600)
        if clean_goal:
            safe_goal, goal_reason = validate_text_safety(clean_goal)
            if not safe_goal:
                raise ProposalRejectedError(goal_reason)

        telemetry = await self._collect_telemetry(
            self_inspect_snapshot=self_inspect_snapshot,
            now_utc=eff_now,
        )

        user_payload = {
            "trigger_source": src,
            "user_goal": clean_goal or None,
            "telemetry": telemetry,
        }
        messages = [
            {"role": "system", "content": _ANALYZER_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)},
        ]

        resp = await self.brain.call_deepseek_json(
            messages,
            reasoning_effort=self.config.analyzer_reasoning_effort,
            max_tokens=1600,
            timeout_s=60.0,
        )
        data = resp.get("data")
        if not isinstance(data, Mapping):
            raise ValueError("RSIAnalyzer received non-object JSON from DeepSeek.")

        if bool(data.get("no_upgrade_needed", False)) and src == "self_diagnosis":
            return None

        proposal = RSIProposal.from_mapping(data)
        safe_ok, safe_reason = validate_proposal_safety(proposal)
        if not safe_ok:
            raise ProposalRejectedError(safe_reason)
        return proposal

    async def review_plan(
        self,
        proposal: RSIProposal,
        agy_plan_text: str,
        *,
        turn_index: int = 1,
    ) -> PlanReviewResult:
        """Critique agy's file-level plan via DeepSeek Flash (never Ollama)."""
        if self.brain is None or not hasattr(self.brain, "call_deepseek_json"):
            raise RuntimeError("DeepSeek brain is unavailable for RSI plan review (Ollama forbidden).")

        sanitized_plan = sanitize_rsi_text(agy_plan_text, max_len=6000)
        safe_plan, unsafe_reason = validate_text_safety(sanitized_plan)
        if not safe_plan:
            return PlanReviewResult(
                verdict="REJECT",
                critique=f"Hard safety violation in plan: {unsafe_reason}",
                issues=(unsafe_reason,),
            )

        payload = {
            "turn_index": int(turn_index),
            "proposal": proposal.to_dict(),
            "agy_plan": sanitized_plan,
        }
        messages = [
            {"role": "system", "content": _PLAN_REVIEW_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=True)},
        ]

        resp = await self.brain.call_deepseek_json(
            messages,
            reasoning_effort=self.config.analyzer_reasoning_effort,
            max_tokens=1024,
            timeout_s=60.0,
        )
        data = resp.get("data")
        if not isinstance(data, Mapping):
            raise ValueError("RSIAnalyzer.review_plan received non-object JSON from DeepSeek.")

        raw_verdict = str(data.get("verdict", "REVISE") or "REVISE").strip().upper()
        verdict: Literal["APPROVE_BUILD", "REVISE", "REJECT"]
        if raw_verdict == "APPROVE_BUILD":
            verdict = "APPROVE_BUILD"
        elif raw_verdict == "REJECT":
            verdict = "REJECT"
        else:
            verdict = "REVISE"

        critique = sanitize_rsi_text(data.get("critique", ""), max_len=1200)
        issues = _as_str_tuple(data.get("issues", ()), max_items=10, max_item_len=240)
        if not critique:
            critique = "Approved to build." if verdict == "APPROVE_BUILD" else "Revise plan to satisfy all non-regressions."
        return PlanReviewResult(verdict=verdict, critique=critique, issues=issues)
