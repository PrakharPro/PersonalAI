from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority
from core.cognition import synthesis_executor
from core.router_intel import estimate_cost_usd
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.token_optimizer")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOKEN_OPTIMIZER_PATH = PROJECT_ROOT / "data" / "token_optimizer.json"

INTERNAL_DIRECTIVE_PREFIXES: Final[tuple[str, ...]] = (
    "[ACTIVE CHAMPION DIRECTIVE",
    "[EXPERIENCE",
    "[SHADE:",
    "[USER TWIN",
    "[VAGUS",
)

CORE_ENGINEERING_PACK: Final[tuple[str, ...]] = tuple(
    sorted(
        {
            "artifact_publish",
            "checkpoint_manage",
            "code_graph",
            "code_search",
            "code_symbols",
            "fs_edit",
            "fs_list",
            "fs_read",
            "fs_search",
            "fs_write",
            "git_inspect",
            "lab_bench",
            "memory_search",
            "python_exec",
            "self_inspect",
            "shell_exec",
            "todo_manage",
            "venv_introspect",
        }
    )
)

DOMAIN_PACKS: Final[dict[str, tuple[str, ...]]] = {
    "web_gui": tuple(
        sorted(
            {
                "browser_act",
                "browser_inspect",
                "browser_navigate",
                "browser_tabs",
                "desktop_agent_run",
                "gui_act",
                "gui_inspect",
                "screen_capture",
                "web_fetch",
                "web_search",
            }
        )
    ),
    "memory_rag": tuple(
        sorted(
            {
                "experience_query",
                "experience_record",
                "knowledge_manage",
                "knowledge_search",
                "memory_manage",
                "recall_clipboard",
                "recall_search",
                "recall_timeline",
            }
        )
    ),
    "celestia_shades": tuple(
        sorted(
            {
                "adjudicate_throne_complaint",
                "arena_stress_test",
                "celestia_blackboard",
                "celestia_reason",
                "council_deliberate",
                "deep_research",
                "economy_ledger",
                "file_throne_complaint",
                "foresight_predict",
                "heavenly_tribunal",
                "issue_token_advisory",
                "judge_token_bypass",
                "override_throne_veto",
                "parliament_ledger",
                "political_calculus",
                "propose_crown_charter",
                "propose_parliament_bill",
                "request_token_bypass",
                "shade_consult",
                "shade_handoff",
                "shade_invoke",
                "shade_meeting",
                "sovereign_audience",
                "sovereign_audit",
                "sovereign_decree",
                "throne_counter_maneuver",
                "throne_stamp_bill",
                "vote_parliament_bill",
            }
        )
    ),
    "autonomy_rsi": tuple(
        sorted(
            {
                "goal_plan_create",
                "mission_manage",
                "project_run",
                "rsi_run",
                "subagent_fanout",
                "subagent_spawn",
                "team_run",
                "workflow_manage",
            }
        )
    ),
    "forge_evolve": tuple(
        sorted(
            {
                "app_studio_manage",
                "app_studio_publish",
                "evolver_run",
                "evolver_status",
                "forge_manage",
                "forge_tool",
                "skill_create",
                "skill_manage",
            }
        )
    ),
    "vitality_os": tuple(
        sorted(
            {
                "governor_configure",
                "governor_status",
                "immune_heal_now",
                "immune_status",
                "ouroboros_run_cycle",
                "ouroboros_status",
                "process_manage",
                "remote_notify",
                "routing_analytics",
                "sentinel_run",
                "steward_act",
                "steward_run_sweep",
                "steward_status",
            }
        )
    ),
}

TOOL_EXPAND_NAMES: Final[tuple[str, ...]] = ("all", *sorted(DOMAIN_PACKS.keys()))

TOOL_EXPAND_SCHEMA: Final[dict[str, Any]] = {
    "type": "function",
    "function": {
        "name": "tool_expand",
        "description": "Unlock additional domain tool schemas for the next step of this turn.",
        "parameters": {
            "type": "object",
            "properties": {
                "pack": {
                    "type": "string",
                    "enum": list(TOOL_EXPAND_NAMES),
                    "description": "Domain pack to unlock, or 'all' to unlock all registered tools.",
                }
            },
            "required": ["pack"],
            "additionalProperties": False,
        },
    },
}

_EST_TOKENS_PER_SCHEMA: Final[int] = 140
_CHARS_PER_TOKEN: Final[int] = 4

_SHADE_DIRECTIVE_RE = re.compile(
    r"^\s*(?:/decree(?:\s|$)|@(?:logos|asmoday|istaroth|naberius|ronova|gremory|reason|space|time|life|death|economy)\b)",
    re.I,
)
_EXPLICIT_TOOL_RE = re.compile(
    r"\b("
    r"fs_read|fs_write|fs_edit|fs_list|fs_search|fs_ops|fs_multi_edit|fs_apply_patch|fs_move|fs_move_copy|fs_delete|fs_archive|"
    r"code_search|code_symbols|dev_git_status_diff|dev_git_log|dev_read_file_slice|dev_search_code|dev_tail_logs|dev_run_check|"
    r"shell_exec|shell_bg|shell_bg_start|shell_bg_status|shell_bg_kill|shell_exec_elevated|python_exec|git_inspect|"
    r"artifact_publish|checkpoint_manage|self_inspect|todo_manage|contract_manage|"
    r"memory_search|memory_manage|memory_list|memory_add|memory_forget|memory_supersede|memory_restore|memory_clear_category|"
    r"knowledge_search|knowledge_manage|recall_search|recall_timeline|recall_clipboard|experience_query|experience_record|"
    r"celestia_reason|council_deliberate|arena_stress_test|deep_research|foresight_predict|foresight_feedback|evolver_status|evolver_run|"
    r"subagent_spawn|subagent_fanout|subagent_list|subagent_read|subagent_wait|subagent_apply|subagent_cancel|subagent_cleanup|"
    r"team_run|team_inspect|goal_plan_create|goal_plan_manage|workflow_manage|mission_manage|"
    r"project_run|project_inspect|project_create|project_run_task|project_run_batch|project_cancel|rsi_run|rsi_inspect|rsi_decide|rsi_backlog|rsi_list_runs|rsi_read_diff|rsi_merge_run|"
    r"app_studio_publish|app_studio_manage|forge_tool|forge_manage|skill_manage|skill_create|skill_list|skill_read|skill_delete|"
    r"screen_capture|screen_peek|gui_inspect|gui_act|desktop_agent_run|app_launch|window_manage|clipboard|ocr_extract|"
    r"web_search|web_fetch|web_download|browser_tabs|browser_navigate|browser_inspect|browser_act|remote_notify|remote_status|"
    r"ouroboros_status|ouroboros_run_cycle|immune_status|immune_heal_now|governor_status|governor_configure|sentinel_run|sentinel_history|routing_analytics|"
    r"steward_status|steward_run_sweep|steward_act|user_twin_status|user_twin_manage|"
    r"process_manage|system_control|self_restart|shade_invoke|sovereign_decree|heavenly_tribunal|shade_meeting|sovereign_audience|sovereign_audit|"
    r"shade_consult|shade_handoff|celestia_blackboard|economy_ledger|request_token_bypass|judge_token_bypass|issue_token_advisory|"
    r"parliament_ledger|political_calculus|propose_parliament_bill|vote_parliament_bill|throne_stamp_bill|file_throne_complaint|adjudicate_throne_complaint|"
    r"propose_crown_charter|override_throne_veto|throne_counter_maneuver|tool_expand|"
    r"mcp[_\w:-]+"
    r")\b",
    re.I,
)
_TOOL_ACTION_TARGET_RE = re.compile(
    r"\b(?:check|inspect|read|open|show|list|search|grep|find|run|execute|audit|tail|diff|review|peek|capture|fetch|browse|visit|diagnose|debug|heal|evolve|predict|forge|plan|deliberate|benchmark|edit|write|create|patch|delete|fix|update|modify|build|compile|push|commit|restart|launch|kill)\b"
    r".{0,45}"
    r"\b(?:diff|git|repo|repository|workspace|code|file|files|logs?|pytest|tests?|ruff|mypy|linter|traceback|stack\s*trace|"
    r"jobs?|memories|memory|events?|screen|screenshot|window|rsi|upgrade|plugins?|mcp|tools?|"
    r"projects?|capabilities|features|senses|url|webpage|website|page|browser|tab|desktop|app|"
    r"missions?|council|celestia|ouroboros|immune|sentinel|governor|foresight|evolver|forge|checkpoints?|recall|clipboard|"
    r"miniapps?|workflows?|teams?|arena|research|analytics|telemetry|rag|codebase|graph|playbooks?|vitality|"
    r"shades?|tribunal|conclaves?|audiences?|decrees?|parliament|bills?|laws?|statutes?|complaints?|petitions?|logos|asmoday|istaroth|naberius|ronova|gremory|economy|soft\s*caps?|dispensations?|token\s*optimizer|skills?)\b",
    re.I,
)
_TOOL_DIRECT_PHRASE_RE = re.compile(
    r"\b(?:"
    r"git\s+(?:diff|status|log|branch|commit|push)|"
    r"run\s+(?:pytest|tests?|ruff|mypy|checks?|build)|"
    r"screen\s*peek|take\s+a\s+screenshot|look\s+at\s+(?:my|the)\s+screen|what(?:'s| is)\s+on\s+(?:my|the)\s+screen|"
    r"search\s+(?:the\s+)?code|read\s+(?:the\s+)?file|tail\s+(?:the\s+)?logs?|"
    r"(?:check|read|open|inspect|edit|search|fix|show|diff|create|write)\s+[A-Za-z0-9_./\\-]+\.(?:py|toml|json|md|ts|tsx|js|jsx|txt|yaml|yml|gd|rs|go|sql|html|css)"
    r")\b",
    re.I,
)
_FILE_PATH_OR_URL_RE = re.compile(
    r"(?:https?://\S+|[A-Za-z]:\\[^\s]+|(?:/|\./|\.\./)[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}|\b[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|json|toml|md|yml|yaml)\b)"
)
_TECHNICAL_DEPTH_GUARD_RE = re.compile(
    r"\b(?:"
    r"race\s+condition|deadlock|livelock|big-?o|time\s+complexity|space\s+complexity|asymptotic|"
    r"algorithm|architecture|architectural|refactor|regex|regular\s+expression|sql|query\s+plan|index|"
    r"async(?:io)?|await|coroutine|event\s+loop|thread-?safe|mutex|lock|semaphore|atomic|cas\b|toctou|"
    r"memory\s+leak|gc\b|garbage\s+collect|heap|stack\s+overflow|proof|invariant|theorem|lemma|"
    r"trade-?offs?|compare|versus|\bvs\.?\b|why\s+does|how\s+do\s+i\s+implement|how\s+does|"
    r"debug|concurrency|distributed|consensus|raft|paxos|cap\s+theorem|idempoten|backpressure|"
    r"cache\s+invalidat|bloom\s+filter|trie|b-?tree|graph|dp\b|dynamic\s+programming|binary\s+search|"
    r"oauth|jwt|tls|encryption|injection|xss|csrf|ssrf|sandboxing|ast\b|compiler|parser|bytecode"
    r")\b",
    re.I,
)
_HARD_INTENT_RE = re.compile(
    r"\b(?:"
    r"architect(?:ure)?|multi-?file|prd|rfc|design\s+doc|end-?to-?end|full\s+refactor|"
    r"tree\s+of\s+thought|celestia_reason|council_deliberate|arena_stress_test|deep_research|"
    r"sovereign_decree|issue\s+(?:a\s+)?decree|prove\s+that|formal\s+proof|security\s+audit"
    r")\b",
    re.I,
)
_MUTATING_OR_CODE_RE = re.compile(
    r"\b(?:"
    r"implement|write|edit|patch|fix|refactor|create|generate|build|compile|test|pytest|debug|"
    r"deploy|commit|push|merge|migrate|delete|remove|rename|install|configure|scaffold|code|"
    r"python|typescript|react|component|endpoint|api|function|class|module"
    r")\b",
    re.I,
)
_EASY_TEXT_RE = re.compile(
    r"\b(?:rewrite|rephrase|summarize|summarise|translate|proofread|shorten|expand|paraphrase|explain\s+simply|tl;?dr|bullet\s+points?|tone)\b",
    re.I,
)
_TRIVIAL_GREETING_RE = re.compile(
    r"^\s*(?:hi|hey|hello|yo|sup|hiya|good\s+(?:morning|afternoon|evening|night)|thanks?|thank\s+you|thx|ty|ok(?:ay)?|k|cool|nice|got\s+it|sounds\s+good|bye|see\s+ya|gn|gm|ping|test|lol|haha|yep|yup|nope|yes|no|sure|alright|great|awesome|perfect|done)[!.?,:\s]*$",
    re.I,
)
_DIAG_LINE_RE = re.compile(
    r"(?:Traceback|Error:|Exception:|FAILED\s|AssertionError|SyntaxError|TypeError|ValueError|KeyError|AttributeError|ImportError|ModuleNotFoundError|exit\s+code)",
    re.I,
)

_PACK_SIGNALS: Final[dict[str, re.Pattern[str]]] = {
    "web_gui": re.compile(r"\b(?:web|http|url|browse|browser|tab|screen|screenshot|window|gui|uia|desktop|click|ocr|image|website|page|search\s+online)\b", re.I),
    "memory_rag": re.compile(r"\b(?:memory|memories|remember|forget|recall|clipboard|timeline|rag|@codebase|@docs|knowledge|playbook|experience|entity|graph)\b", re.I),
    "celestia_shades": re.compile(r"\b(?:celestia|tree\s+of\s+thought|council|arena|red\s*team|blue\s*team|research|foresight|shade|logos|asmoday|istaroth|naberius|ronova|gremory|economy|soft\s*cap|dispensation|parliament|bill|statute|law|complaint|petition|veto|assent|rebel|rebellion|charter|override|figurehead|crown\s*authority|tribunal|conclave|audience|decree|heavenly)\b", re.I),
    "autonomy_rsi": re.compile(r"\b(?:subagent|fanout|team|goal\s*plan|workflow|dag|mission|project|worktree|rsi|self-?upgrade|campaign|backlog)\b", re.I),
    "forge_evolve": re.compile(r"\b(?:forge|invent\s+tool|custom\s+tool|skill|evolver|evolve\s+prompt|genome|mini-?app|app\s*studio)\b", re.I),
    "vitality_os": re.compile(r"\b(?:ouroboros|immune|heal|sentinel|governor|budget|routing|telemetry|analytics|latency|cost|token|process|kill|restart|remote|telegram|discord|mobile|notify|vitality)\b", re.I),
}


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _filter_user_context_refs(context_refs: Sequence[str] | None) -> list[str]:
    if not context_refs:
        return []
    out: list[str] = []
    for raw in context_refs:
        s = str(raw or "").strip()
        if not s:
            continue
        if any(s.startswith(prefix) for prefix in INTERNAL_DIRECTIVE_PREFIXES):
            continue
        out.append(s)
    return out


class TokenOptimizer:
    """Precision-guarded 0ms routing classifier, cache-friendly domain pack pruner & traceback-preserving compressor."""

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        event_bus: Any = None,
        governor: Any = None,
    ) -> None:
        self._state_path = Path(state_path) if state_path is not None else DEFAULT_TOKEN_OPTIMIZER_PATH
        self._event_bus = event_bus
        self._governor = governor
        self._lock = threading.RLock()

        self._enabled: bool = True
        self._prefer_cheapest_for_easy: bool = True
        self._dynamic_schema_pruning: bool = True
        self._tool_output_compression: bool = True

        self._turns_routed: int = 0
        self._tools_pruned_total: int = 0
        self._tokens_saved_routing: int = 0
        self._tokens_saved_schemas: int = 0
        self._tokens_saved_compression: int = 0
        self._est_usd_saved: float = 0.0
        self._tier_distribution: dict[str, int] = {
            "nano": 0,
            "fast": 0,
            "agent": 0,
            "deep": 0,
        }
        self._load()

    def _load(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self._enabled = bool(raw.get("enabled", self._enabled))
            self._prefer_cheapest_for_easy = bool(raw.get("prefer_cheapest_for_easy", self._prefer_cheapest_for_easy))
            self._dynamic_schema_pruning = bool(raw.get("dynamic_schema_pruning", self._dynamic_schema_pruning))
            self._tool_output_compression = bool(raw.get("tool_output_compression", self._tool_output_compression))
            stats = raw.get("stats") if isinstance(raw.get("stats"), dict) else raw
            self._turns_routed = max(0, int(stats.get("turns_routed", 0) or 0))
            self._tools_pruned_total = max(0, int(stats.get("tools_pruned_total", 0) or 0))
            self._tokens_saved_routing = max(0, int(stats.get("tokens_saved_routing", 0) or 0))
            self._tokens_saved_schemas = max(0, int(stats.get("tokens_saved_schemas", 0) or 0))
            self._tokens_saved_compression = max(0, int(stats.get("tokens_saved_compression", 0) or 0))
            self._est_usd_saved = max(0.0, float(stats.get("est_usd_saved", 0.0) or 0.0))
            td = stats.get("tier_distribution")
            if isinstance(td, dict):
                for k in ("nano", "fast", "agent", "deep"):
                    self._tier_distribution[k] = max(0, int(td.get(k, 0) or 0))
        except Exception:
            logger.warning("Failed loading TokenOptimizer state from %s", self._state_path, exc_info=True)

    def _persist_locked(self) -> None:
        payload = {
            "enabled": self._enabled,
            "prefer_cheapest_for_easy": self._prefer_cheapest_for_easy,
            "dynamic_schema_pruning": self._dynamic_schema_pruning,
            "tool_output_compression": self._tool_output_compression,
            "stats": {
                "turns_routed": self._turns_routed,
                "tools_pruned_total": self._tools_pruned_total,
                "tokens_saved_routing": self._tokens_saved_routing,
                "tokens_saved_schemas": self._tokens_saved_schemas,
                "tokens_saved_compression": self._tokens_saved_compression,
                "est_usd_saved": round(self._est_usd_saved, 6),
                "tier_distribution": dict(self._tier_distribution),
            },
        }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting TokenOptimizer state to %s", self._state_path, exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any]) -> None:
        bus = self._event_bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="token_optimizer", priority=Priority.LOW)
        if hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(bus.publish(ev))
            except Exception:
                pass

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def prefer_cheapest_for_easy(self) -> bool:
        with self._lock:
            return self._prefer_cheapest_for_easy

    @property
    def dynamic_schema_pruning(self) -> bool:
        with self._lock:
            return self._dynamic_schema_pruning

    @property
    def tool_output_compression(self) -> bool:
        with self._lock:
            return self._tool_output_compression

    def match_packs(self, user_text: str) -> list[str]:
        txt = str(user_text or "")
        matched = [pack for pack, pat in _PACK_SIGNALS.items() if pat.search(txt)]
        return sorted(matched)

    def classify_complexity(
        self,
        user_text: str,
        *,
        has_attachments: bool = False,
        context_refs: Sequence[str] = (),
    ) -> dict[str, Any]:
        txt = str(user_text or "").strip()
        user_refs = _filter_user_context_refs(context_refs)
        has_fence = "```" in txt
        has_path_or_url = bool(_FILE_PATH_OR_URL_RE.search(txt))
        has_shade = bool(_SHADE_DIRECTIVE_RE.match(txt))
        has_explicit_tool = bool(_EXPLICIT_TOOL_RE.search(txt))
        has_tool_target = bool(_TOOL_ACTION_TARGET_RE.search(txt))
        has_direct_phrase = bool(_TOOL_DIRECT_PHRASE_RE.search(txt))
        has_tech_depth = bool(_TECHNICAL_DEPTH_GUARD_RE.search(txt))
        has_hard_intent = bool(_HARD_INTENT_RE.search(txt))
        has_mutating_code = bool(_MUTATING_OR_CODE_RE.search(txt))
        matched_packs = self.match_packs(txt)

        needs_tools = bool(
            has_attachments
            or user_refs
            or has_shade
            or has_explicit_tool
            or has_tool_target
            or has_direct_phrase
            or has_path_or_url
        )

        # If prompt is very short and purely casual with no signals, force trivial/nano
        if (
            not needs_tools
            and not has_fence
            and not has_tech_depth
            and not has_hard_intent
            and len(txt) < 120
            and (_TRIVIAL_GREETING_RE.match(txt) or (not has_mutating_code and not _EASY_TEXT_RE.search(txt)))
        ):
            return {
                "complexity": "trivial",
                "tier": "nano",
                "recommended_tier": "nano",
                "needs_tools": False,
                "matched_packs": [],
                "reason": "casual_or_trivial_non_tool",
            }

        # Hard / deep reasoning turns
        if (
            has_hard_intent
            or (len(txt) > 1200 and has_fence)
            or (has_shade and txt.lower().startswith("/decree"))
        ):
            return {
                "complexity": "hard",
                "tier": "deep",
                "recommended_tier": "deep",
                "needs_tools": True if (needs_tools or has_shade or has_hard_intent and has_mutating_code) else needs_tools,
                "matched_packs": matched_packs,
                "reason": "deep_architecture_or_decree",
            }

        # Short or medium technical depth question without workspace tool request:
        # keep reasoning quality (fast/agent/deep) while STILL dropping unused tool schemas!
        if has_tech_depth and not needs_tools:
            if has_fence or len(txt) > 450:
                tier = "agent"
                complexity = "standard"
            elif re.search(r"\b(?:race\s+condition|deadlock|big-?o|proof|invariant|theorem|architecture|distributed|consensus)\b", txt, re.I):
                tier = "agent"
                complexity = "standard"
            else:
                tier = "fast"
                complexity = "easy"
            return {
                "complexity": complexity,
                "tier": tier,
                "recommended_tier": tier,
                "needs_tools": False,
                "matched_packs": [],
                "reason": "technical_depth_guard_no_tools",
            }

        # Standard tool / coding turns
        if needs_tools or has_fence or has_mutating_code:
            tier = "agent" if (has_mutating_code or has_fence or has_path_or_url or has_explicit_tool or has_shade) else "fast"
            complexity = "standard" if tier == "agent" else "easy"
            return {
                "complexity": complexity,
                "tier": tier,
                "recommended_tier": tier,
                "needs_tools": needs_tools or (has_mutating_code and has_path_or_url),
                "matched_packs": matched_packs,
                "reason": "tool_or_coding_intent",
            }

        # Easy text transforms (rewrite/summarize/translate/explain)
        if len(txt) < 450:
            return {
                "complexity": "easy",
                "tier": "fast",
                "recommended_tier": "fast",
                "needs_tools": False,
                "matched_packs": [],
                "reason": "easy_non_tool_text",
            }

        return {
            "complexity": "standard",
            "tier": "agent",
            "recommended_tier": "agent",
            "needs_tools": False,
            "matched_packs": matched_packs,
            "reason": "long_non_tool_prompt",
        }

    def resolve_effective_tier(
        self,
        recommended_tier: str,
        *,
        needs_tools: bool = False,
        governor: Any = None,
    ) -> str:
        rec = str(recommended_tier or "agent").strip().lower()
        if rec not in ("nano", "fast", "agent", "deep"):
            rec = "agent"

        with self._lock:
            enabled = self._enabled
            prefer_cheap = self._prefer_cheapest_for_easy

        if not enabled:
            return "agent" if rec in ("nano", "fast") else rec

        gov = governor if governor is not None else self._governor
        gov_mode = ""
        if gov is not None:
            raw_mode = getattr(gov, "mode", None)
            if callable(raw_mode):
                try:
                    raw_mode = raw_mode()
                except Exception:
                    raw_mode = ""
            if not raw_mode and hasattr(gov, "get_status"):
                try:
                    st = gov.get_status()
                    if isinstance(st, dict):
                        raw_mode = st.get("mode", "")
                except Exception:
                    raw_mode = ""
            gov_mode = str(raw_mode or "").strip().lower()

        if gov_mode == "apex":
            return "deep" if rec == "deep" else "agent"
        if gov_mode == "survival_offline":
            return "nano"
        if gov_mode == "eco":
            if rec == "deep":
                return "agent"
            if rec == "agent":
                return "fast"
            if rec == "fast" and not needs_tools:
                return "nano"
            return rec

        # Default / balanced mode
        if not prefer_cheap and rec in ("nano", "fast"):
            return "agent"
        return rec

    def optimize(
        self,
        user_text: str,
        *,
        has_attachments: bool = False,
        context_refs: Sequence[str] = (),
        governor: Any = None,
        source_code: str | None = None,
        entry_func: str | None = None,
        test_cases: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Classify turn complexity, resolve effective tier, and optionally synthesize verified code variants."""
        routing = self.classify_complexity(
            user_text,
            has_attachments=has_attachments,
            context_refs=context_refs,
        )
        effective_tier = self.resolve_effective_tier(
            str(routing.get("tier") or "agent"),
            needs_tools=bool(routing.get("needs_tools", True)),
            governor=governor,
        )
        result: dict[str, Any] = {**routing, "effective_tier": effective_tier, "synthesis": None}
        if source_code and self.enabled:
            result["synthesis"] = synthesis_executor.synthesize_and_verify_variants(
                source_code,
                entry_func=entry_func,
                test_cases=test_cases,
            )
        return result

    def _build_pack_name_set(self, user_text: str, matched_packs: Sequence[str] | None = None) -> set[str]:
        selected: set[str] = set(CORE_ENGINEERING_PACK)
        packs = list(matched_packs) if matched_packs is not None else self.match_packs(user_text)
        for pk in packs[:2]:
            selected.update(DOMAIN_PACKS.get(pk, ()))
        # If there are more than 2 matched packs, include explicitly named tools anyway
        for m in _EXPLICIT_TOOL_RE.finditer(str(user_text or "")):
            selected.add(m.group(1).lower())
        return selected

    def select_scoped_tools(
        self,
        user_text: str,
        registry: ToolRegistry,
        *,
        scope: str = "chat",
        needs_tools: bool = True,
        shade_authorities: Iterable[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        all_tools = registry.get_openai_tools(scope=scope)  # type: ignore[arg-type]
        tools_total = len(all_tools)

        # Shade-scoped turns: never inject tool_expand and never override Shade authority boundaries
        if shade_authorities is not None or bool(getattr(registry, "is_shade_scoped", False)):
            sorted_shade_tools = sorted(
                all_tools,
                key=lambda t: str((t.get("function") or {}).get("name") or ""),
            )
            return sorted_shade_tools, {
                "tools_total": tools_total,
                "tools_sent": len(sorted_shade_tools),
                "tools_pruned": 0,
                "est_schema_tokens_saved": 0,
                "packs": [],
                "shade_scoped": True,
                "expanded_available": False,
            }

        with self._lock:
            enabled = self._enabled
            pruning = self._dynamic_schema_pruning

        if not enabled or not pruning:
            return all_tools, {
                "tools_total": tools_total,
                "tools_sent": tools_total,
                "tools_pruned": 0,
                "est_schema_tokens_saved": 0,
                "packs": [],
                "shade_scoped": False,
                "expanded_available": False,
            }

        if not needs_tools:
            saved = tools_total * _EST_TOKENS_PER_SCHEMA
            return [], {
                "tools_total": tools_total,
                "tools_sent": 0,
                "tools_pruned": tools_total,
                "est_schema_tokens_saved": saved,
                "packs": [],
                "shade_scoped": False,
                "expanded_available": False,
            }

        matched_packs = self.match_packs(user_text)
        allowed_names = self._build_pack_name_set(user_text, matched_packs=matched_packs)

        # Keep exact sorted order for provider prefix cache friendliness
        by_name: dict[str, dict[str, Any]] = {}
        for t in all_tools:
            fn = t.get("function") if isinstance(t, dict) else None
            name = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
            if not name:
                continue
            if name in allowed_names or name.lower() in allowed_names:
                by_name[name] = t

        pruned_count = max(0, tools_total - len(by_name))
        if pruned_count > 0:
            by_name["tool_expand"] = TOOL_EXPAND_SCHEMA

        scoped_list = [by_name[k] for k in sorted(by_name.keys())]
        saved = max(0, tools_total - len(scoped_list)) * _EST_TOKENS_PER_SCHEMA
        return scoped_list, {
            "tools_total": tools_total,
            "tools_sent": len(scoped_list),
            "tools_pruned": pruned_count,
            "est_schema_tokens_saved": saved,
            "packs": ["core", *matched_packs[:2]],
            "shade_scoped": False,
            "expanded_available": pruned_count > 0,
        }

    def expand_pack_tools(
        self,
        pack: str,
        registry: ToolRegistry,
        *,
        existing_tools: Sequence[dict[str, Any]] | None = None,
        scope: str = "chat",
    ) -> tuple[list[dict[str, Any]], list[str]]:
        if bool(getattr(registry, "is_shade_scoped", False)):
            return list(existing_tools or ()), []
        pk = str(pack or "all").strip().lower()
        all_tools = registry.get_openai_tools(scope=scope)  # type: ignore[arg-type]
        by_name: dict[str, dict[str, Any]] = {}
        prev_names: set[str] = set()
        for t in existing_tools or ():
            fn = t.get("function") if isinstance(t, dict) else None
            name = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
            if name:
                by_name[name] = t
                prev_names.add(name)

        target_names: set[str] | None = None
        if pk == "all":
            target_names = None
        elif pk == "core":
            target_names = set(CORE_ENGINEERING_PACK)
        elif pk in DOMAIN_PACKS:
            target_names = set(DOMAIN_PACKS[pk])
        else:
            target_names = None

        unlocked: list[str] = []
        for t in all_tools:
            fn = t.get("function") if isinstance(t, dict) else None
            name = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
            if not name:
                continue
            if target_names is None or name in target_names:
                if name not in by_name:
                    by_name[name] = t
                    unlocked.append(name)

        merged = [by_name[k] for k in sorted(by_name.keys())]
        return merged, sorted(unlocked)

    def compress_tool_output(
        self,
        text: str,
        *,
        tool_name: str = "",
        max_chars: int = 4000,
    ) -> tuple[str, int]:
        raw = str(text or "")
        with self._lock:
            enabled = self._enabled and self._tool_output_compression
        if not enabled:
            return raw, 0
        eff_max = max(400, int(max_chars))
        t_low = str(tool_name or "").strip().lower()
        if t_low in ("fs_read", "dev_read_file_slice"):
            eff_max = max(eff_max, 12_000)
        elif t_low == "self_inspect":
            eff_max = max(eff_max, 8_000)
        if len(raw) <= eff_max:
            return raw, 0

        head_budget = int(eff_max * 0.45)
        tail_budget = int(eff_max * 0.45)

        head = raw[:head_budget]
        if "\n" in head:
            nl = head.rfind("\n")
            if nl > head_budget // 2:
                head = head[:nl]

        tail = raw[-tail_budget:] if tail_budget > 0 else ""
        if "\n" in tail:
            nl = tail.find("\n")
            if 0 <= nl < len(tail) // 2:
                tail = tail[nl + 1 :]

        mid_start = len(head)
        mid_end = max(mid_start, len(raw) - len(tail))
        middle = raw[mid_start:mid_end]
        omitted_chars = max(0, len(middle))
        omitted_lines = middle.count("\n")

        diag_lines: list[str] = []
        seen_diag: set[str] = set()
        for ln in middle.splitlines():
            clean_ln = ln.strip()
            if not clean_ln:
                continue
            if _DIAG_LINE_RE.search(clean_ln):
                clipped = clean_ln[:220]
                if clipped not in seen_diag:
                    seen_diag.add(clipped)
                    diag_lines.append(clipped)
                if len(diag_lines) >= 12:
                    break

        diag_block = ""
        if diag_lines:
            diag_block = "\n" + "\n".join(diag_lines) + "\n"
        banner = (
            f"\n... [TokenOptimizer folded {omitted_chars} chars / {omitted_lines} lines"
            " | key diagnostics preserved above] ...\n"
        )
        folded = f"{head}{diag_block}{banner}{tail}"
        saved_chars = max(0, len(raw) - len(folded))
        return folded, saved_chars

    def record_turn_routing(
        self,
        *,
        provider: str,
        chosen_tier: str,
        chosen_model: str,
        baseline_model: str,
        tools_total: int,
        tools_sent: int,
        chars_compressed: int = 0,
    ) -> dict[str, Any]:
        tier = str(chosen_tier or "agent").strip().lower()
        if tier not in ("nano", "fast", "agent", "deep"):
            tier = "agent"
        t_total = max(0, int(tools_total))
        t_sent = max(0, int(tools_sent))
        t_pruned = max(0, t_total - t_sent)
        schema_tok_saved = t_pruned * _EST_TOKENS_PER_SCHEMA
        comp_tok_saved = max(0, int(chars_compressed)) // _CHARS_PER_TOKEN

        # Conservative per-turn estimate: baseline agent prompt (~1200 tok + full schemas) vs chosen tier
        est_in_tok = max(400, 1200 + t_total * _EST_TOKENS_PER_SCHEMA)
        est_out_tok = 350
        baseline_cost = estimate_cost_usd(provider, baseline_model, input_tokens=est_in_tok, output_tokens=est_out_tok)
        chosen_in_tok = max(250, 1200 + t_sent * _EST_TOKENS_PER_SCHEMA - comp_tok_saved)
        chosen_cost = estimate_cost_usd(provider, chosen_model, input_tokens=chosen_in_tok, output_tokens=est_out_tok)
        usd_saved = max(0.0, baseline_cost - chosen_cost)

        routing_tok_saved = 0
        if tier in ("nano", "fast") and baseline_model and chosen_model and baseline_model != chosen_model:
            routing_tok_saved = max(0, est_out_tok) if tier == "nano" else max(0, est_out_tok // 2)

        with self._lock:
            self._turns_routed += 1
            self._tools_pruned_total += t_pruned
            self._tokens_saved_routing += routing_tok_saved
            self._tokens_saved_schemas += schema_tok_saved
            self._tokens_saved_compression += comp_tok_saved
            self._est_usd_saved = round(self._est_usd_saved + usd_saved, 6)
            self._tier_distribution[tier] = self._tier_distribution.get(tier, 0) + 1
            self._persist_locked()

        evt_payload = {
            "complexity": "trivial" if tier == "nano" else ("easy" if tier == "fast" else ("hard" if tier == "deep" else "standard")),
            "tier": tier,
            "model": str(chosen_model or ""),
            "tools_sent": t_sent,
            "tools_pruned": t_pruned,
            "est_tokens_saved": schema_tok_saved + comp_tok_saved + routing_tok_saved,
            "est_usd_saved": round(usd_saved, 6),
        }
        self._emit("token_optimizer.routed", evt_payload)
        return self.get_stats()

    def configure(
        self,
        *,
        enabled: bool | None = None,
        prefer_cheapest_for_easy: bool | None = None,
        dynamic_schema_pruning: bool | None = None,
        tool_output_compression: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if prefer_cheapest_for_easy is not None:
                self._prefer_cheapest_for_easy = bool(prefer_cheapest_for_easy)
            if dynamic_schema_pruning is not None:
                self._dynamic_schema_pruning = bool(dynamic_schema_pruning)
            if tool_output_compression is not None:
                self._tool_output_compression = bool(tool_output_compression)
            self._persist_locked()
        return self.get_stats()

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            total_tokens_saved = (
                self._tokens_saved_routing
                + self._tokens_saved_schemas
                + self._tokens_saved_compression
            )
            return {
                "enabled": self._enabled,
                "prefer_cheapest_for_easy": self._prefer_cheapest_for_easy,
                "dynamic_schema_pruning": self._dynamic_schema_pruning,
                "tool_output_compression": self._tool_output_compression,
                "turns_routed": self._turns_routed,
                "tools_pruned_total": self._tools_pruned_total,
                "tokens_saved_routing": self._tokens_saved_routing,
                "tokens_saved_schemas": self._tokens_saved_schemas,
                "tokens_saved_compression": self._tokens_saved_compression,
                "total_tokens_saved": total_tokens_saved,
                "est_usd_saved": round(self._est_usd_saved, 6),
                "tier_distribution": dict(self._tier_distribution),
                "available_packs": list(TOOL_EXPAND_NAMES),
                "ts": time.time(),
            }


def register_token_optimizer_tools(registry: ToolRegistry, optimizer: TokenOptimizer | None = None) -> None:
    """Register `tool_expand` meta-tool (`READ_ONLY`, `hidden_from_llm=True` so it is only injected on pruned turns)."""

    async def _handle_tool_expand(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        _ = (optimizer, ctx)
        pack = str(args.get("pack") or "all").strip().lower()
        if pack not in TOOL_EXPAND_NAMES:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Unknown pack '{pack}'. Valid: {', '.join(TOOL_EXPAND_NAMES)}"}),
                summary=f"invalid pack {pack}",
            )
        if pack == "all":
            names = list(TOOL_EXPAND_NAMES)
        elif pack == "core":
            names = list(CORE_ENGINEERING_PACK)
        else:
            names = list(DOMAIN_PACKS.get(pack, ()))
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "pack": pack, "unlocked": names}, ensure_ascii=False),
            summary=f"expanded pack {pack} ({len(names)} tools)",
        )

    registry.register(
        ToolSpec(
            name="tool_expand",
            description="Unlock additional domain tool schemas for the next step of this turn.",
            parameters={
                "type": "object",
                "properties": {
                    "pack": {
                        "type": "string",
                        "enum": list(TOOL_EXPAND_NAMES),
                        "description": "Domain pack to unlock, or 'all'.",
                    }
                },
                "required": ["pack"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_tool_expand,
            mutating=False,
            worker_allowed=False,
            source="token_optimizer",
            hidden_from_llm=True,
        )
    )
