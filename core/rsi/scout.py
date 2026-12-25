from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import inspect
import json
import logging
from pathlib import Path
from typing import Any

from core.rsi.agy_session import AgyStreamSession
from core.rsi.analyzer import RSIAnalyzer, RSIProposal, validate_proposal_safety
from core.rsi.capability_scorecard import evaluate_proposal_impact
from core.rsi.config import (
    RSIConfig,
    extract_json_dict,
    sanitize_rsi_text,
)
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.workspace import WorkspaceManager

logger = logging.getLogger(__name__)

_SCOUT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "no_upgrade_needed": {"type": "boolean"},
        "reason": {"type": "string"},
        "proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "backlog_id": {"type": ["integer", "null"]},
                    "slug": {"type": "string"},
                    "title": {"type": "string"},
                    "problem_statement": {"type": "string"},
                    "user_value": {"type": "string"},
                    "proposed_architecture": {"type": "string"},
                    "files_in_scope": {"type": "array", "items": {"type": "string"}},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                    "touches_overlay": {"type": "boolean"},
                },
                "required": ["slug", "title", "problem_statement", "proposed_architecture", "files_in_scope"],
            },
        },
    },
    "required": ["proposals"],
}

_SCOUT_SYSTEM_PROMPT = (
    "You are Kiri's High-Signal RSI Codebase Scout & Campaign Planner.\n"
    "Inspect the codebase and telemetry and return ONLY high-value, concrete, evidence-backed engineering upgrades "
    "that can execute in PARALLEL in isolated git worktrees. If the codebase is healthy and there is no concrete bug "
    "or actionable backlog item, return `{\"no_upgrade_needed\": true, \"reason\": \"...\", \"proposals\": []}` rather than noisy churn.\n\n"
    "RULES:\n"
    "- Enforce strict FILE-DISJOINTNESS (`files_in_scope` must not overlap across proposals in the same wave).\n"
    "- When addressing an item from `open_backlog_items`, set `\"backlog_id\": <id>` on that proposal.\n"
    "- ANTI-JANITOR CAPABILITY MANDATE: Prioritize `open_backlog_items`, `telemetry.capability_scorecard.bottlenecks`, "
    "real runtime failures, Arena proofs, user-facing intelligence/automation/stewardship capabilities, and measurable speed/RAG/token gains. "
    "NEVER invent speculative input-validation, `isinstance`, `None`-guard, or dead-import sweeps unless backed by a concrete runtime failure or explicit user request.\n"
    "- All modules are editable (Web Workbench UI lives in `web/src/*` and `core/web_server.py`) EXCEPT immutable "
    "Root-of-Trust files: `launcher.py`, `core/tools/catastrophic_fuse.py`, and `.env*`/secret/git-internal paths.\n"
    "- Preserve non-regressions: (1) `ui/overlay.py` <60MB stdlib/PySide6-core/`ui.*` import policy, "
    "(2) 0.00% steady-state idle CPU (event-driven, zero polling), (3) byte-identical `STATIC_SYSTEM_PROMPT` prefix cache, "
    "(4) focused file scope + deterministic unit tests, (5) never delete existing `tests/test_*.py` or `evals/cases/*.json`.\n\n"
    "Respond with ONLY a single JSON object (no markdown fences):\n"
    "{\n"
    '  "no_upgrade_needed": false,\n'
    '  "proposals": [\n'
    "    {\n"
    '      "backlog_id": null,\n'
    '      "slug": "short-kebab-slug",\n'
    '      "title": "Concise bugfix or capability upgrade",\n'
    '      "problem_statement": "Concrete defect/gap grounded in actual code or telemetry",\n'
    '      "user_value": "Concrete measurable benefit",\n'
    '      "proposed_architecture": "Specific modular fix + unit tests",\n'
    '      "files_in_scope": ["core/example.py", "tests/test_example.py"],\n'
    '      "acceptance_criteria": ["Criterion 1"],\n'
    '      "touches_overlay": false\n'
    "    }\n"
    "  ]\n"
    "}"
)


def _normalize_scope_set(files: Sequence[str]) -> set[str]:
    return {
        str(rel).replace("\\", "/").strip().lower()
        for rel in files
        if str(rel).strip()
    }


def match_proposal_backlog_id(
    proposal: RSIProposal,
    backlog_items: Sequence[Mapping[str, Any]],
) -> RSIProposal:
    """Resolve exact `backlog_id` against `backlog_items` by ID, file overlap, or title tokens."""
    if not backlog_items:
        return proposal
    valid_ids: dict[int, Mapping[str, Any]] = {}
    for item in backlog_items:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id")
        if isinstance(raw_id, bool) or raw_id is None:
            continue
        try:
            valid_ids[int(raw_id)] = item
        except (TypeError, ValueError):
            continue

    if proposal.backlog_id is not None and proposal.backlog_id in valid_ids:
        return proposal

    prop_files = _normalize_scope_set(proposal.files_in_scope)
    prop_words = {w for w in proposal.title.lower().split() if len(w) >= 4}
    best_id: int | None = None
    best_score = 0
    for bid, item in valid_ids.items():
        sug_files = _normalize_scope_set(item.get("suggested_files") or ())
        file_hits = len(prop_files & sug_files) * 4
        item_title = str(item.get("title") or "").lower()
        word_hits = sum(1 for w in prop_words if w in item_title)
        score = file_hits + word_hits
        if score > best_score and score >= 2:
            best_score = score
            best_id = bid

    if best_id is None:
        return proposal
    return RSIProposal(
        slug=proposal.slug,
        title=proposal.title,
        problem_statement=proposal.problem_statement,
        user_value=proposal.user_value,
        proposed_architecture=proposal.proposed_architecture,
        files_in_scope=proposal.files_in_scope,
        acceptance_criteria=proposal.acceptance_criteria,
        touches_overlay=proposal.touches_overlay,
        backlog_id=best_id,
    )


def select_disjoint_proposals(
    proposals: Sequence[RSIProposal],
    *,
    max_items: int,
) -> list[RSIProposal]:
    """Enforce `files_in_scope` disjointness in Python so parallel worktrees never thrash the same file."""
    selected: list[RSIProposal] = []
    claimed_files: set[str] = set()
    for prop in proposals:
        scope = _normalize_scope_set(prop.files_in_scope)
        if scope and (scope & claimed_files):
            logger.info(
                "Deferring overlapping RSI proposal '%s' (collides on %s)",
                prop.slug,
                sorted(scope & claimed_files),
            )
            continue
        selected.append(prop)
        claimed_files.update(scope)
        if len(selected) >= max_items:
            break
    return selected


class RSIScout:
    """Agentic codebase & telemetry auditor producing N file-disjoint RSI proposals."""

    def __init__(
        self,
        *,
        repo_root: Path,
        brain: Any,
        memory: Any,
        config: RSIConfig | Mapping[str, Any] | None = None,
        analyzer: RSIAnalyzer | None = None,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.brain = brain
        self.memory = memory
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)
        self.analyzer = analyzer or RSIAnalyzer(brain=brain, memory=memory, config=self.config)
        self._session_factory = session_factory

    def _create_scout_session(self) -> Any:
        if self._session_factory is not None:
            kwargs: dict[str, Any] = {"cwd": self.repo_root, "conversation_id": None}
            try:
                sig = inspect.signature(self._session_factory)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_varkw or "mode" in sig.parameters:
                    kwargs["mode"] = "plan"
            except (TypeError, ValueError):
                pass
            return self._session_factory(**kwargs)
        return AgyStreamSession(
            cwd=self.repo_root,
            repo_root=self.repo_root,
            agy_binary=self.config.agy_binary,
            model=self.config.agy_model,
            effort=self.config.agy_effort,
            conversation_id=None,
            turn_timeout_s=self.config.agy_turn_timeout_s,
            mode="plan",
            settings_override=self.config.build_agy_settings_override(),
        )

    def _build_readonly_scout_registry(self) -> ToolRegistry:
        reg = ToolRegistry()
        register_dev_tools(reg)
        register_code_intel_tools(reg)
        return reg

    async def discover_proposals(
        self,
        *,
        goal: str | None = None,
        max_items: int = 5,
        trigger_source: str = "user_request",
        self_inspect_snapshot: Mapping[str, Any] | None = None,
        backlog_items: Sequence[Mapping[str, Any]] = (),
        now_utc: datetime | None = None,
    ) -> list[RSIProposal]:
        eff_max = max(1, min(8, int(max_items)))
        eff_now = now_utc or datetime.now(timezone.utc)
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)
        clean_goal = sanitize_rsi_text(goal or "", max_len=12000)

        telemetry = await self.analyzer._collect_telemetry(
            self_inspect_snapshot=self_inspect_snapshot,
            now_utc=eff_now,
        )
        compact_backlog = [
            {
                "id": it.get("id"),
                "priority": it.get("priority"),
                "source": it.get("source"),
                "title": sanitize_rsi_text(it.get("title", ""), max_len=140, single_line=True),
                "problem_statement": sanitize_rsi_text(it.get("problem_statement", ""), max_len=400, single_line=True),
                "suggested_files": list(it.get("suggested_files") or [])[:5],
            }
            for it in list(backlog_items)[:10]
            if isinstance(it, Mapping)
        ]

        user_payload = {
            "trigger_source": trigger_source,
            "requested_count": eff_max,
            "user_goal": clean_goal or "Resolve verified high-impact bugs or open backlog items with zero speculative churn.",
            "open_backlog_items": compact_backlog,
            "telemetry": telemetry,
        }

        raw_data: dict[str, Any] | None = None
        scout_prompt = (
            "READ-ONLY CAMPAIGN SCOUT (PLAN MODE — DO NOT EDIT ANY FILES).\n\n"
            f"{_SCOUT_SYSTEM_PROMPT}\n\n"
            f"Inspect the repository read-only and identify up to {eff_max} concrete, file-disjoint upgrades. "
            "CRITICAL: You are in read-only PLAN mode where `run_command` and shell/terminal commands are strictly "
            "forbidden and immediately terminate your turn with an empty response. NEVER invoke `run_command` or any "
            "shell command — use ONLY read-only file inspection tools (e.g., `read_file`) or synthesize directly from "
            "`open_backlog_items` and `telemetry`. Do NOT inspect `.git` or `.env*`.\n\n"
            f"Context:\n{json.dumps(user_payload, ensure_ascii=True)}"
        )

        try:
            sess = self._create_scout_session()
            async with sess:
                turn_res = await sess.send_turn(scout_prompt)
                if turn_res.status != "success":
                    raise RuntimeError(turn_res.error or f"AGY scout returned status={turn_res.status!r}")
                raw_data = extract_json_dict(str(turn_res.response or ""))
                if raw_data is None:
                    logger.warning(
                        "AGY RSIScout returned empty/non-JSON response (steps=%d, tool_errors=%d); sending JSON-only recovery turn.",
                        len(getattr(turn_res, "step_updates", ()) or ()),
                        len(getattr(turn_res, "tool_error_steps", ()) or ()),
                    )
                    retry_res = await sess.send_turn(
                        "Do NOT call `run_command` or any tools. Output ONLY the single raw JSON object "
                        "matching the required schema (`{\"no_upgrade_needed\": false, \"proposals\": [...]}`) "
                        "grounded in the files you already read and `open_backlog_items`. No markdown fences or prose."
                    )
                    if retry_res.status == "success":
                        raw_data = extract_json_dict(str(retry_res.response or ""))
            if raw_data is None and self.config.enable_native_fallback and self.brain is not None:
                raise RuntimeError("AGY scout returned empty or non-JSON response after recovery turn.")
        except Exception as agy_exc:
            if not (self.config.enable_native_fallback and self.brain is not None):
                raise
            logger.warning("AGY RSIScout unavailable (%s); falling back to HybridBrain read-only scout", agy_exc)
            if hasattr(self.brain, "respond_with_tools") and not getattr(self.brain, "_scout_single_shot", False):
                try:
                    from core.brain import BrainContext

                    reg = self._build_readonly_scout_registry()
                    ws_mgr = WorkspaceManager({"desktop_friend": self.repo_root}, default_workspace="desktop_friend", project_root=self.repo_root)
                    tool_ctx = ToolContext(
                        memory=self.memory,
                        brain=self.brain,
                        workspace_manager=ws_mgr,
                        registry=reg,
                        trigger_source="rsi",
                        trust_mode="plan",
                        active_workspace_path=str(self.repo_root),
                    )
                    bctx = BrainContext(
                        surface="chat_window",
                        workspace_path=str(self.repo_root),
                        trust_mode="plan",
                        actions_allowed=False,
                        lookup_allowed=False,
                        screen_peek_allowed=False,
                        thread_id="rsi_scout",
                    )
                    resp = await self.brain.respond_with_tools(
                        scout_prompt,
                        context=bctx,
                        registry=reg,
                        tool_ctx=tool_ctx,
                        mode="tutor",
                        allow_tools=True,
                        is_user_reply=False,
                        is_worker=True,
                        scope="worker",
                        max_steps=10,
                        max_calls=24,
                    )
                    raw_data = extract_json_dict(str(resp.bubble or resp.raw_text or ""))
                except Exception as exc:
                    logger.debug("Agentic RSIScout fallback failed: %s", exc)

            if raw_data is None:
                json_caller = getattr(self.brain, "call_structured_json", None) or getattr(self.brain, "call_deepseek_json", None)
                if callable(json_caller):
                    messages = [
                        {"role": "system", "content": _SCOUT_SYSTEM_PROMPT},
                        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)},
                    ]
                    resp_obj = await json_caller(
                        messages,
                        reasoning_effort=self.config.analyzer_reasoning_effort,
                        timeout_s=180.0,
                    )
                    if isinstance(resp_obj, Mapping) and isinstance(resp_obj.get("data"), Mapping):
                        raw_data = dict(resp_obj["data"])

        if not isinstance(raw_data, Mapping):
            return []
        if bool(raw_data.get("no_upgrade_needed", False)):
            return []

        raw_list = raw_data.get("proposals")
        if not isinstance(raw_list, list):
            if raw_data.get("title") and raw_data.get("proposed_architecture"):
                raw_list = [raw_data]
            else:
                return []

        candidates: list[RSIProposal] = []
        seen_slugs: set[str] = set()
        used_backlog_ids: set[int] = set()
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            try:
                prop = RSIProposal.from_mapping(item, fallback_problem=clean_goal)
            except Exception:
                continue
            if trigger_source == "self_diagnosis" and prop.touches_overlay:
                continue
            safe_ok, _safe_reason = validate_proposal_safety(prop)
            if not safe_ok:
                continue
            if prop.slug in seen_slugs:
                continue
            prop = match_proposal_backlog_id(prop, backlog_items)
            impact = evaluate_proposal_impact(
                prop,
                has_telemetry_evidence=bool(telemetry.get("recent_tool_failures")),
                explicit_user_goal=clean_goal,
            )
            if not impact["accepted"]:
                logger.info(
                    "RSIScout rejected low-value janitor proposal '%s': %s",
                    prop.slug,
                    impact["reason"],
                )
                continue
            if prop.backlog_id is not None:
                if prop.backlog_id in used_backlog_ids:
                    prop = RSIProposal(
                        slug=prop.slug,
                        title=prop.title,
                        problem_statement=prop.problem_statement,
                        user_value=prop.user_value,
                        proposed_architecture=prop.proposed_architecture,
                        files_in_scope=prop.files_in_scope,
                        acceptance_criteria=prop.acceptance_criteria,
                        touches_overlay=prop.touches_overlay,
                        backlog_id=None,
                    )
                else:
                    used_backlog_ids.add(prop.backlog_id)
            seen_slugs.add(prop.slug)
            candidates.append(prop)

        return select_disjoint_proposals(candidates, max_items=eff_max)
