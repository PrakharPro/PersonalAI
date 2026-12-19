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
from core.rsi.config import (
    RSIConfig,
    is_forbidden_secret_path,
    is_protected_safety_path,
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
    "You are Kiri's Multi-Issue RSI Codebase Scout & Campaign Planner.\n"
    "Your job is to inspect the codebase and telemetry and return 1 to N distinct, concrete, high-value, "
    "SAFE engineering upgrades that can be implemented in PARALLEL in isolated git worktrees.\n\n"
    "RULES:\n"
    "- Maximize FILE-DISJOINTNESS across proposals so parallel worktrees merge cleanly onto main.\n"
    "- Every module in the repository is editable EXCEPT immutable Root-of-Trust files: "
    "`launcher.py` and `core/tools/catastrophic_fuse.py`, plus `.env*`/secret/git-internal paths.\n"
    "- Preserve all 5 Non-Regression Gates: (1) ui/overlay.py <60MB stdlib/PySide6-core AST whitelist, "
    "(2) 0.00% steady-state idle CPU, (3) byte-identical STATIC_SYSTEM_PROMPT prefix cache, "
    "(4) external_untrusted / APPROVAL_REQUIRED / secret boundaries, (5) focused 1-5 file scope + unit tests.\n"
    "- Never propose deleting existing tests/test_*.py or evals/cases/*.json files.\n\n"
    "Respond with ONLY a single JSON object (no markdown fences):\n"
    "{\n"
    '  "proposals": [\n'
    "    {\n"
    '      "slug": "short-kebab-slug",\n'
    '      "title": "Concise bugfix or upgrade title",\n'
    '      "problem_statement": "Concrete bug/gap grounded in actual code or telemetry",\n'
    '      "user_value": "Concrete benefit",\n'
    '      "proposed_architecture": "Specific modular fix + unit tests",\n'
    '      "files_in_scope": ["core/example.py", "tests/test_example.py"],\n'
    '      "acceptance_criteria": ["Criterion 1"],\n'
    '      "touches_overlay": false\n'
    "    }\n"
    "  ]\n"
    "}"
)


def _extract_json_payload(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    try:
        loaded = json.loads(text)
        return loaded if isinstance(loaded, dict) else None
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                loaded = json.loads(text[start : end + 1])
                return loaded if isinstance(loaded, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _is_proposal_path_safe(prop: RSIProposal) -> bool:
    for rel in prop.files_in_scope:
        if is_forbidden_secret_path(rel) or is_protected_safety_path(rel):
            return False
    return True


class RSIScout:
    """Agentic codebase & telemetry auditor producing N partitioned RSI proposals (AGY read-only primary)."""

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
        # Omit --json-schema in stream-json mode: agy.exe v1.6.1 hangs when --json-schema
        # is combined with --input-format stream-json. Prompt enforces structured JSON output.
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
        clean_goal = sanitize_rsi_text(goal or "", max_len=6000)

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
            "user_goal": clean_goal or "Find the highest-impact concrete bugs, inefficiencies, or reliability gaps in the codebase.",
            "open_backlog_items": compact_backlog,
            "telemetry": telemetry,
        }

        raw_data: dict[str, Any] | None = None
        is_agy_unified = str(getattr(self.config, "pipeline_mode", "agy_unified") or "agy_unified").strip().lower() == "agy_unified"

        if is_agy_unified:
            scout_prompt = (
                "READ-ONLY CAMPAIGN SCOUT (PLAN MODE — DO NOT EDIT ANY FILES).\n\n"
                f"{_SCOUT_SYSTEM_PROMPT}\n\n"
                f"Inspect the repository read-only and identify up to {eff_max} concrete, file-disjoint upgrades. "
                "Do NOT inspect `.git` or `.env*`.\n\n"
                f"Context:\n{json.dumps(user_payload, ensure_ascii=True)}"
            )
            sess = self._create_scout_session()
            async with sess:
                turn_res = await sess.send_turn(scout_prompt)
            if turn_res.status != "success":
                raise RuntimeError(turn_res.error or f"AGY scout returned status={turn_res.status!r}")
            raw_data = _extract_json_payload(str(turn_res.response or ""))
        else:
            # Legacy hybrid mode: HybridBrain agentic tool pass / structured JSON
            if self.brain is not None and hasattr(self.brain, "respond_with_tools") and not getattr(self.brain, "_scout_single_shot", False):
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
                    scout_prompt = (
                        f"{_SCOUT_SYSTEM_PROMPT}\n\n"
                        "Use read-only code_search / code_symbols / code_diagnostics / dev_read_file_slice tools to verify "
                        f"up to {eff_max} real, concrete, file-disjoint issues before outputting the JSON object.\n\n"
                        f"Context:\n{json.dumps(user_payload, ensure_ascii=True)}"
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
                        max_steps=8,
                        max_calls=18,
                    )
                    raw_data = _extract_json_payload(str(resp.bubble or resp.raw_text or ""))
                except Exception as exc:
                    logger.debug("Agentic RSIScout tool pass fell back to structured JSON: %s", exc)

            if raw_data is None and self.brain is not None:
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
            # Support single-proposal dict fallback
            if raw_data.get("title") and raw_data.get("proposed_architecture"):
                raw_list = [raw_data]
            else:
                return []

        proposals: list[RSIProposal] = []
        seen_slugs: set[str] = set()
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            try:
                prop = RSIProposal.from_mapping(item, fallback_problem=clean_goal)
            except Exception:
                continue
            if trigger_source == "self_diagnosis" and prop.touches_overlay:
                continue
            if is_agy_unified:
                if not _is_proposal_path_safe(prop):
                    continue
            else:
                safe_ok, _safe_reason = validate_proposal_safety(prop)
                if not safe_ok:
                    continue
            if prop.slug in seen_slugs:
                continue
            seen_slugs.add(prop.slug)
            proposals.append(prop)
            if len(proposals) >= eff_max:
                break
        return proposals
