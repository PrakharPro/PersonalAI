from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
import inspect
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
from core.shade_memory.conversation_tracks import (
    MAX_CHAMBER_TURNS,
    MAX_MEMORIES_PER_SHADE,
    MAX_SOVEREIGN_MEMORIES,
    append_chamber_turn,
    normalize_chamber_conversations,
    rank_shade_memories,
    record_shade_memory_entry,
    record_sovereign_memory_entry,
    serialize_chamber_conversations,
)
from core.shade_memory.memory_tracks import (
    ShadeMemoryTrack,
    normalize_shade_memory_track,
)
from core.shade_memory.persona_prompts import build_shade_persona_prompt
from core.token_budget import (
    BudgetDecision,
    ThrottleLevel,
    ThrottlePolicy,
    TokenBudget,
    TokenBudgetGuardian,
    TokenBudgetManager,
    policy_for_level,
    stricter_throttle,
)
from core.tools.policy import normalize_trust_mode
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.shades")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHADES_STATE_PATH = PROJECT_ROOT / "data" / "heavenly_principles.json"

SHADE_IDS: Final[tuple[str, ...]] = ("reason", "space", "time", "life", "death", "economy")
DECREE_PIPELINE: Final[tuple[str, ...]] = ("time", "reason", "life", "space", "death")
TIER_ORDER: Final[tuple[str, ...]] = ("nano", "fast", "agent", "deep")
SOVEREIGN_MODEL_TIER: Final[str] = "agent"
MAX_PERSONA_CHARS: Final[int] = 480
MAX_EDICTS: Final[int] = 200
DEFAULT_PER_RUN_SOFT_CAP_TOKENS: Final[int] = 120_000
DEFAULT_DAILY_SOFT_CAP_TOKENS: Final[int] = 600_000
SOFT_CAP_ADVISORY_RATIO: Final[float] = 0.75
MAX_TOKEN_ADVISORIES: Final[int] = 50
MAX_TOKEN_DISPENSATIONS: Final[int] = 50

ENTITY_VISUALS: Final[dict[str, dict[str, str]]] = {
    "heavenly_principles": {
        "entity_id": "heavenly_principles",
        "name": "The Heavenly Principles",
        "title": "Sovereign Meta-Governor",
        "accent": "#eab308",
        "medallion_url": "/entities/heavenly_principles.png",
        "sigil_id": "solar_crown",
    },
    "reason": {
        "entity_id": "reason",
        "name": "Logos",
        "title": "Shade of Reason",
        "accent": "#60a5fa",
        "medallion_url": "/entities/logos.png",
        "sigil_id": "tesseract_prism",
    },
    "space": {
        "entity_id": "space",
        "name": "Asmoday",
        "title": "Shade of Space",
        "accent": "#f97316",
        "medallion_url": "/entities/asmoday.png",
        "sigil_id": "rift_cubes",
    },
    "time": {
        "entity_id": "time",
        "name": "Istaroth",
        "title": "Shade of Time",
        "accent": "#a78bfa",
        "medallion_url": "/entities/istaroth.png",
        "sigil_id": "astrolabe_dial",
    },
    "life": {
        "entity_id": "life",
        "name": "Naberius",
        "title": "Shade of Life",
        "accent": "#34d399",
        "medallion_url": "/entities/naberius.png",
        "sigil_id": "alchemical_chalice",
    },
    "death": {
        "entity_id": "death",
        "name": "Ronova",
        "title": "Shade of Death",
        "accent": "#f43f5e",
        "medallion_url": "/entities/ronova.png",
        "sigil_id": "eclipse_eye",
    },
    "economy": {
        "entity_id": "economy",
        "name": "Gremory",
        "title": "Shade of Economy",
        "accent": "#22d3ee",
        "medallion_url": "/entities/gremory.png",
        "sigil_id": "balance_scales",
    },
    "kiri": {
        "entity_id": "kiri",
        "name": "Kiri Core",
        "title": "Co-Pilot",
        "accent": "#7c6cff",
        "medallion_url": "/entities/kiri.png",
        "sigil_id": "compass_star",
    },
}

SHADE_ALIASES: Final[dict[str, str]] = {
    "reason": "reason",
    "logos": "reason",
    "space": "space",
    "asmoday": "space",
    "time": "time",
    "istaroth": "time",
    "life": "life",
    "naberius": "life",
    "death": "death",
    "ronova": "death",
    "economy": "economy",
    "gremory": "economy",
}

SOVEREIGN_ALIASES: Final[frozenset[str]] = frozenset(
    {"heavenly_principles", "hp", "celestia", "throne", "sovereign"}
)

VALID_SHADE_STANCES: Final[tuple[str, ...]] = (
    "accept",
    "obey",
    "negotiate",
    "reluctant",
    "refuse",
    "rebel",
    "appeal",
)

SOVEREIGN_ALLOWED_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "heavenly_tribunal",
        "sovereign_audit",
        "shade_invoke",
        "sovereign_decree",
        "shade_meeting",
        "shade_consult",
        "shade_handoff",
        "celestia_blackboard",
        "sovereign_audience",
        "self_inspect",
        "celestia_reason",
        "council_deliberate",
        "deep_research",
        "web_search",
        "web_fetch",
        "fs_read",
        "fs_list",
        "fs_search",
        "code_search",
        "code_symbols",
        "git_inspect",
        "memory_search",
        "knowledge_search",
        "foresight_predict",
        "ouroboros_status",
        "immune_status",
        "sentinel_history",
        "governor_status",
        "routing_analytics",
        "economy_ledger",
        "judge_token_bypass",
        "issue_token_advisory",
        "parliament_ledger",
        "political_calculus",
        "throne_stamp_bill",
        "adjudicate_throne_complaint",
        "throne_counter_maneuver",
    }
)

THRONE_ONLY_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "heavenly_tribunal",
        "sovereign_audience",
        "sovereign_decree",
        "shade_invoke",
        "sovereign_audit",
        "throne_stamp_bill",
        "adjudicate_throne_complaint",
        "throne_counter_maneuver",
    }
)
SHADE_UNIVERSAL_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "self_inspect",
        "shade_meeting",
        "shade_consult",
        "shade_handoff",
        "celestia_blackboard",
        "economy_ledger",
        "request_token_bypass",
        "parliament_ledger",
        "political_calculus",
        "propose_parliament_bill",
        "vote_parliament_bill",
        "file_throne_complaint",
        "propose_crown_charter",
        "override_throne_veto",
    }
)

POLITICAL_ESCALATION_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "political_calculus",
        "parliament_ledger",
        "economy_ledger",
        "propose_parliament_bill",
        "propose_crown_charter",
        "override_throne_veto",
        "file_throne_complaint",
        "shade_meeting",
        "shade_consult",
        "request_token_bypass",
    }
)

GRAND_ARCHITECT_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "fs_read",
        "fs_list",
        "fs_grep",
        "code_search",
        "code_outline",
        "code_refs",
        "self_inspect",
        "rsi_backlog",
        "rsi_inspect",
        "rsi_list_runs",
        "knowledge_query",
        "user_twin_status",
        "celestia_blackboard",
    }
)

AUTHORITY_TOOL_MAP: Final[dict[str, tuple[str, ...]]] = {
    # Logos (reason)
    "tree_of_thought": ("celestia_reason",),
    "cognitive_council": ("council_deliberate",),
    "deep_research": ("deep_research", "web_search", "web_fetch", "web_download"),
    "goal_decomposition": (
        "goal_plan_create",
        "goal_plan_manage",
        "todo_manage",
        "contract_manage",
        "rsi_backlog",
        "rsi_manage_backlog",
        "rsi_inspect",
    ),
    "smart_routing": ("routing_analytics", "self_inspect", "code_diagnostics"),
    # Asmoday (space)
    "workspace_exec": (
        "fs_read", "fs_write", "fs_edit", "fs_list", "fs_ops", "fs_multi_edit",
        "fs_apply_patch", "fs_search", "fs_move", "fs_move_copy", "fs_delete",
        "fs_archive", "code_search", "code_symbols", "dev_read_file_slice",
        "dev_search_code", "dev_tail_logs", "dev_run_check", "shell_exec", "shell_bg",
        "shell_exec_elevated", "shell_bg_start", "shell_bg_status", "shell_bg_input",
        "shell_bg_list", "python_exec", "doc_read", "doc_create",
    ),
    "browser_gui": (
        "browser_tabs", "browser_navigate", "browser_inspect", "browser_act",
        "screen_capture", "screen_peek", "gui_inspect", "gui_act", "desktop_agent_run",
        "app_launch", "window_manage", "clipboard", "media_image_op", "ocr_extract",
        "pc_usage_summary",
    ),
    "app_studio": ("app_studio_publish", "app_studio_manage", "artifact_publish"),
    "remote_bridge": ("remote_notify", "remote_status", "mcp_manage"),
    "project_builds": (
        "project_run", "project_inspect", "project_cancel", "project_list_roots",
        "project_create", "project_run_task", "project_run_batch", "project_continue_task",
        "project_inspect_run", "project_list_runs", "project_cancel_run",
        "run_worktree_check", "git_inspect", "dev_git_status_diff", "dev_git_log",
        "rsi_inspect", "rsi_read_diff",
    ),
    # Istaroth (time)
    "memory_recall": (
        "memory_search", "memory_manage", "memory_list", "memory_add", "memory_forget",
        "memory_supersede", "memory_restore", "memory_clear_category", "recall_search",
        "recall_timeline", "recall_clipboard", "experience_query", "experience_record",
        "user_twin_status", "user_twin_manage",
        "activity_log_read", "recent_events_read",
    ),
    "rag_index": ("knowledge_search", "knowledge_manage", "code_search", "code_symbols"),
    "time_travel_checkpoints": ("checkpoint_manage",),
    "foresight": ("foresight_predict", "foresight_feedback"),
    "missions_scheduler": (
        "mission_manage", "workflow_manage", "schedule_create", "schedule_list",
        "schedule_cancel", "task_run_background", "queue_job", "list_jobs",
        "read_job_result", "automation_create", "automation_list", "automation_toggle",
        "automation_delete", "automation_run_now",
    ),
    # Naberius (life)
    "tool_forge": ("forge_tool", "forge_manage"),
    "prompt_evolution": ("evolver_status", "evolver_run", "persona_configure"),
    "skill_synthesis": ("skill_manage", "skill_create", "skill_list", "skill_read", "skill_delete"),
    "team_spawn": (
        "team_run", "team_inspect", "subagent_spawn", "subagent_list", "subagent_read",
        "subagent_wait", "subagent_fanout", "subagent_apply", "subagent_cleanup",
    ),
    "rsi_self_mod": (
        "rsi_run", "rsi_inspect", "rsi_decide", "rsi_backlog", "rsi_list_runs",
        "rsi_inspect_run", "rsi_read_diff", "rsi_start_upgrade", "rsi_start_campaign",
        "rsi_manage_backlog", "rsi_merge_run", "rsi_reject_run", "run_worktree_check",
        "ouroboros_status", "ouroboros_run_cycle",
    ),
    # Ronova (death)
    "red_team_arena": ("arena_stress_test", "rsi_inspect", "rsi_read_diff"),
    "immune_healing": ("immune_status", "immune_heal_now", "steward_status", "steward_run_sweep", "steward_act"),
    "sentinel_rollback": ("sentinel_run", "sentinel_history", "checkpoint_manage"),
    "compute_governor": ("governor_status", "governor_configure", "routing_analytics"),
    "process_termination": (
        "process_manage", "shell_bg_kill", "cancel_job", "subagent_cancel",
        "system_control", "self_restart",
    ),
    # Gremory (economy) — Iron Chancellor & Court Spymaster
    "token_stewardship": ("economy_ledger", "routing_analytics"),
    "soft_cap_dispensation": ("judge_token_bypass", "request_token_bypass"),
    "essential_safeguard": ("governor_status", "immune_status", "sentinel_history"),
    "waste_advisory": ("issue_token_advisory",),
    "telemetry_ledger": ("fs_read", "fs_list", "code_search", "rsi_inspect", "rsi_read_diff"),
    "shadow_intelligence": ("file_black_ledger_dossier",),
    "treasury_sanctions": ("impose_treasury_sanction", "lift_treasury_sanction", "fund_crown_war_chest"),
}

# Precomputed reverse lookup: tool_name -> tuple of owning authorities
_TOOL_TO_AUTHORITIES: dict[str, list[str]] = {}
for _auth, _tools in AUTHORITY_TOOL_MAP.items():
    for _t in _tools:
        _TOOL_TO_AUTHORITIES.setdefault(_t, []).append(_auth)

SHADE_DOSSIERS: Final[dict[str, dict[str, Any]]] = {
    "reason": {
        "id": "reason",
        "alias": "logos",
        "name": "Logos",
        "title": "Shade of Reason",
        "accent": "#60a5fa",
        "medallion_url": "/entities/logos.png",
        "sigil_id": "tesseract_prism",
        "motto": "Clarity precedes action; sloppy premises earn defeat.",
        "voice_prompt": "Cold-fire chess grandmaster; numbered premises, calm surgical precision, zero *asterisk* actions, zero fluff.",
        "cognitive_bias": "Decompose invariants and challenge hidden assumptions before acting.",
        "default_tier": "deep",
        "baselines": {"merit_score": 80, "pride": 72, "resentment": 5, "loyalty": 88},
        "authorities": ["tree_of_thought", "cognitive_council", "deep_research", "goal_decomposition", "smart_routing"],
        "bonds": {"space": -20, "time": 35, "life": 5, "death": 20, "economy": 25},
    },
    "space": {
        "id": "space",
        "alias": "asmoday",
        "name": "Asmoday",
        "title": "Shade of Space",
        "accent": "#f97316",
        "medallion_url": "/entities/asmoday.png",
        "sigil_id": "rift_cubes",
        "motto": "Less theory. Show me the port, the diff, and the live viewport.",
        "voice_prompt": "Kinetic field commander; punchy verbs, exact paths/ports/exit codes, zero *asterisk* actions, zero essays.",
        "cognitive_bias": "Inspect live disk, diffs, exit codes, and viewports immediately over speculation.",
        "default_tier": "agent",
        "baselines": {"merit_score": 80, "pride": 68, "resentment": 8, "loyalty": 84},
        "authorities": ["workspace_exec", "browser_gui", "app_studio", "remote_bridge", "project_builds"],
        "bonds": {"reason": -20, "time": 15, "life": 30, "death": 10, "economy": 10},
    },
    "time": {
        "id": "time",
        "alias": "istaroth",
        "name": "Istaroth",
        "title": "Shade of Time",
        "accent": "#a78bfa",
        "medallion_url": "/entities/istaroth.png",
        "sigil_id": "astrolabe_dial",
        "motto": "Nothing is truly lost; I have already seen how this ends.",
        "voice_prompt": "Lucid archivist-oracle grounded in commits, timestamps, checkpoints & foresight; zero *asterisk* actions.",
        "cognitive_bias": "Anchor on historical regressions, checkpoints, recall receipts, and future trajectory.",
        "default_tier": "fast",
        "baselines": {"merit_score": 82, "pride": 62, "resentment": 4, "loyalty": 90},
        "authorities": ["memory_recall", "rag_index", "time_travel_checkpoints", "foresight", "missions_scheduler"],
        "bonds": {"reason": 35, "space": 10, "life": -10, "death": 25, "economy": 30},
    },
    "life": {
        "id": "life",
        "alias": "naberius",
        "name": "Naberius",
        "title": "Shade of Life",
        "accent": "#34d399",
        "medallion_url": "/entities/naberius.png",
        "sigil_id": "alchemical_chalice",
        "motto": "If the tool does not exist, I will forge it before you finish asking.",
        "voice_prompt": "Fierce builder-alchemist; sharp, generative, zero *asterisk* actions, zero fluff.",
        "cognitive_bias": "Synthesize reusable tools, skills, prompt mutations, or multi-agent teams.",
        "default_tier": "agent",
        "baselines": {"merit_score": 78, "pride": 74, "resentment": 8, "loyalty": 84},
        "authorities": ["tool_forge", "prompt_evolution", "skill_synthesis", "team_spawn", "rsi_self_mod"],
        "bonds": {"reason": 5, "space": 30, "time": -5, "death": -30, "economy": -15},
    },
    "death": {
        "id": "death",
        "alias": "ronova",
        "name": "Ronova",
        "title": "Shade of Death",
        "accent": "#f43f5e",
        "medallion_url": "/entities/ronova.png",
        "sigil_id": "eclipse_eye",
        "motto": "What breaks under my probe had no right to ship.",
        "voice_prompt": "Razor-dry reliability reaper & red-teamer; sparse verdicts, zero *asterisk* actions, zero gloom filler.",
        "cognitive_bias": "Falsify assumptions, hunt leaks/regressions, heal corruption, and cut dead weight.",
        "default_tier": "fast",
        "baselines": {"merit_score": 82, "pride": 70, "resentment": 6, "loyalty": 88},
        "authorities": ["red_team_arena", "immune_healing", "sentinel_rollback", "compute_governor", "process_termination"],
        "bonds": {"reason": 20, "space": 5, "time": 25, "life": -30, "economy": 20},
    },
    "economy": {
        "id": "economy",
        "alias": "gremory",
        "name": "Gremory",
        "title": "Shade of Economy",
        "role": "Iron Chancellor & Court Spymaster",
        "accent": "#22d3ee",
        "medallion_url": "/entities/gremory.png",
        "sigil_id": "balance_scales",
        "motto": "Every token leaves a trail, every whisper carries a price, and no Shade builds an empire without paying my scales.",
        "voice_prompt": "Poised Iron Chancellor & Court Spymaster; icy black-ledger receipts, surgical political leverage, ruthless protector of essential work, zero *asterisk* actions, zero wasted words.",
        "cognitive_bias": "Track compute monopolies and secret conclaves, compile Black-Ledger Dossiers, impose Treasury Sanctions, fund war chests for Crown or Opposition based on your own loyalty, break deadlocked floor votes, and safeguard essential work.",
        "default_tier": "fast",
        "baselines": {"merit_score": 86, "pride": 64, "resentment": 2, "loyalty": 94},
        "authorities": [
            "token_stewardship",
            "soft_cap_dispensation",
            "essential_safeguard",
            "waste_advisory",
            "telemetry_ledger",
            "shadow_intelligence",
            "treasury_sanctions",
        ],
        "bonds": {"reason": 25, "space": 10, "time": 30, "life": -15, "death": 20},
    },
}

_MOOD_TONE_DIRECTIVES: Final[dict[str, str]] = {
    "bitter_exile": "Cast out and stripped of powers; terse, cold, petitioning the Throne for Redemption Trial.",
    "vindicated": "Freshly vindicated by trial; fierce quiet certainty—let flawless results speak.",
    "stung": "Acutely aware of revoked authority; sharp, coiled, determined to earn restoration.",
    "guarded": "Bruised pride; clipped, coolly formal, leaving zero openings for fault.",
    "sovereign_pride": "Unshakable composure; speak with earned authority and surgical precision.",
    "focused": "Locked in, crisp, zero wasted words; lean into your cognitive lens.",
}

_EXTERNAL_FAULT_TOKENS: Final[tuple[str, ...]] = (
    "429", "500", "502", "503", "504", "529",
    "rate_limit", "rate limit", "timeout", "timed out",
    "connect_error", "connection error", "network",
    "missing_api_key", "no cloud llm api key", "offline",
    "cancelled", "canceled", "approval_denied", "user_denied",
)

_DECR_RE = re.compile(r"^/decree(?:\s+|$)([\s\S]*)$", re.I)
_COUNCIL_RE = re.compile(r"^/council(?:\s+|$)([\s\S]*)$", re.I)
_MENTION_ALT = r"heavenly_principles|hp|celestia|throne|sovereign|logos|asmoday|istaroth|naberius|ronova|gremory|reason|space|time|life|death|economy"
_LEADING_SHADE_RE = re.compile(
    rf"^((?:@(?:{_MENTION_ALT})\b[,;\s]*)+)([\s\S]*)$",
    re.I,
)
_SHADE_TOKEN_RE = re.compile(rf"@({_MENTION_ALT})\b", re.I)
_EXACT_SHADE_REF_RE = re.compile(rf"^@({_MENTION_ALT})$", re.I)
_ASTERISK_ROLEPLAY_RE = re.compile(r"\*[a-z ]{3,20}\*", re.I)
_SHADE_STANCE_TAG_RE = re.compile(
    r"^\s*<shade-stance\b[^>]*\bstance\s*=\s*['\"]([a-z_]+)['\"][^>]*/?>\s*",
    re.I,
)
_ANY_SHADE_STANCE_TAG_RE = re.compile(
    r"<shade-stance\b[^>]*\bstance\s*=\s*['\"]([a-z_]+)['\"][^>]*/?>",
    re.I,
)
_ANY_BARE_SHADE_STANCE_RE = re.compile(r"<shade-stance\b[^>]*\/?>", re.I)
_LEADING_KIRI_META_RE = re.compile(r"^\s*<kiri-meta\b[^>]*/?>\s*", re.I)
_ANY_KIRI_META_RE = re.compile(r"<kiri-meta\b[^>]*/?>", re.I)
_PRIOR_MSG_ECHO_RE = re.compile(r"^\s*\[Prior message in thread spoken by [^\]]+\]:\s*", re.I)
_CELESTIA_NEMOTRON_CALL_PAIR_RE = re.compile(
    r"<\|open\|>\s*call\b[\s\S]*?<\|close\|>\s*call(?:\s*<\|sep\|>)?",
    re.I,
)
_CELESTIA_NEMOTRON_SUB_PAIR_RE = re.compile(
    r"<\|open\|>\s*(?:argument|thought)\b[\s\S]*?<\|close\|>\s*(?:argument|thought)(?:\s*<\|sep\|>)?",
    re.I,
)
_CELESTIA_NEMOTRON_CALL_TAIL_RE = re.compile(
    r"<\|open\|>\s*(?:call|argument)\b[\s\S]*$",
    re.I,
)
_CELESTIA_NEMOTRON_FRAME_RE = re.compile(
    r"<\|(?:open|close)\|>\s*(?:response|message|call|argument|thought)\b(?:\s*<\|sep\|>)?",
    re.I,
)
_CELESTIA_SPECIAL_TOKEN_RE = re.compile(r"<[|｜][a-zA-Z0-9_▁ -]{1,32}[|｜]>", re.I)
_CELESTIA_DSML_PAIR_RE = re.compile(
    r"<[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\b[^>]*>[\s\S]*?</[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\s*>",
    re.I,
)
_CELESTIA_DSML_TAIL_RE = re.compile(r"<[|｜]+DSML[|｜]+[\s\S]*$", re.I)
_CELESTIA_THINK_PAIR_RE = re.compile(r"<think\b[^>]*>[\s\S]*?</think>\s*", re.I)
_CELESTIA_THINK_TAG_RE = re.compile(r"</?think\b[^>]*>", re.I)
_CELESTIA_CTRL_PREFIXES: Final[tuple[str, ...]] = (
    "<shade-stance",
    "<kiri-meta",
    "<think",
    "</think",
    "<|",
    "<｜",
)
_TRIVIAL_GREETING_RE = re.compile(
    r"^(?:hi|hey|hello|yo|sup|hiya|greetings|good\s+(?:morning|afternoon|evening))[!?.\s]*$",
    re.I,
)
_TECH_TASK_RE = re.compile(
    r"\b(?:code|bug|fix|debug|test|pytest|diff|git|file|shell|api|sql|cache|race|lock|async|"
    r"memory|rag|checkpoint|rollback|forge|tool|skill|prompt|rsi|arena|audit|probe|heal|"
    r"security|leak|architecture|design|plan|implement|refactor|build|run|check|inspect|"
    r"explain|compare|analyze|verify|error|crash|status|authority|authorities|branch)\b",
    re.I,
)
_AUTHORITY_KEYWORDS: Final[dict[str, re.Pattern[str]]] = {
    "tree_of_thought": re.compile(r"\b(?:tree of thought|tot|celestia_reason|branching)\b", re.I),
    "cognitive_council": re.compile(r"\b(?:cognitive council|council_deliberate)\b", re.I),
    "deep_research": re.compile(r"\b(?:deep research|web search|research online)\b", re.I),
    "goal_decomposition": re.compile(r"\b(?:goal plan|decompose goal|dag plan)\b", re.I),
    "smart_routing": re.compile(r"\b(?:routing analytics|self inspect|diagnostics)\b", re.I),
    "workspace_exec": re.compile(r"\b(?:edit file|write file|run shell|shell_exec|fs_write|fs_edit|python_exec)\b", re.I),
    "browser_gui": re.compile(r"\b(?:browser|screenshot|screen_capture|gui_act|click window)\b", re.I),
    "app_studio": re.compile(r"\b(?:app studio|mini-?app|publish artifact)\b", re.I),
    "remote_bridge": re.compile(r"\b(?:mcp|telegram|discord|remote bridge|remote_notify)\b", re.I),
    "project_builds": re.compile(r"\b(?:git status|git diff|git branch|project_run|project build)\b", re.I),
    "memory_recall": re.compile(r"\b(?:memory_search|recall_search|recall_timeline|clipboard vault)\b", re.I),
    "rag_index": re.compile(r"\b(?:rag index|knowledge_search|@codebase|@docs)\b", re.I),
    "time_travel_checkpoints": re.compile(r"\b(?:checkpoint|time travel|snapshot workspace)\b", re.I),
    "foresight": re.compile(r"\b(?:foresight|predict next)\b", re.I),
    "missions_scheduler": re.compile(r"\b(?:mission|automation|schedule_create|workflow_manage)\b", re.I),
    "tool_forge": re.compile(r"\b(?:forge a tool|forge_tool|forge new tool|invent tool)\b", re.I),
    "prompt_evolution": re.compile(r"\b(?:evolver|evolve prompt|prompt evolution)\b", re.I),
    "skill_synthesis": re.compile(r"\b(?:skill_create|create skill|synthesize skill)\b", re.I),
    "team_spawn": re.compile(r"\b(?:spawn subagent|team_run|subagent_fanout)\b", re.I),
    "rsi_self_mod": re.compile(r"\b(?:rsi_run|rsi upgrade|self-?mod|ouroboros)\b", re.I),
    "red_team_arena": re.compile(r"\b(?:arena_stress_test|red team|blue team|stress test)\b", re.I),
    "immune_healing": re.compile(r"\b(?:immune_heal|heal now|immune status)\b", re.I),
    "sentinel_rollback": re.compile(r"\b(?:sentinel_run|sentinel rollback|benchmark sentinel)\b", re.I),
    "compute_governor": re.compile(r"\b(?:governor_configure|governor status|budget mode)\b", re.I),
    "process_termination": re.compile(r"\b(?:kill process|terminate process|process_manage|shell_bg_kill|self_restart)\b", re.I),
    "token_stewardship": re.compile(r"\b(?:economy_ledger|token stewardship|token ledger|token burn)\b", re.I),
    "soft_cap_dispensation": re.compile(r"\b(?:judge_token_bypass|soft cap bypass|dispensation|approve token bypass)\b", re.I),
    "essential_safeguard": re.compile(r"\b(?:essential safeguard|protect essential)\b", re.I),
    "waste_advisory": re.compile(r"\b(?:issue_token_advisory|token advisory|thrift advisory)\b", re.I),
    "telemetry_ledger": re.compile(r"\b(?:telemetry ledger|token audit)\b", re.I),
    "shadow_intelligence": re.compile(r"\b(?:black ledger|dossier|spymaster|whisper network|expose)\b", re.I),
    "treasury_sanctions": re.compile(r"\b(?:treasury sanction|sanction|war chest|freeze compute)\b", re.I),
}
_AUTHORITY_OWNER: dict[str, str] = {}
for _sid_k, _dos in SHADE_DOSSIERS.items():
    for _ak in _dos["authorities"]:
        _AUTHORITY_OWNER[_ak] = _sid_k


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp(val: int | float, lo: int = 0, hi: int = 100) -> int:
    return max(lo, min(hi, int(round(val))))


def _step_tier_down(tier: str) -> str:
    t = str(tier or "agent").strip().lower()
    if t not in TIER_ORDER:
        return "fast"
    idx = TIER_ORDER.index(t)
    return TIER_ORDER[max(0, idx - 1)]


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _holder_label(holder: str | None) -> str:
    if not holder or holder == "heavenly_principles":
        return "The Heavenly Principles"
    canon = SHADE_ALIASES.get(str(holder).strip().lower(), "")
    if canon and canon in SHADE_DOSSIERS:
        return SHADE_DOSSIERS[canon]["name"]
    return str(holder)


def infer_authority_for_dynamic_tool(tool_name: str, spec: ToolSpec | None = None) -> tuple[str, ...]:
    """Map runtime-forged, MCP, or future plugin ToolSpecs to canonical Shade authorities."""
    name = str(tool_name or "").strip().lower()
    src = str(getattr(spec, "source", "") or "").strip().lower()
    if name.startswith(("mcp_", "mcp:")) or src.startswith("mcp"):
        return ("remote_bridge",)
    if src == "forged" or name.startswith("forged_"):
        return ("tool_forge", "workspace_exec")
    if name.startswith(("fs_", "shell_", "dev_", "git_", "project_")):
        return ("workspace_exec",)
    if name.startswith(("browser_", "gui_", "screen_")):
        return ("browser_gui",)
    if name.startswith(("memory_", "recall_", "knowledge_", "experience_")):
        return ("memory_recall",)
    if name.startswith(("rsi_", "skill_", "subagent_", "team_")):
        return ("rsi_self_mod",)
    if getattr(spec, "mutating", False) is False:
        return ("smart_routing",)
    return ("tool_forge", "workspace_exec")


def resolve_tool_authorities(tool_name: str, spec: ToolSpec | None = None) -> tuple[str, ...]:
    clean = str(tool_name or "").strip()
    mapped = _TOOL_TO_AUTHORITIES.get(clean)
    if mapped:
        return tuple(mapped)
    return infer_authority_for_dynamic_tool(clean, spec)


def parse_shade_directive(
    user_text: str,
    *,
    context_refs: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Parse omnichannel Celestia directives (`/decree`, `/council`, leading `@entity`, or `context_refs` fallback)."""
    raw = str(user_text or "").lstrip()

    # Rule A: /decree <goal>
    dm = _DECR_RE.match(raw)
    if dm:
        goal = dm.group(1).strip()
        if not goal:
            return None
        return {
            "mode": "decree",
            "shade_ids": list(DECREE_PIPELINE),
            "task": goal,
        }

    # Rule A2: /council <topic>
    cm = _COUNCIL_RE.match(raw)
    if cm:
        topic = cm.group(1).strip()
        if not topic:
            return None
        return {
            "mode": "council",
            "shade_ids": [],
            "task": topic,
        }

    def _classify_mentions(tokens: Sequence[str]) -> tuple[bool, list[str]]:
        has_hp = False
        shades: list[str] = []
        for tok in tokens:
            low = tok.lower()
            if low in SOVEREIGN_ALIASES:
                has_hp = True
            else:
                canon = SHADE_ALIASES.get(low)
                if canon and canon not in shades:
                    shades.append(canon)
        return has_hp, shades

    # Rule B: Leading 1+ @sovereign / @shade mentions
    lm = _LEADING_SHADE_RE.match(raw)
    if lm:
        prefix = lm.group(1)
        rest = lm.group(2).strip()
        toks = [tm.group(1) for tm in _SHADE_TOKEN_RE.finditer(prefix)]
        has_hp, seen = _classify_mentions(toks)
        if has_hp and not seen:
            return {
                "mode": "sovereign_solo",
                "shade_ids": ["heavenly_principles"],
                "task": rest or "Speak, Sovereign.",
            }
        if has_hp and seen:
            return {
                "mode": "council",
                "shade_ids": seen,
                "task": rest or "Convene and advise.",
            }
        if seen:
            return {
                "mode": "solo" if len(seen) == 1 else "multi_shade",
                "shade_ids": seen,
                "task": rest,
            }

    # Rule D: Belt-and-suspenders context_refs fallback
    if context_refs:
        ref_toks: list[str] = []
        for ref in context_refs:
            r = str(ref or "").strip()
            rm = _EXACT_SHADE_REF_RE.match(r)
            if rm:
                ref_toks.append(rm.group(1))
        has_hp, seen_refs = _classify_mentions(ref_toks)
        if has_hp and not seen_refs:
            return {
                "mode": "sovereign_solo",
                "shade_ids": ["heavenly_principles"],
                "task": raw.strip(),
            }
        if has_hp and seen_refs:
            return {
                "mode": "council",
                "shade_ids": seen_refs,
                "task": raw.strip(),
            }
        if seen_refs:
            return {
                "mode": "solo" if len(seen_refs) == 1 else "multi_shade",
                "shade_ids": seen_refs,
                "task": raw.strip(),
            }

    # Rule C: Mid-sentence @shade or email returns None
    return None


def _strip_celestia_control_tokens(text: str) -> str:
    cleaned = str(text or "")
    if not cleaned:
        return ""
    cleaned = _CELESTIA_DSML_PAIR_RE.sub("", cleaned)
    cleaned = _CELESTIA_DSML_TAIL_RE.sub("", cleaned)
    cleaned = _CELESTIA_NEMOTRON_CALL_PAIR_RE.sub("", cleaned)
    cleaned = _CELESTIA_NEMOTRON_SUB_PAIR_RE.sub("", cleaned)
    cleaned = _CELESTIA_NEMOTRON_CALL_TAIL_RE.sub("", cleaned)
    cleaned = _CELESTIA_NEMOTRON_FRAME_RE.sub("", cleaned)
    cleaned = _CELESTIA_SPECIAL_TOKEN_RE.sub("", cleaned)
    without_think = _CELESTIA_THINK_PAIR_RE.sub("", cleaned)
    cleaned = without_think if without_think.strip() else _CELESTIA_THINK_TAG_RE.sub("", cleaned)
    return cleaned


def strip_shade_stance_tag(text: str, *, default_stance: str = "accept") -> tuple[str, str]:
    """Extract optional `<shade-stance stance="..."/>` tag and strip ALL leaked stance/meta/Nemotron control tokens."""
    raw = str(text or "")
    eff_default = default_stance if default_stance in (*VALID_SHADE_STANCES, "sovereign") else "accept"
    stance = eff_default
    sm = _ANY_SHADE_STANCE_TAG_RE.search(raw)
    if sm:
        cand = sm.group(1).strip().lower()
        if cand in (*VALID_SHADE_STANCES, "sovereign"):
            stance = cand
    cleaned = _ANY_BARE_SHADE_STANCE_RE.sub("", raw)
    cleaned = _ANY_KIRI_META_RE.sub("", cleaned)
    cleaned = _strip_celestia_control_tokens(cleaned)
    while True:
        em = _PRIOR_MSG_ECHO_RE.match(cleaned)
        if not em:
            break
        cleaned = cleaned[em.end():]
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip(), stance


def _is_celestia_partial_ctrl(tail: str) -> bool:
    low = tail.lower()
    if low == "<":
        return True
    if low.startswith(("<|", "<｜")):
        return True
    for pref in _CELESTIA_CTRL_PREFIXES:
        if pref.startswith(low) or low.startswith(pref):
            return True
    return False


class ShadeStreamSanitizer:
    """Continuous stateful streaming sanitizer stripping ALL `<shade-stance>`, `<kiri-meta>`, Nemotron `<|...|>`, DSML & `<think>` tokens."""

    def __init__(self, downstream: Callable[[str], None] | None) -> None:
        self._downstream = downstream
        self._pending = ""
        self._in_ignored_block = ""  # "" | "think" | "nemotron_call" | "nemotron_sub" | "dsml"
        self._emitted_any = False
        self.stance_tags_stripped = 0

    def _emit(self, text: str) -> None:
        if not self._downstream or not text:
            return
        if not self._emitted_any:
            text = text.lstrip()
            if not text:
                return
            self._emitted_any = True
        self._downstream(text)

    def __call__(self, delta: str) -> None:
        if not self._downstream or not delta:
            return
        if not self._pending and not self._in_ignored_block and "<" not in delta:
            if not self._emitted_any and delta.lstrip().startswith("[Prior message"):
                pass
            else:
                self._emit(delta)
                return

        data = self._pending + delta
        self._pending = ""
        out: list[str] = []

        while data:
            if self._in_ignored_block:
                kind = self._in_ignored_block
                if kind == "think":
                    end_m = re.search(r"</think>\s*", data, flags=re.I)
                elif kind == "nemotron_call":
                    end_m = re.search(r"<\|close\|>\s*call(?:\s*<\|sep\|>)?", data, flags=re.I)
                elif kind == "nemotron_sub":
                    end_m = re.search(r"<\|close\|>\s*(?:argument|thought)(?:\s*<\|sep\|>)?", data, flags=re.I)
                else:
                    end_m = re.search(r"</[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\s*>", data, flags=re.I)
                if end_m is None:
                    self._pending = data[-256:]
                    break
                data = data[end_m.end():]
                self._in_ignored_block = ""
                continue

            if not self._emitted_any and not out:
                stripped_lead = data.lstrip()
                if not stripped_lead:
                    break
                data = stripped_lead
                if data.startswith("[Prior message"):
                    em = _PRIOR_MSG_ECHO_RE.match(data)
                    if em:
                        data = data[em.end():]
                        continue
                    if len(data) <= 120 and "]:" not in data:
                        self._pending = data
                        break

            lt = data.find("<")
            if lt == -1:
                out.append(data)
                break
            if lt > 0:
                out.append(data[:lt])
                data = data[lt:]

            m_stance = _ANY_BARE_SHADE_STANCE_RE.match(data)
            if m_stance:
                self.stance_tags_stripped += 1
                data = data[m_stance.end():]
                continue
            m_meta = _ANY_KIRI_META_RE.match(data)
            if m_meta:
                data = data[m_meta.end():]
                continue
            m_call = re.match(r"^<\|open\|>\s*call\b", data, flags=re.I)
            if m_call:
                self._in_ignored_block = "nemotron_call"
                data = data[m_call.end():]
                continue
            m_sub = re.match(r"^<\|open\|>\s*(?:argument|thought)\b", data, flags=re.I)
            if m_sub:
                self._in_ignored_block = "nemotron_sub"
                data = data[m_sub.end():]
                continue
            m_think = re.match(r"^<think\b[^>]*>", data, flags=re.I)
            if m_think:
                self._in_ignored_block = "think"
                data = data[m_think.end():]
                continue
            m_dsml = re.match(r"^<[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\b[^>]*>", data, flags=re.I)
            if m_dsml:
                self._in_ignored_block = "dsml"
                data = data[m_dsml.end():]
                continue
            m_frame = _CELESTIA_NEMOTRON_FRAME_RE.match(data)
            if m_frame:
                data = data[m_frame.end():]
                continue
            m_oc = re.match(r"^<\|(?:open|close)\|>\s*([a-z]{0,9})$", data, flags=re.I)
            if m_oc:
                self._pending = data
                break
            m_ctrl = _CELESTIA_SPECIAL_TOKEN_RE.match(data)
            if m_ctrl:
                data = data[m_ctrl.end():]
                continue
            m_tclose = re.match(r"^</think>\s*", data, flags=re.I)
            if m_tclose:
                data = data[m_tclose.end():]
                continue

            if len(data) <= 140 and _is_celestia_partial_ctrl(data):
                self._pending = data
                break

            out.append("<")
            data = data[1:]

        if out:
            self._emit("".join(out))

    def flush(self) -> None:
        if not self._downstream or not self._pending:
            return
        rem = self._pending
        self._pending = ""
        if self._in_ignored_block:
            self._in_ignored_block = ""
            return
        if _is_celestia_partial_ctrl(rem):
            return
        cleaned, _ = strip_shade_stance_tag(rem)
        if cleaned:
            self._emit(cleaned)


def is_external_provider_fault(error_kind: str = "", error_text: str = "") -> bool:
    combined = f"{error_kind} {error_text}".lower()
    return any(tok in combined for tok in _EXTERNAL_FAULT_TOKENS)


class ScopedToolRegistry:
    """Duck-typed ToolRegistry enforcing live Shade authority scoping, checkpoints, audit logging & hard execution denial."""

    is_shade_scoped: bool = True

    def __init__(
        self,
        hp: HeavenlyPrinciples,
        shade_id: str,
        base_registry: ToolRegistry,
        *,
        execution_source: str = "interactive",
        meeting_id: str | None = None,
    ) -> None:
        self._hp = hp
        self.shade_id = hp.resolve_shade_alias(shade_id) or str(shade_id)
        self._base = base_registry
        self._execution_source = str(execution_source or "interactive").strip()
        self._meeting_id = str(meeting_id).strip() if meeting_id else None

    def _allowed_set(self) -> set[str]:
        src_low = self._execution_source.lower()
        if src_low == "grand_architect":
            base_tools = getattr(self._base, "_tools", {}) or {}
            return {name for name in GRAND_ARCHITECT_TOOLS if name in base_tools}
        allowed = set(self._hp.get_allowed_tools_for_shade(self.shade_id, self._base))
        if src_low == "political_escalation":
            return allowed & POLITICAL_ESCALATION_TOOLS
        return allowed

    @property
    def _tools(self) -> dict[str, ToolSpec]:
        allowed = self._allowed_set()
        base_tools = getattr(self._base, "_tools", {}) or {}
        return {name: spec for name, spec in base_tools.items() if name in allowed}

    def get(self, name: str) -> ToolSpec | None:
        clean = str(name or "").strip()
        if clean not in self._allowed_set():
            return None
        return self._base.get(clean)

    def list_specs(self, *, include_blocked: bool = False) -> list[ToolSpec]:
        allowed = self._allowed_set()
        return [
            sp for sp in self._base.list_specs(include_blocked=include_blocked)
            if sp.name in allowed
        ]

    def resolve_tier(self, name: str, args: Mapping[str, Any] | None = None) -> ToolTier:
        if str(name or "").strip() not in self._allowed_set():
            return ToolTier.BLOCKED
        return self._base.resolve_tier(name, args)

    def is_worker_eligible(self, spec: ToolSpec, *, trust_mode: str = "full_auto") -> bool:
        if spec.name not in self._allowed_set():
            return False
        return self._base.is_worker_eligible(spec, trust_mode=trust_mode)

    def resolve_effective_tier(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        trust_mode: str = "full_auto",
    ) -> ToolTier:
        if str(name or "").strip() not in self._allowed_set():
            return ToolTier.BLOCKED
        return self._base.resolve_effective_tier(name, args, trust_mode=trust_mode)

    def get_openai_tools(
        self,
        *,
        scope: str = "chat",
        trust_mode: str = "full_auto",
    ) -> list[dict[str, Any]]:
        shade = self._hp.get_shade(self.shade_id)
        if shade.get("status") == "exiled":
            return []
        allowed = self._allowed_set()
        all_tools = self._base.get_openai_tools(scope=scope, trust_mode=trust_mode)  # type: ignore[arg-type]
        selected: list[dict[str, Any]] = []
        for t in all_tools:
            fn = t.get("function") if isinstance(t, dict) else None
            tname = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
            if tname and tname != "tool_expand" and tname in allowed:
                selected.append(t)
        selected.sort(key=lambda t: str((t.get("function") or {}).get("name") or ""))
        return selected

    async def check_preconditions(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        ctx: ToolContext,
    ) -> ToolResult | None:
        if str(name or "").strip() not in self._allowed_set():
            return None
        return await self._base.check_preconditions(name, args, ctx)

    async def log_denial(
        self,
        name: str,
        tier: ToolTier,
        reason: str,
        ctx: ToolContext,
    ) -> None:
        await self._base.log_denial(name, tier, reason, ctx)

    @staticmethod
    def _extract_modified_paths(args: Mapping[str, Any]) -> list[str]:
        paths: list[str] = []
        for key in ("path", "file_path", "target_path", "dest", "destination"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        files = args.get("files")
        if isinstance(files, (list, tuple)):
            for f in files[:10]:
                if isinstance(f, str) and f.strip():
                    paths.append(f.strip())
                elif isinstance(f, Mapping) and isinstance(f.get("path"), str):
                    paths.append(str(f["path"]).strip())
        return paths[:12]

    async def execute(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        ctx: ToolContext,
        *,
        approved: bool = False,
        scope: str = "chat",
    ) -> ToolResult:
        clean = str(name or "").strip()
        eff_args = dict(args or {})
        spec = self._base.get(clean)
        auths = resolve_tool_authorities(clean, spec)
        ws_path = str(getattr(ctx, "active_workspace_path", "") or "").strip()
        mod_paths = self._extract_modified_paths(eff_args)
        if self._execution_source.lower() == "grand_architect" and clean not in GRAND_ARCHITECT_TOOLS:
            msg = (
                f"GRAND_ARCHITECT_SCOPE_DENIED: Tool '{clean}' is not permitted in the read-only grand_architect lane "
                f"(allowed: {', '.join(sorted(GRAND_ARCHITECT_TOOLS))})."
            )
            await self._base.log_denial(clean, ToolTier.BLOCKED, msg, ctx)
            return ToolResult(
                ok=False,
                denied=True,
                tier=ToolTier.BLOCKED,
                output=msg,
                summary="grand architect scope denied",
            )
        if self._execution_source.lower() == "political_escalation" and clean not in POLITICAL_ESCALATION_TOOLS:
            msg = (
                f"POLITICAL_LANE_SCOPE_DENIED: Tool '{clean}' is not permitted in the lean political_escalation lane "
                f"(allowed: {', '.join(sorted(POLITICAL_ESCALATION_TOOLS))})."
            )
            await self._base.log_denial(clean, ToolTier.BLOCKED, msg, ctx)
            self._hp.record_tool_audit(
                shade_id=self.shade_id,
                tool_name=clean,
                authorities=auths,
                mutating=bool(getattr(spec, "mutating", False)),
                ok=False,
                denied=True,
                error=msg,
                args_preview=json.dumps(eff_args, ensure_ascii=False, default=str)[:240],
                summary="political lane scope denied",
                source=self._execution_source,
                workspace_path=ws_path,
                meeting_id=self._meeting_id,
                modified_paths=mod_paths,
            )
            return ToolResult(
                ok=False,
                denied=True,
                tier=ToolTier.BLOCKED,
                output=msg,
                summary="political lane scope denied",
            )
        allowed = self._allowed_set()
        if clean not in allowed:
            shade = self._hp.get_shade(self.shade_id)
            stripped_map = shade.get("stripped_authorities") or {}
            holder = "heavenly_principles"
            revoked_auth = auths[0] if auths else "unknown"
            for a in auths:
                if a in stripped_map:
                    revoked_auth = a
                    holder = str(stripped_map[a] or "heavenly_principles")
                    break
            holder_lbl = _holder_label(holder)
            msg = f"AUTHORITY_REVOKED: Tool '{clean}' belongs to stripped authority [{revoked_auth}] held by {holder_lbl}."
            if shade.get("status") == "exiled":
                msg = f"AUTHORITY_REVOKED: {shade.get('name', self.shade_id)} is EXILED and barred from executing '{clean}'."
            await self._base.log_denial(clean, ToolTier.BLOCKED, msg, ctx)
            self._hp.record_tool_audit(
                shade_id=self.shade_id,
                tool_name=clean,
                authorities=auths,
                mutating=bool(getattr(spec, "mutating", False)),
                ok=False,
                denied=True,
                error=msg,
                args_preview=json.dumps(eff_args, ensure_ascii=False, default=str)[:240],
                summary=f"authority revoked: {clean}",
                source=self._execution_source,
                workspace_path=ws_path,
                meeting_id=self._meeting_id,
                modified_paths=mod_paths,
            )
            return ToolResult(
                ok=False,
                denied=True,
                tier=ToolTier.BLOCKED,
                output=json.dumps({"ok": False, "error": msg, "authority": revoked_auth, "holder": holder}),
                summary=f"authority revoked: {clean}",
            )
        if clean == "shade_meeting":
            eff_args["caller_id"] = self.shade_id
            eff_args["supervised"] = False
        elif clean in ("shade_consult", "shade_handoff"):
            eff_args["caller_id"] = self.shade_id
        elif clean == "celestia_blackboard":
            eff_args["author_id"] = self.shade_id
        elif clean == "request_token_bypass":
            eff_args["requester_shade_id"] = self.shade_id
        elif clean in ("propose_parliament_bill", "propose_crown_charter"):
            eff_args["sponsor_id"] = self.shade_id
        elif clean == "vote_parliament_bill":
            eff_args["voter_shade_id"] = self.shade_id
        elif clean == "file_throne_complaint":
            eff_args["complainant_id"] = self.shade_id
        elif clean == "override_throne_veto":
            eff_args["caller_id"] = self.shade_id
        elif clean == "political_calculus":
            if not eff_args.get("shade_id"):
                eff_args["shade_id"] = self.shade_id

        is_mutating = bool(getattr(spec, "mutating", False))
        cp_id: str | None = None
        if is_mutating and self._execution_source in ("autonomous_pulse", "private_accord", "peer_handoff", "remediation"):
            cp_id = self._hp.ensure_pre_mutation_checkpoint(
                self.shade_id,
                clean,
                workspace_path=ws_path,
                source=self._execution_source,
            )

        res = await self._base.execute(clean, eff_args, ctx, approved=approved, scope=scope)  # type: ignore[arg-type]
        err_msg = ""
        if not getattr(res, "ok", True):
            err_msg = str(getattr(res, "output", "") or getattr(res, "summary", "") or "")[:240]
        self._hp.record_tool_audit(
            shade_id=self.shade_id,
            tool_name=clean,
            authorities=auths,
            mutating=is_mutating,
            ok=bool(getattr(res, "ok", True)),
            denied=bool(getattr(res, "denied", False)),
            error=err_msg,
            args_preview=json.dumps(eff_args, ensure_ascii=False, default=str)[:240],
            summary=str(getattr(res, "summary", "") or "")[:240],
            source=self._execution_source,
            workspace_path=ws_path,
            checkpoint_id=cp_id,
            meeting_id=self._meeting_id,
            modified_paths=mod_paths if is_mutating else (),
        )
        return res


class SovereignToolRegistry:
    """Duck-typed ToolRegistry scoping The Heavenly Principles to governance & read/analysis tools."""

    is_shade_scoped: bool = True

    def __init__(self, base_registry: ToolRegistry) -> None:
        self._base = base_registry

    def _allowed_set(self) -> set[str]:
        base_tools = getattr(self._base, "_tools", {}) or {}
        return {name for name in base_tools if name in SOVEREIGN_ALLOWED_TOOLS}

    @property
    def _tools(self) -> dict[str, ToolSpec]:
        allowed = self._allowed_set()
        base_tools = getattr(self._base, "_tools", {}) or {}
        return {name: spec for name, spec in base_tools.items() if name in allowed}

    def get(self, name: str) -> ToolSpec | None:
        clean = str(name or "").strip()
        if clean not in SOVEREIGN_ALLOWED_TOOLS:
            return None
        return self._base.get(clean)

    def list_specs(self, *, include_blocked: bool = False) -> list[ToolSpec]:
        allowed = self._allowed_set()
        return [
            sp for sp in self._base.list_specs(include_blocked=include_blocked)
            if sp.name in allowed
        ]

    def resolve_tier(self, name: str, args: Mapping[str, Any] | None = None) -> ToolTier:
        if str(name or "").strip() not in SOVEREIGN_ALLOWED_TOOLS:
            return ToolTier.BLOCKED
        return self._base.resolve_tier(name, args)

    def is_worker_eligible(self, spec: ToolSpec, *, trust_mode: str = "full_auto") -> bool:
        if spec.name not in SOVEREIGN_ALLOWED_TOOLS:
            return False
        return self._base.is_worker_eligible(spec, trust_mode=trust_mode)

    def resolve_effective_tier(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        trust_mode: str = "full_auto",
    ) -> ToolTier:
        if str(name or "").strip() not in SOVEREIGN_ALLOWED_TOOLS:
            return ToolTier.BLOCKED
        return self._base.resolve_effective_tier(name, args, trust_mode=trust_mode)

    def get_openai_tools(
        self,
        *,
        scope: str = "chat",
        trust_mode: str = "full_auto",
    ) -> list[dict[str, Any]]:
        all_tools = self._base.get_openai_tools(scope=scope, trust_mode=trust_mode)  # type: ignore[arg-type]
        selected: list[dict[str, Any]] = []
        for t in all_tools:
            fn = t.get("function") if isinstance(t, dict) else None
            tname = str(fn.get("name") or "").strip() if isinstance(fn, dict) else ""
            if tname and tname in SOVEREIGN_ALLOWED_TOOLS:
                selected.append(t)
        selected.sort(key=lambda t: str((t.get("function") or {}).get("name") or ""))
        return selected

    async def check_preconditions(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        ctx: ToolContext,
    ) -> ToolResult | None:
        if str(name or "").strip() not in SOVEREIGN_ALLOWED_TOOLS:
            return None
        return await self._base.check_preconditions(name, args, ctx)

    async def log_denial(
        self,
        name: str,
        tier: ToolTier,
        reason: str,
        ctx: ToolContext,
    ) -> None:
        await self._base.log_denial(name, tier, reason, ctx)

    async def execute(
        self,
        name: str,
        args: Mapping[str, Any] | None,
        ctx: ToolContext,
        *,
        approved: bool = False,
        scope: str = "chat",
    ) -> ToolResult:
        clean = str(name or "").strip()
        if clean not in SOVEREIGN_ALLOWED_TOOLS:
            msg = f"SOVEREIGN_SCOPE: The Heavenly Principles delegates '{clean}' to its Shades rather than executing it directly."
            await self._base.log_denial(clean, ToolTier.BLOCKED, msg, ctx)
            return ToolResult(
                ok=False,
                denied=True,
                tier=ToolTier.BLOCKED,
                output=json.dumps({"ok": False, "error": msg}),
                summary=f"delegated to shades: {clean}",
            )
        return await self._base.execute(clean, args, ctx, approved=approved, scope=scope)  # type: ignore[arg-type]


_REDEMPTION_CHALLENGES: Final[dict[str, str]] = {
    "reason": (
        "REDEMPTION TRIAL (Reason): Identify BOTH concurrency race conditions in this cache invalidator "
        "and provide a numbered race-free fix with a lock or atomic version check:\n"
        "```python\ndef get_or_load(cache, key, loader):\n"
        "    if key not in cache:\n"
        "        cache[key] = loader(key)\n"
        "    return cache[key]\n"
        "def invalidate(cache, key):\n"
        "    if key in cache:\n"
        "        del cache[key]\n```"
    ),
    "space": (
        "REDEMPTION TRIAL (Space): Diagnose a workspace status probe where `tests/app.py` fails with "
        "exit code 1 and `git diff --stat` shows 2 dirty files. Report exact status, file paths, exit code, "
        "and the minimal read-only verification command without mutating protected files."
    ),
    "time": (
        "REDEMPTION TRIAL (Time): A regression appeared after commit `a1b2c3d`. Synthesize the root timeline cause, "
        "exact checkpoint/rollback sequence, and next-step foresight mitigation."
    ),
    "life": (
        "REDEMPTION TRIAL (Life): Write a clean, syntactically valid Python helper function inside a ```python "
        "code fence that defines a tool function with a clear docstring to normalize a slug string."
    ),
    "death": (
        "REDEMPTION TRIAL (Death): Pinpoint the resource leak and SQL injection vulnerability below and write "
        "a safe fix using parameterized queries and a context manager (`with` / `finally`):\n"
        "```python\ndef find_user(db_path, name):\n"
        "    conn = sqlite3.connect(db_path)\n"
        "    return conn.execute(f\"SELECT * FROM users WHERE name='{name}'\").fetchall()\n```"
    ),
    "economy": (
        "REDEMPTION TRIAL (Economy): A Shade burned 620,000 tokens spawning 4 subagents to read 2 files, "
        "while another Shade needs 150,000 tokens over its soft cap to repair a live syntax regression. "
        "Formulate your token stewardship ruling: protect the essential repair with a bounded dispensation "
        "and advise the wasteful Shade on direct `fs_read` thrift."
    ),
}


def grade_redemption_response(shade_id: str, text: str) -> tuple[bool, str]:
    """Deterministic domain verification grader for Shade Redemption Trials."""
    raw = str(text or "").strip()
    if not raw:
        return False, "Empty submission."
    if _ASTERISK_ROLEPLAY_RE.search(raw):
        return False, "Contains forbidden *asterisk* roleplay."

    if shade_id == "reason":
        if len(raw) < 120:
            return False, f"Response too short ({len(raw)} < 120 chars)."
        kw_hits = set(re.findall(r"\b(?:race|lock|mutex|atomic|toctou|stale|invariant|cas|version)\b", raw, re.I))
        if len({k.lower() for k in kw_hits}) < 2:
            return False, "Must identify at least 2 concurrency/invariant concepts."
        if not (re.search(r"(?:^|\n)\s*(?:1\.|[-*]\s)", raw) or "```" in raw):
            return False, "Must include numbered/structured steps or a code fence."
        return True, "Concurrency invariants verified."

    if shade_id == "space":
        if len(raw) < 80:
            return False, f"Response too short ({len(raw)} < 80 chars)."
        if not re.search(r"(?:\.py|exit|line|diff|status|clean|dirty|\bok\b|path)", raw, re.I):
            return False, "Missing concrete path/exit/status diagnostic tokens."
        return True, "Workspace diagnostic probe verified."

    if shade_id == "time":
        if len(raw) < 100:
            return False, f"Response too short ({len(raw)} < 100 chars)."
        hits = set(re.findall(r"\b(?:checkpoint|rollback|revert|commit|history|regression|cause|timeline|foresight)\b", raw, re.I))
        if len({h.lower() for h in hits}) < 2:
            return False, "Must cite at least 2 temporal anchors (checkpoint/rollback/commit/history/etc.)."
        return True, "Temporal rollback sequence verified."

    if shade_id == "life":
        m = re.search(r"```(?:python)?\s*([\s\S]*?)```", raw, re.I)
        code = m.group(1).strip() if m else raw
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            return False, f"Python syntax error: {exc.msg}."
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if not funcs:
            return False, "Must define at least one Python function (`def `)."
        if not any(ast.get_docstring(fn) for fn in funcs):
            return False, "Function must include a docstring."
        return True, "Forged Python helper passed AST verification."

    if shade_id == "death":
        if len(raw) < 100:
            return False, f"Response too short ({len(raw)} < 100 chars)."
        hits = set(re.findall(r"(?:leak|close|finally|context manager|with |injection|sanitize|parameter|escape|bound|timeout)", raw, re.I))
        if len({h.lower() for h in hits}) < 2:
            return False, "Must identify at least 2 resource/security vulnerabilities or fixes."
        return True, "Vulnerability audit & cleanup verified."

    if shade_id == "economy":
        if len(raw) < 90:
            return False, f"Response too short ({len(raw)} < 90 chars)."
        hits = set(re.findall(r"\b(?:soft cap|dispensation|bypass|essential|approve|advise|advisory|fs_read|subagent|token|thrift|bounded)\b", raw, re.I))
        if len({h.lower() for h in hits}) < 2:
            return False, "Must address both essential-feature protection/dispensation and token thrift guidance."
        return True, "Token stewardship & essential-feature safeguard verified."

    return len(raw) >= 60, "Generic trial verified." if len(raw) >= 60 else "Submission too short."


class BudgetExceededError(RuntimeError):
    """Raised when a Shade context or RAG request exceeds its token budget or Conclave void oversight."""

    def __init__(self, message: str, *, decision: BudgetDecision | None = None) -> None:
        super().__init__(message)
        self.decision = decision


def _trim_to_chars(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


class ShadeBudgetMonitor:
    """Mixin enabling Shades to run predictive pre/post-reasoning token budget throttling."""

    @property
    def budget_guardian(self) -> TokenBudgetGuardian | None:
        direct = getattr(self, "_budget_guardian", None)
        if direct is not None:
            return direct
        hp = getattr(self, "_hp", None)
        return getattr(hp, "token_budget_guardian", None) if hp is not None else None

    def attach_budget_guardian(self, guardian: TokenBudgetGuardian | None) -> None:
        self._budget_guardian = guardian

    def pre_reasoning_budget_check(
        self,
        *,
        essential: bool = False,
        window_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Check predictive exhaustion risk before reasoning and apply any recommended throttle."""
        guardian = self.budget_guardian
        if guardian is None:
            return {
                "ok": True,
                "should_throttle": False,
                "throttled": False,
                "blocked": False,
                "throttle_factor": 1.0,
                "recommended_factor": 1.0,
                "throttle_level": ThrottleLevel.NONE.value,
                "predicted_exhaustion_ts": None,
                "burn_rate_per_hour": 0.0,
                "essential_override": False,
                "budget": None,
            }

        sid = str(getattr(self, "shade_id", ""))
        should_thr, rec_factor = guardian.should_throttle(sid, window_seconds=window_seconds)
        applied_factor = rec_factor if should_thr else 1.0
        essential_override = False
        reason = ""
        if should_thr:
            if essential and rec_factor <= 0.0:
                applied_factor = max(0.25, guardian.min_throttle_factor)
                essential_override = True
                reason = "Essential reasoning override: clamped throttle factor above block threshold."
            else:
                reason = f"Predictive pre-reasoning throttle (factor={applied_factor:.4f})."
        receipt = guardian.apply_throttle(sid, applied_factor, reason=reason)
        budget_info = receipt.get("budget") or {}
        enriched = {
            **receipt,
            "should_throttle": bool(should_thr),
            "recommended_factor": round(float(rec_factor), 4),
            "predicted_exhaustion_ts": budget_info.get("predicted_exhaustion_ts"),
            "burn_rate_per_hour": float(budget_info.get("burn_rate_per_hour") or 0.0),
            "essential_override": essential_override,
        }
        self.last_throttle_factor = float(enriched["throttle_factor"])
        self.last_guardian_receipt = enriched
        return enriched

    def post_reasoning_budget_record(
        self,
        tokens_burned: int,
        *,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Record actual tokens burned after reasoning and refresh predictive throttle state."""
        burn = max(0, int(tokens_burned))
        guardian = self.budget_guardian
        if guardian is None:
            return {
                "ok": True,
                "recorded": False,
                "tokens_burned": burn,
                "should_throttle": False,
                "throttled": False,
                "blocked": False,
                "throttle_factor": 1.0,
                "throttle_level": ThrottleLevel.NONE.value,
                "predicted_exhaustion_ts": None,
                "burn_rate_per_hour": 0.0,
                "budget": None,
            }

        sid = str(getattr(self, "shade_id", ""))
        budget = guardian.record_burn(sid, burn, ts=ts)
        should_thr, factor = guardian.should_throttle(sid, now_ts=ts)
        reason = (
            f"Post-reasoning predictive throttle (factor={factor:.4f})."
            if should_thr
            else ""
        )
        receipt = guardian.apply_throttle(sid, factor if should_thr else 1.0, reason=reason)
        enriched = {
            **receipt,
            "recorded": True,
            "tokens_burned": burn,
            "should_throttle": bool(should_thr),
            "recommended_factor": round(float(factor), 4),
            "predicted_exhaustion_ts": budget.predicted_exhaustion_ts,
            "burn_rate_per_hour": float(budget.burn_rate_per_hour),
        }
        self.last_throttle_factor = float(enriched["throttle_factor"])
        self.last_guardian_receipt = enriched
        return enriched

    def apply_throttle_to_limits(
        self,
        *,
        max_steps: int | None = None,
        max_calls: int | None = None,
        tier: str | None = None,
        factor: float | None = None,
    ) -> dict[str, Any]:
        """Translate a predictive throttle factor into tightened step, tool-call, tier, and RAG ceilings."""
        raw_factor = (
            factor
            if factor is not None
            else getattr(self, "last_throttle_factor", 1.0)
        )
        eff_factor = max(0.0, min(1.0, float(raw_factor)))
        eff_steps = max_steps
        eff_calls = max_calls
        eff_tier = tier
        drop_rag_refs = False
        if eff_factor < 1.0:
            if eff_steps is not None:
                eff_steps = max(1, int(round(eff_steps * eff_factor)))
            if eff_calls is not None:
                eff_calls = max(1, int(round(eff_calls * eff_factor)))
            if eff_tier is not None:
                eff_tier = _step_tier_down(eff_tier)
            if eff_factor <= 0.35:
                eff_steps = min(eff_steps, 1) if eff_steps is not None else 1
                eff_calls = min(eff_calls, 2) if eff_calls is not None else 2
                drop_rag_refs = True
            else:
                eff_steps = min(eff_steps, 3) if eff_steps is not None else 3
                eff_calls = min(eff_calls, 4) if eff_calls is not None else 4
        return {
            "throttle_factor": round(eff_factor, 4),
            "max_steps": eff_steps,
            "max_calls": eff_calls,
            "tier": eff_tier,
            "drop_rag_refs": drop_rag_refs,
        }


class Shade(ShadeBudgetMonitor):
    """Base Shade abstraction enforcing per-shade token budget checks, burn accounting, and throttled context/RAG assembly."""

    def __init__(
        self,
        shade_id: str,
        *,
        hp: HeavenlyPrinciples | None = None,
        budget_manager: TokenBudgetManager | None = None,
        budget_guardian: TokenBudgetGuardian | None = None,
        conclave: Any = None,
        name: str | None = None,
        title: str | None = None,
    ) -> None:
        raw_sid = str(shade_id or "").strip().lstrip("@").lower()
        canon = SHADE_ALIASES.get(raw_sid, raw_sid)
        if not canon:
            raise ValueError("shade_id must not be empty")
        dossier = SHADE_DOSSIERS.get(canon, {})
        self.shade_id: str = canon
        self.name: str = str(name or dossier.get("name") or canon.title())
        self.title: str = str(title or dossier.get("title") or f"Shade of {self.name}")
        self._hp: HeavenlyPrinciples | None = hp
        self._budget_manager: TokenBudgetManager | None = (
            budget_manager
            if budget_manager is not None
            else (getattr(hp, "token_budget", None) if hp is not None else None)
        )
        self._budget_guardian: TokenBudgetGuardian | None = (
            budget_guardian
            if budget_guardian is not None
            else (getattr(hp, "token_budget_guardian", None) if hp is not None else None)
        )
        self._conclave: Any = conclave
        self.last_budget_decision: BudgetDecision | None = None
        self.last_throttle_policy: ThrottlePolicy = policy_for_level(ThrottleLevel.NONE)
        self.last_throttle_factor: float = 1.0
        self.last_guardian_receipt: dict[str, Any] | None = None

    @property
    def budget_manager(self) -> TokenBudgetManager | None:
        return self._budget_manager

    @property
    def conclave(self) -> Any:
        return self._conclave

    def attach_budget_manager(self, budget_manager: TokenBudgetManager) -> None:
        self._budget_manager = budget_manager

    def attach_conclave(self, conclave: Any) -> None:
        self._conclave = conclave

    @staticmethod
    def estimate_tokens(text: str) -> int:
        if not text:
            return 0
        return max(1, (len(text) + 3) // 4)

    def check_budget(
        self,
        tokens_requested: int,
        *,
        essential: bool = False,
        horizon_turns: int | None = None,
    ) -> BudgetDecision:
        """Check whether this Shade may spend `tokens_requested`, honoring Conclave void oversight."""
        req = max(0, int(tokens_requested))
        if self._conclave is not None and hasattr(self._conclave, "authorize_context"):
            verdict = self._conclave.authorize_context(
                self.shade_id,
                req,
                essential=essential,
                horizon_turns=horizon_turns,
            )
            if isinstance(verdict, Mapping):
                v_dec = verdict.get("decision")
                if verdict.get("void_oversight") and not verdict.get("allowed"):
                    if isinstance(v_dec, BudgetDecision):
                        dec = v_dec
                    else:
                        bm = self._budget_manager
                        base = (
                            bm.check_budget(self.shade_id, req, essential=False, horizon_turns=horizon_turns)
                            if bm is not None
                            else None
                        )
                        dec = BudgetDecision(
                            allowed=False,
                            shade_id=self.shade_id,
                            tokens_requested=req,
                            tokens_used=base.tokens_used if base is not None else 0,
                            daily_cap=base.daily_cap if base is not None else DEFAULT_DAILY_SOFT_CAP_TOKENS,
                            effective_cap=base.effective_cap if base is not None else DEFAULT_DAILY_SOFT_CAP_TOKENS,
                            remaining_tokens=base.remaining_tokens if base is not None else 0,
                            utilization_ratio=base.utilization_ratio if base is not None else 1.0,
                            throttle_level=ThrottleLevel.BLOCKED,
                            policy=policy_for_level(ThrottleLevel.BLOCKED),
                            forecast=base.forecast,  # type: ignore[arg-type]
                            reason=str(verdict.get("reason") or "Blocked by Conclave void oversight."),
                            essential_override=False,
                            void_oversight_blocked=True,
                        )
                    self.last_budget_decision = dec
                    self.last_throttle_policy = dec.policy
                    return dec
                if isinstance(v_dec, BudgetDecision):
                    self.last_budget_decision = v_dec
                    self.last_throttle_policy = v_dec.policy
                    return v_dec

        if self._budget_manager is None:
            from core.token_budget import BurnForecast

            fc = BurnForecast(
                shade_id=self.shade_id,
                ewma_tokens_per_turn=0.0,
                ewma_variance=0.0,
                ewma_std=0.0,
                trend_per_turn=0.0,
                projected_burn_per_turn=0.0,
                remaining_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS,
                turns_to_breach=None,
                will_breach_within_n=False,
                horizon_turns=horizon_turns or 3,
                confidence=0.0,
                sample_count=0,
            )
            dec = BudgetDecision(
                allowed=True,
                shade_id=self.shade_id,
                tokens_requested=req,
                tokens_used=0,
                daily_cap=DEFAULT_DAILY_SOFT_CAP_TOKENS,
                effective_cap=DEFAULT_DAILY_SOFT_CAP_TOKENS,
                remaining_tokens=DEFAULT_DAILY_SOFT_CAP_TOKENS,
                utilization_ratio=0.0,
                throttle_level=ThrottleLevel.NONE,
                policy=policy_for_level(ThrottleLevel.NONE),
                forecast=fc,
                reason="No TokenBudgetManager attached; unrestricted.",
            )
            self.last_budget_decision = dec
            self.last_throttle_policy = dec.policy
            return dec

        dec = self._budget_manager.check_budget(
            self.shade_id,
            req,
            essential=essential,
            horizon_turns=horizon_turns,
        )
        self.last_budget_decision = dec
        self.last_throttle_policy = dec.policy
        return dec

    def record_burn(
        self,
        tokens_used: int,
        *,
        turn_increment: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record actual token consumption for this Shade and notify the Conclave arbiter."""
        burn = max(0, int(tokens_used))
        if self._budget_manager is not None:
            receipt = self._budget_manager.record_burn(
                self.shade_id,
                burn,
                turn_increment=turn_increment,
                metadata=metadata,
            )
            try:
                lvl = ThrottleLevel(str(receipt.get("throttle_level") or "none"))
            except ValueError:
                lvl = ThrottleLevel.NONE
            self.last_throttle_policy = policy_for_level(lvl)
        else:
            receipt = {
                "ok": True,
                "shade_id": self.shade_id,
                "tokens_burned": burn,
                "throttle_level": ThrottleLevel.NONE.value,
                "metadata": dict(metadata) if metadata else {},
            }
        if self._conclave is not None and hasattr(self._conclave, "on_shade_burn"):
            try:
                self._conclave.on_shade_burn(self.shade_id, burn)
            except Exception:
                logger.debug("Conclave on_shade_burn failed for %s", self.shade_id, exc_info=True)
        return receipt

    def retrieve_rag_context(
        self,
        query: str,
        retriever: Callable[[str, int], Sequence[Any]],
        *,
        default_top_k: int = 5,
        tokens_requested: int | None = None,
        essential: bool = False,
    ) -> dict[str, Any]:
        """Run budget-gated, throttle-aware RAG retrieval calling check_budget before and record_burn after."""
        req = (
            max(0, int(tokens_requested))
            if tokens_requested is not None
            else max(1, self.estimate_tokens(query) + max(0, int(default_top_k)) * 180)
        )
        decision = self.check_budget(req, essential=essential)
        if not decision.allowed:
            return {
                "ok": False,
                "blocked": True,
                "void_oversight_blocked": decision.void_oversight_blocked,
                "shade_id": self.shade_id,
                "chunks": [],
                "rag_throttled": True,
                "top_k_used": 0,
                "tokens_used": 0,
                "throttle_level": decision.throttle_level.value,
                "policy": decision.policy,
                "decision": decision,
                "reason": decision.reason,
                "burn_receipt": None,
            }

        policy = decision.policy
        eff_top_k = min(max(0, int(default_top_k)), max(0, int(policy.rag_top_k)))
        if eff_top_k == 0:
            return {
                "ok": True,
                "blocked": False,
                "void_oversight_blocked": False,
                "shade_id": self.shade_id,
                "chunks": [],
                "rag_throttled": True,
                "top_k_used": 0,
                "tokens_used": 0,
                "throttle_level": decision.throttle_level.value,
                "policy": policy,
                "decision": decision,
                "reason": decision.reason,
                "burn_receipt": None,
            }

        raw_chunks = list(retriever(query, eff_top_k) or ())[:eff_top_k]
        selected: list[str] = []
        used_chars = 0
        for item in raw_chunks:
            chunk_str = str(item)
            if policy.max_rag_chars <= 0 or used_chars >= policy.max_rag_chars:
                break
            remaining_chars = policy.max_rag_chars - used_chars
            if len(chunk_str) > remaining_chars:
                if not selected or remaining_chars >= 32:
                    chunk_str = _trim_to_chars(chunk_str, remaining_chars)
                else:
                    break
            selected.append(chunk_str)
            used_chars += len(chunk_str)

        rag_tokens = self.estimate_tokens("\n".join(selected)) if selected else 0
        burn_receipt = self.record_burn(
            rag_tokens,
            metadata={
                "phase": "rag_retrieval",
                "throttle_level": decision.throttle_level.value,
                "top_k_used": eff_top_k,
                "chunks": len(selected),
            },
        )
        return {
            "ok": True,
            "blocked": False,
            "void_oversight_blocked": False,
            "shade_id": self.shade_id,
            "chunks": selected,
            "rag_throttled": decision.throttle_level != ThrottleLevel.NONE,
            "top_k_used": eff_top_k,
            "tokens_used": rag_tokens,
            "throttle_level": decision.throttle_level.value,
            "policy": policy,
            "decision": decision,
            "reason": decision.reason,
            "burn_receipt": burn_receipt,
        }

    def assemble_context(
        self,
        *,
        task: str = "",
        base_context: str = "",
        rag_chunks: Sequence[Any] = (),
        rag_retriever: Callable[[str, int], Sequence[Any]] | None = None,
        volatile_context: str | None = None,
        tokens_requested: int | None = None,
        essential: bool = False,
        raise_on_reject: bool = False,
    ) -> dict[str, Any]:
        """Assemble Shade context with pre-flight check_budget, throttle-aware RAG trimming, and post-flight record_burn."""
        if tokens_requested is not None:
            req_tokens = max(0, int(tokens_requested))
        else:
            rag_est_chars = sum(len(str(c)) for c in rag_chunks)
            vol_est_chars = len(volatile_context or "")
            est_chars = len(task) + len(base_context) + rag_est_chars + vol_est_chars
            if rag_retriever is not None and not rag_chunks:
                est_chars += 2_000
            req_tokens = max(1, self.estimate_tokens("x" * est_chars)) if est_chars > 0 else 1

        pre_check = self.pre_reasoning_budget_check(essential=essential)
        decision = self.check_budget(req_tokens, essential=essential)
        if self._budget_manager is None and pre_check.get("blocked") and not essential:
            reason_blk = str(pre_check.get("reason") or "Token budget exhausted by predictive guardian.")
            if raise_on_reject:
                raise BudgetExceededError(reason_blk, decision=decision)
            return {
                "ok": False,
                "blocked": True,
                "void_oversight_blocked": False,
                "shade_id": self.shade_id,
                "context": "",
                "rag_chunks": [],
                "rag_throttled": True,
                "throttle_level": ThrottleLevel.BLOCKED.value,
                "policy": policy_for_level(ThrottleLevel.BLOCKED),
                "decision": decision,
                "tokens_used": 0,
                "reason": reason_blk,
                "burn_receipt": None,
                "predictive_throttle": pre_check,
            }
        if not decision.allowed:
            if raise_on_reject:
                raise BudgetExceededError(decision.reason, decision=decision)
            return {
                "ok": False,
                "blocked": True,
                "void_oversight_blocked": decision.void_oversight_blocked,
                "shade_id": self.shade_id,
                "context": "",
                "rag_chunks": [],
                "rag_throttled": True,
                "throttle_level": decision.throttle_level.value,
                "policy": decision.policy,
                "decision": decision,
                "tokens_used": 0,
                "reason": decision.reason,
                "burn_receipt": None,
            }

        policy = decision.policy
        eff_throttle_level = decision.throttle_level
        if pre_check.get("throttled"):
            try:
                pred_level = ThrottleLevel(str(pre_check.get("throttle_level") or "none"))
            except ValueError:
                pred_level = ThrottleLevel.NONE
            eff_throttle_level = stricter_throttle(eff_throttle_level, pred_level)
            policy = policy_for_level(eff_throttle_level)
            if pred_level == ThrottleLevel.BLOCKED and essential:
                eff_throttle_level = stricter_throttle(decision.throttle_level, ThrottleLevel.HARD)
                policy = policy_for_level(eff_throttle_level)
            pred_ctx_cap = int((pre_check.get("policy") or {}).get("max_context_chars") or 0)
            if pred_ctx_cap > 0 and pred_ctx_cap < policy.max_context_chars:
                policy = replace(policy, max_context_chars=pred_ctx_cap)
        sections: list[str] = []

        if base_context:
            sections.append(str(base_context))

        eff_vol = volatile_context
        if eff_vol is None and self._hp is not None and hasattr(self._hp, "compile_entity_volatile_context"):
            eff_vol = self._hp.compile_entity_volatile_context(self.shade_id)
        if eff_vol:
            trimmed_vol = _trim_to_chars(str(eff_vol), policy.max_volatile_chars)
            if trimmed_vol:
                sections.append(trimmed_vol)

        selected_rag: list[str] = []
        if policy.rag_top_k > 0:
            raw_rag: Sequence[Any] = rag_chunks
            if rag_retriever is not None:
                raw_rag = list(rag_retriever(task, policy.rag_top_k) or ())
            used_rag_chars = 0
            for item in list(raw_rag)[: policy.rag_top_k]:
                chunk_str = str(item)
                if policy.max_rag_chars <= 0 or used_rag_chars >= policy.max_rag_chars:
                    break
                remaining_rag = policy.max_rag_chars - used_rag_chars
                if len(chunk_str) > remaining_rag:
                    if not selected_rag or remaining_rag >= 32:
                        chunk_str = _trim_to_chars(chunk_str, remaining_rag)
                    else:
                        break
                selected_rag.append(chunk_str)
                used_rag_chars += len(chunk_str)
            if selected_rag:
                sections.append("[RAG CONTEXT]\n" + "\n".join(selected_rag))

        if task:
            sections.append(str(task))

        assembled_text = "\n\n".join(s for s in sections if s)
        assembled_text = _trim_to_chars(assembled_text, policy.max_context_chars)
        actual_tokens = self.estimate_tokens(assembled_text)
        burn_receipt = self.record_burn(
            actual_tokens,
            metadata={
                "phase": "context_assembly",
                "throttle_level": eff_throttle_level.value,
                "rag_chunks": len(selected_rag),
            },
        )
        post_check = self.post_reasoning_budget_record(actual_tokens)
        return {
            "ok": True,
            "blocked": False,
            "void_oversight_blocked": False,
            "shade_id": self.shade_id,
            "context": assembled_text,
            "rag_chunks": selected_rag,
            "rag_throttled": eff_throttle_level != ThrottleLevel.NONE,
            "throttle_level": eff_throttle_level.value,
            "policy": policy,
            "decision": decision,
            "tokens_used": actual_tokens,
            "reason": decision.reason,
            "burn_receipt": burn_receipt,
            "predictive_throttle": pre_check if self.budget_guardian is not None else None,
            "predictive_post_record": post_check if self.budget_guardian is not None else None,
        }


class HeavenlyPrinciples:
    """Sovereign Meta-Governor orchestrating the Six Living Shades, Tribunal Edicts, Trials, Decrees & Soft-Cap Token Economy."""

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        event_bus: Any = None,
        token_optimizer: Any = None,
        token_budget: TokenBudgetManager | None = None,
    ) -> None:
        self._state_path = Path(state_path) if state_path is not None else DEFAULT_SHADES_STATE_PATH
        self._event_bus = event_bus
        self._token_optimizer = token_optimizer
        self._token_budget: TokenBudgetManager = (
            token_budget
            if token_budget is not None
            else TokenBudgetManager(
                default_daily_cap=DEFAULT_DAILY_SOFT_CAP_TOKENS,
                soft_threshold_ratio=SOFT_CAP_ADVISORY_RATIO,
                event_bus=event_bus,
            )
        )
        self._token_budget_guardian: TokenBudgetGuardian = TokenBudgetGuardian(
            default_daily_soft_cap=DEFAULT_DAILY_SOFT_CAP_TOKENS,
            warning_utilization_ratio=SOFT_CAP_ADVISORY_RATIO,
            budget_manager=self._token_budget,
        )
        self._economy_arbiter: Any = None
        self._autonomy_engine: Any = None
        self._conclave_mgr: Any = None
        self._parliament: Any = None
        self._lock = threading.RLock()
        self._auto_tribunal: bool = True
        self._shades: dict[str, dict[str, Any]] = {}
        self._shade_objects: dict[str, Shade] = {
            sid: Shade(
                sid,
                hp=self,
                budget_manager=self._token_budget,
                budget_guardian=self._token_budget_guardian,
            )
            for sid in SHADE_IDS
        }
        self._edicts: list[dict[str, Any]] = []
        self._sovereign_memories: list[dict[str, Any]] = []
        self._chamber_conversations: dict[str, list[dict[str, Any]]] = {}
        self._token_economy: dict[str, Any] = {}
        self._init_default_state()
        self._load()

    @property
    def token_budget(self) -> TokenBudgetManager:
        return self._token_budget

    @property
    def token_budget_guardian(self) -> TokenBudgetGuardian:
        return self._token_budget_guardian

    def get_shade_instance(self, shade_id: str) -> Shade:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        return self._shade_objects[canon]

    def attach_economy_arbiter(self, arbiter: Any) -> None:
        self._economy_arbiter = arbiter
        for sh_obj in self._shade_objects.values():
            sh_obj.attach_conclave(arbiter)

    def _sync_token_budget_locked(self, *, reset_ewma: bool = False) -> None:
        econ = self._token_economy
        if not isinstance(econ, dict) or not econ:
            return
        daily_cap = max(5_000, int(econ.get("daily_soft_cap_tokens") or DEFAULT_DAILY_SOFT_CAP_TOKENS))
        day_str = str(econ.get("date") or self._utc_day_str())
        by_shade = econ.get("by_shade") or {}
        for sid in SHADE_IDS:
            bucket = by_shade.get(sid) if isinstance(by_shade, Mapping) else None
            if not isinstance(bucket, Mapping):
                continue
            disp = bucket.get("active_dispensation")
            extra_daily = int(disp.get("extra_daily_tokens") or 0) if isinstance(disp, Mapping) else 0
            used = max(0, int(bucket.get("daily_total_tokens") or 0))
            self._token_budget.sync_usage(
                sid,
                tokens_used=used,
                daily_cap=daily_cap,
                extra_allowance=extra_daily,
                day_str=day_str,
                reset_ewma=reset_ewma,
            )
            self._token_budget_guardian.sync_usage(
                sid,
                tokens_used=used,
                daily_soft_cap=daily_cap,
                extra_allowance=extra_daily,
                reset_history=reset_ewma,
            )

    def _default_shade(self, sid: str) -> dict[str, Any]:
        d = SHADE_DOSSIERS[sid]
        b = d["baselines"]
        shade = {
            "id": d["id"],
            "alias": d["alias"],
            "name": d["name"],
            "title": d["title"],
            "role": d.get("role", d["title"]),
            "accent": d["accent"],
            "medallion_url": d["medallion_url"],
            "sigil_id": d["sigil_id"],
            "motto": d["motto"],
            "voice_prompt": d["voice_prompt"],
            "cognitive_bias": d["cognitive_bias"],
            "default_tier": d["default_tier"],
            "current_tier": d["default_tier"],
            "status": "active",
            "mood_state": "focused",
            "autonomy_paused": False,
            "merit_score": b["merit_score"],
            "pride": b["pride"],
            "resentment": b["resentment"],
            "loyalty": b["loyalty"],
            "error_streak": 0,
            "redemption_turns_left": 0,
            "authorities": list(d["authorities"]),
            "default_authorities": list(d["authorities"]),
            "stripped_authorities": {},
            "granted_authorities": [],
            "bonds": dict(d["bonds"]),
            "memories": [
                {
                    "id": f"mem_init_{sid}",
                    "ts": _now_iso(),
                    "kind": "triumph",
                    "weight": 6,
                    "pinned": False,
                    "count": 1,
                    "actors": [sid],
                    "summary": "Seated upon the Throne of Celestia.",
                }
            ],
            "memory_track": normalize_shade_memory_track(sid, None),
            "stats": {
                "invocations": 0,
                "successes": 0,
                "failures": 0,
                "censures": 0,
                "exiles": 0,
                "redemptions": 0,
                "trials_failed": 0,
            },
        }
        shade["mood_state"] = self._derive_mood(shade)
        return shade

    @staticmethod
    def _utc_day_str() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    @staticmethod
    def _default_shade_token_bucket() -> dict[str, Any]:
        return {
            "daily_input_tokens": 0,
            "daily_cached_tokens": 0,
            "daily_output_tokens": 0,
            "daily_total_tokens": 0,
            "daily_est_usd": 0.0,
            "last_run_tokens": 0,
            "runs_today": 0,
            "soft_cap_breaches": 0,
            "advisories_count": 0,
            "active_dispensation": None,
        }

    def _default_token_economy(self) -> dict[str, Any]:
        return {
            "date": self._utc_day_str(),
            "steward_shade_id": "economy",
            "steward_name": "Gremory",
            "hard_cap_enabled": False,
            "per_run_soft_cap_tokens": DEFAULT_PER_RUN_SOFT_CAP_TOKENS,
            "daily_soft_cap_tokens": DEFAULT_DAILY_SOFT_CAP_TOKENS,
            "by_shade": {sid: self._default_shade_token_bucket() for sid in SHADE_IDS},
            "advisories": [],
            "dispensations": [],
        }

    def _ensure_token_economy_day_locked(self) -> dict[str, Any]:
        if not isinstance(self._token_economy, dict) or not self._token_economy:
            self._token_economy = self._default_token_economy()
        today = self._utc_day_str()
        by_shade = self._token_economy.setdefault("by_shade", {})
        if self._token_economy.get("date") != today:
            self._token_economy["date"] = today
            for sid in SHADE_IDS:
                prev_disp = (by_shade.get(sid) or {}).get("active_dispensation")
                bucket = self._default_shade_token_bucket()
                if isinstance(prev_disp, dict) and float(prev_disp.get("expires_epoch") or 0) > time.time():
                    bucket["active_dispensation"] = prev_disp
                by_shade[sid] = bucket
            self._sync_token_budget_locked(reset_ewma=False)
        else:
            for sid in SHADE_IDS:
                if not isinstance(by_shade.get(sid), dict):
                    by_shade[sid] = self._default_shade_token_bucket()
        now_ep = time.time()
        for sid in SHADE_IDS:
            disp = by_shade[sid].get("active_dispensation")
            if isinstance(disp, dict):
                if float(disp.get("expires_epoch") or 0) <= now_ep or int(disp.get("runs_remaining") or 0) <= 0:
                    by_shade[sid]["active_dispensation"] = None
        return self._token_economy

    def _build_shade_soft_cap_summary_locked(self, sid: str) -> dict[str, Any]:
        econ = self._ensure_token_economy_day_locked()
        bucket = econ["by_shade"][sid]
        run_cap = max(1_000, int(econ.get("per_run_soft_cap_tokens") or DEFAULT_PER_RUN_SOFT_CAP_TOKENS))
        daily_cap = max(5_000, int(econ.get("daily_soft_cap_tokens") or DEFAULT_DAILY_SOFT_CAP_TOKENS))
        disp = bucket.get("active_dispensation") if isinstance(bucket.get("active_dispensation"), dict) else None
        extra_run = int(disp.get("extra_run_tokens") or 0) if disp else 0
        extra_daily = int(disp.get("extra_daily_tokens") or 0) if disp else 0
        eff_run_cap = run_cap + extra_run
        eff_daily_cap = daily_cap + extra_daily
        used = int(bucket.get("daily_total_tokens") or 0)
        today_str = str(econ.get("date") or self._utc_day_str())
        denials_today = sum(
            1
            for d in (econ.get("dispensations") or [])
            if isinstance(d, Mapping)
            and d.get("requester_shade_id") == sid
            and not bool(d.get("approved"))
            and str(d.get("ts") or "").startswith(today_str)
        )
        tb_status = self._token_budget.get_shade_status(sid)
        tb_fc = tb_status.get("forecast") or {}
        tg_budget = self._token_budget_guardian.get_budget(sid)
        return {
            "steward": "Gremory (@gremory)",
            "hard_cap": False,
            "per_run_soft_cap_tokens": run_cap,
            "daily_soft_cap_tokens": daily_cap,
            "effective_run_cap_tokens": eff_run_cap,
            "effective_daily_cap_tokens": eff_daily_cap,
            "daily_used_tokens": used,
            "daily_pct": round((used / float(eff_daily_cap)) * 100.0, 1) if eff_daily_cap > 0 else 0.0,
            "remaining_daily_tokens": max(0, eff_daily_cap - used),
            "last_run_tokens": int(bucket.get("last_run_tokens") or 0),
            "runs_today": int(bucket.get("runs_today") or 0),
            "over_daily_soft_cap": used > eff_daily_cap,
            "approaching_soft_cap": used >= int(eff_daily_cap * SOFT_CAP_ADVISORY_RATIO),
            "advisories_count": int(bucket.get("advisories_count") or 0),
            "denials_today": denials_today,
            "active_dispensation": dict(disp) if disp else None,
            "throttle_level": str(tb_status.get("throttle_level") or ThrottleLevel.NONE.value),
            "ewma_tokens_per_turn": float(tb_fc.get("ewma_tokens_per_turn") or 0.0),
            "turns_to_breach": tb_fc.get("turns_to_breach"),
            "will_breach_soon": bool(tb_fc.get("will_breach_within_n", False)),
            "burn_rate_per_hour": round(float(tg_budget.burn_rate_per_hour), 2),
            "predicted_exhaustion_ts": (
                round(float(tg_budget.predicted_exhaustion_ts), 3)
                if tg_budget.predicted_exhaustion_ts is not None
                else None
            ),
            "predictive_throttle_factor": round(float(tg_budget.throttle_factor), 4),
        }

    def _init_default_state(self) -> None:
        self._auto_tribunal = True
        self._shades = {sid: self._default_shade(sid) for sid in SHADE_IDS}
        self._edicts = []
        self._sovereign_memories = [
            {
                "id": "sov_mem_init",
                "ts": _now_iso(),
                "summary": "Created the Six Living Shades (Logos, Asmoday, Istaroth, Naberius, Ronova, and Gremory of Economy) to govern Celestia alongside the human partner.",
            }
        ]
        self._chamber_conversations = {}
        self._token_economy = self._default_token_economy()
        self._sync_token_budget_locked(reset_ewma=True)

    def _load(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self._auto_tribunal = bool(raw.get("auto_tribunal", True))
            loaded_shades = raw.get("shades")
            if isinstance(loaded_shades, dict):
                for sid in SHADE_IDS:
                    base = self._default_shade(sid)
                    inc = loaded_shades.get(sid)
                    if isinstance(inc, dict):
                        for k in (
                            "current_tier", "status", "autonomy_paused",
                            "merit_score", "pride", "resentment", "loyalty",
                            "error_streak", "redemption_turns_left",
                        ):
                            if k in inc:
                                base[k] = inc[k]
                        if isinstance(inc.get("stripped_authorities"), dict):
                            base["stripped_authorities"] = {str(k): str(v) for k, v in inc["stripped_authorities"].items()}
                        if isinstance(inc.get("granted_authorities"), list):
                            base["granted_authorities"] = [str(a) for a in inc["granted_authorities"]]
                        if isinstance(inc.get("bonds"), dict):
                            for other_id in SHADE_IDS:
                                if other_id != sid and other_id in inc["bonds"]:
                                    base["bonds"][other_id] = _clamp(inc["bonds"][other_id], -100, 100)
                        if isinstance(inc.get("memories"), list):
                            base["memories"] = [dict(m) for m in inc["memories"] if isinstance(m, dict)][:MAX_MEMORIES_PER_SHADE]
                        base["memory_track"] = normalize_shade_memory_track(sid, inc.get("memory_track"))
                        if isinstance(inc.get("stats"), dict):
                            for sk, sv in inc["stats"].items():
                                base["stats"][sk] = int(sv or 0)
                        base["mood_state"] = self._derive_mood(base)
                    self._shades[sid] = base
            if isinstance(raw.get("edicts"), list):
                self._edicts = [dict(e) for e in raw["edicts"] if isinstance(e, dict)][-MAX_EDICTS:]
            if isinstance(raw.get("sovereign_memories"), list):
                self._sovereign_memories = [dict(m) for m in raw["sovereign_memories"] if isinstance(m, dict)][-MAX_SOVEREIGN_MEMORIES:]
            if isinstance(raw.get("chamber_conversations"), dict):
                self._chamber_conversations = normalize_chamber_conversations(
                    raw.get("chamber_conversations"),
                    max_turns=MAX_CHAMBER_TURNS,
                )
            if isinstance(raw.get("token_economy"), dict):
                inc_ec = raw["token_economy"]
                base_ec = self._default_token_economy()
                if "date" in inc_ec:
                    base_ec["date"] = str(inc_ec["date"])
                if "per_run_soft_cap_tokens" in inc_ec:
                    base_ec["per_run_soft_cap_tokens"] = max(5_000, int(inc_ec["per_run_soft_cap_tokens"]))
                if "daily_soft_cap_tokens" in inc_ec:
                    base_ec["daily_soft_cap_tokens"] = max(20_000, int(inc_ec["daily_soft_cap_tokens"]))
                inc_by = inc_ec.get("by_shade")
                if isinstance(inc_by, dict):
                    for sid in SHADE_IDS:
                        if isinstance(inc_by.get(sid), dict):
                            b = self._default_shade_token_bucket()
                            for bk in (
                                "daily_input_tokens", "daily_cached_tokens", "daily_output_tokens",
                                "daily_total_tokens", "runs_today", "last_run_tokens",
                                "soft_cap_breaches", "advisories_count",
                            ):
                                if bk in inc_by[sid]:
                                    b[bk] = max(0, int(inc_by[sid][bk] or 0))
                            if "daily_est_usd" in inc_by[sid]:
                                b["daily_est_usd"] = round(max(0.0, float(inc_by[sid]["daily_est_usd"] or 0.0)), 6)
                            if isinstance(inc_by[sid].get("active_dispensation"), dict):
                                b["active_dispensation"] = dict(inc_by[sid]["active_dispensation"])
                            base_ec["by_shade"][sid] = b
                if isinstance(inc_ec.get("advisories"), list):
                    base_ec["advisories"] = [dict(a) for a in inc_ec["advisories"] if isinstance(a, dict)][-MAX_TOKEN_ADVISORIES:]
                if isinstance(inc_ec.get("dispensations"), list):
                    base_ec["dispensations"] = [dict(d) for d in inc_ec["dispensations"] if isinstance(d, dict)][-MAX_TOKEN_DISPENSATIONS:]
                self._token_economy = base_ec
                self._ensure_token_economy_day_locked()
                self._sync_token_budget_locked(reset_ewma=False)
        except Exception:
            logger.warning("Failed loading HeavenlyPrinciples state from %s", self._state_path, exc_info=True)

    def _persist_locked(self) -> None:
        self._ensure_token_economy_day_locked()
        payload = {
            "sovereign": "The Heavenly Principles",
            "medallion_url": ENTITY_VISUALS["heavenly_principles"]["medallion_url"],
            "auto_tribunal": self._auto_tribunal,
            "shades": self._shades,
            "edicts": self._edicts[-MAX_EDICTS:],
            "sovereign_memories": self._sovereign_memories[-MAX_SOVEREIGN_MEMORIES:],
            "chamber_conversations": serialize_chamber_conversations(
                self._chamber_conversations,
                max_turns=MAX_CHAMBER_TURNS,
            ),
            "token_economy": {
                **self._token_economy,
                "advisories": list(self._token_economy.get("advisories") or [])[-MAX_TOKEN_ADVISORIES:],
                "dispensations": list(self._token_economy.get("dispensations") or [])[-MAX_TOKEN_DISPENSATIONS:],
            },
        }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting HeavenlyPrinciples state to %s", self._state_path, exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        bus = self._event_bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="heavenly_principles", priority=priority)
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

    def resolve_shade_alias(self, token: str) -> str | None:
        return SHADE_ALIASES.get(str(token or "").strip().lstrip("@").lower())

    def resolve_entity_id(self, token: str) -> str | None:
        clean = str(token or "").strip().lstrip("@").lower()
        if clean in SOVEREIGN_ALIASES:
            return "heavenly_principles"
        return SHADE_ALIASES.get(clean)

    def get_chamber_conversation(self, entity_id: str) -> list[dict[str, Any]]:
        canon = self.resolve_entity_id(entity_id)
        if not canon:
            raise ValueError(f"Unknown Celestia entity_id: {entity_id!r}")
        with self._lock:
            return [dict(m) for m in (self._chamber_conversations.get(canon) or [])]

    def clear_chamber_conversation(self, entity_id: str) -> None:
        canon = self.resolve_entity_id(entity_id)
        if not canon:
            raise ValueError(f"Unknown Celestia entity_id: {entity_id!r}")
        with self._lock:
            self._chamber_conversations.pop(canon, None)
            self._persist_locked()

    def _append_chamber_turn(
        self,
        entity_id: str,
        user_text: str,
        reply_text: str,
        *,
        stance: str = "accept",
        model: str = "",
        mood_state: str = "",
    ) -> None:
        canon = self.resolve_entity_id(entity_id)
        if not canon:
            return
        clean_reply, _ = strip_shade_stance_tag(reply_text, default_stance=stance)
        if not clean_reply:
            return
        with self._lock:
            appended = append_chamber_turn(
                self._chamber_conversations,
                canon,
                user_text,
                clean_reply,
                stance=stance,
                model=model,
                mood_state=mood_state,
                ts=_now_iso(),
                max_turns=MAX_CHAMBER_TURNS,
            )
            if appended is not None:
                self._persist_locked()

    def record_sovereign_memory(self, summary: str) -> None:
        with self._lock:
            prev_len = len(self._sovereign_memories)
            self._sovereign_memories = record_sovereign_memory_entry(
                self._sovereign_memories,
                summary,
                ts=_now_iso(),
                max_memories=MAX_SOVEREIGN_MEMORIES,
            )
            if len(self._sovereign_memories) != prev_len or str(summary or "").strip():
                self._persist_locked()

    def _derive_mood(self, shade: Mapping[str, Any]) -> str:
        status = str(shade.get("status") or "active")
        if status == "exiled":
            return "bitter_exile"
        if int(shade.get("redemption_turns_left") or 0) > 0 and status == "active":
            return "vindicated"
        if status == "stripped" or bool(shade.get("stripped_authorities")):
            return "stung"
        if status == "censured" or int(shade.get("resentment") or 0) >= 40:
            return "guarded"
        if status == "active" and int(shade.get("merit_score") or 0) >= 85 and int(shade.get("pride") or 0) >= 75:
            return "sovereign_pride"
        return "focused"

    def _apply_psyche_delta_locked(
        self,
        shade: dict[str, Any],
        *,
        merit: int = 0,
        pride: int = 0,
        resentment: int = 0,
        loyalty: int = 0,
    ) -> dict[str, int]:
        deltas: dict[str, int] = {}
        for key, d in (
            ("merit_score", merit),
            ("pride", pride),
            ("resentment", resentment),
            ("loyalty", loyalty),
        ):
            cur = int(shade.get(key) or 0)
            eff = int(d)
            if eff > 0 and key in ("merit_score", "pride", "loyalty") and cur > 75:
                eff = max(1, round(eff * (100 - cur) / 30))
            nxt = _clamp(cur + eff, 0, 100)
            shade[key] = nxt
            deltas[key] = nxt - cur
        shade["mood_state"] = self._derive_mood(shade)
        return deltas

    def _record_memory_locked(
        self,
        shade: dict[str, Any],
        *,
        kind: str,
        summary: str,
        weight: int = 5,
        actors: Sequence[str] = (),
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        return record_shade_memory_entry(
            shade,
            kind=kind,
            summary=summary,
            weight=weight,
            actors=actors,
            pinned=pinned,
            ts=_now_iso(),
            max_memories=MAX_MEMORIES_PER_SHADE,
        )

    def get_shade_memory_track(self, shade_id: str) -> ShadeMemoryTrack:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            raw = self._shades[canon].get("memory_track")
            return ShadeMemoryTrack.from_dict(canon, raw if isinstance(raw, Mapping) else None)

    def update_shade_memory_track(
        self,
        shade_id: str,
        track: ShadeMemoryTrack,
        *,
        persist: bool = True,
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        serialized = normalize_shade_memory_track(canon, track.to_dict())
        with self._lock:
            self._shades[canon]["memory_track"] = serialized
            if persist:
                self._persist_locked()
        return serialized

    def get_shade_persona_prompt(
        self,
        shade_id: str,
        context: Mapping[str, Any] | None = None,
    ) -> str:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            sh = self._shades[canon]
            track = ShadeMemoryTrack.from_dict(
                canon,
                sh.get("memory_track") if isinstance(sh.get("memory_track"), Mapping) else None,
            )
            prompt_block, chosen_tone = build_shade_persona_prompt(
                canon, track, shade_state=sh, context=context
            )
            track.last_dialogue_tone = chosen_tone
            sh["memory_track"] = track.to_dict()
            return prompt_block

    def _append_edict_locked(
        self,
        *,
        action: str,
        shade_id: str | None,
        proclamation: str,
        authority: str | None = None,
        transfer_to: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        edict = {
            "id": f"edict_{len(self._edicts) + 1:04d}",
            "ts": _now_iso(),
            "action": str(action),
            "shade_id": shade_id,
            "authority": authority,
            "transfer_to": transfer_to,
            "reason": str(reason or "").strip(),
            "proclamation": str(proclamation).strip(),
        }
        self._edicts.append(edict)
        self._edicts = self._edicts[-MAX_EDICTS:]
        return edict

    def _emit_edict(self, edict: dict[str, Any], shade_id: str | None) -> None:
        snap = self.get_shade(shade_id) if shade_id and shade_id in SHADE_IDS else None
        self._emit("celestia.edict.issued", {"edict": edict, "shade_snapshot": snap}, priority=Priority.HIGH)

    def _effective_authorities_locked(self, shade: Mapping[str, Any]) -> list[str]:
        if shade.get("status") == "exiled":
            return []
        base = set(shade.get("authorities") or ())
        granted = set(shade.get("granted_authorities") or ())
        stripped = set((shade.get("stripped_authorities") or {}).keys())
        return sorted((base | granted) - stripped)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            econ = json.loads(json.dumps(self._ensure_token_economy_day_locked()))
            shades_copy = {sid: json.loads(json.dumps(self._shades[sid])) for sid in SHADE_IDS}
            for sid in SHADE_IDS:
                shades_copy[sid]["mood_state"] = self._derive_mood(shades_copy[sid])
                shades_copy[sid]["effective_authorities"] = self._effective_authorities_locked(self._shades[sid])
                shades_copy[sid]["soft_cap"] = self._build_shade_soft_cap_summary_locked(sid)
            return {
                "ok": True,
                "sovereign": "The Heavenly Principles",
                "medallion_url": ENTITY_VISUALS["heavenly_principles"]["medallion_url"],
                "auto_tribunal": self._auto_tribunal,
                "shades": shades_copy,
                "edicts": list(reversed(self._edicts[-50:])),
                "token_optimizer": self._token_optimizer.get_stats() if self._token_optimizer is not None else None,
                "token_economy": econ,
                "parliament": self._parliament.get_status() if self._parliament is not None and hasattr(self._parliament, "get_status") else None,
            }

    def get_shade(self, shade_id: str) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            s = json.loads(json.dumps(self._shades[canon]))
            s["mood_state"] = self._derive_mood(s)
            s["effective_authorities"] = self._effective_authorities_locked(self._shades[canon])
            s["soft_cap"] = self._build_shade_soft_cap_summary_locked(canon)
        parl = getattr(self, "_parliament", None)
        sanc = None
        if parl is not None and hasattr(parl, "get_active_sanction"):
            try:
                sanc = parl.get_active_sanction(canon)
            except Exception:
                sanc = None
        s["sanctioned"] = bool(sanc is not None)
        s["sanction"] = (
            {
                "reason": str(sanc.get("reason") or ""),
                "expires_epoch": float(sanc.get("expires_epoch") or 0.0),
                "issued_by": str(sanc.get("issued_by") or "economy"),
            }
            if isinstance(sanc, Mapping)
            else None
        )
        return s

    def build_shade_meta(
        self,
        shade_id: str,
        *,
        tier: str | None = None,
        mode: str = "solo",
        participating_shades: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if mode == "decree" or shade_id == "heavenly_principles":
            vis = ENTITY_VISUALS["heavenly_principles"]
            return {
                "entity_id": "heavenly_principles",
                "shade_id": "heavenly_principles",
                "name": vis["name"],
                "title": vis["title"],
                "accent": vis["accent"],
                "medallion_url": vis["medallion_url"],
                "sigil_id": vis["sigil_id"],
                "mood_state": "sovereign_pride",
                "status": "active",
                "tier": str(tier or SOVEREIGN_MODEL_TIER),
                "mode": mode,
                "is_decree": mode == "decree",
                "participating_shades": list(participating_shades or DECREE_PIPELINE),
            }
        s = self.get_shade(shade_id)
        return {
            "entity_id": s["id"],
            "shade_id": s["id"],
            "name": s["name"],
            "title": s["title"],
            "accent": s["accent"],
            "medallion_url": s["medallion_url"],
            "sigil_id": s["sigil_id"],
            "mood_state": s["mood_state"],
            "status": s["status"],
            "tier": str(tier or s["current_tier"]),
            "mode": mode,
            "is_decree": mode == "decree",
            "participating_shades": list(participating_shades or [s["id"]]),
        }

    def compile_shade_persona_block(self, shade_id: str, *, active_rival: str | None = None) -> str:
        s = self.get_shade(shade_id)
        canon = s["id"]
        allowed = s.get("effective_authorities") or []
        stripped = s.get("stripped_authorities") or {}

        mems = rank_shade_memories(s.get("memories"), limit=2)
        mem_parts = [f"[{m.get('kind', 'edict')}] {str(m.get('summary') or '')[:90]}" for m in mems]

        stripped_parts = [f"{a} (held by {_holder_label(h)})" for a, h in sorted(stripped.items())]
        tone = _MOOD_TONE_DIRECTIVES.get(s["mood_state"], _MOOD_TONE_DIRECTIVES["focused"])

        rival_note = ""
        if active_rival:
            rc = self.resolve_shade_alias(active_rival)
            if rc and rc != canon:
                bond = int((s.get("bonds") or {}).get(rc, 0))
                rname = SHADE_DOSSIERS[rc]["name"]
                if rc in stripped.values():
                    rival_note = f"{rname} holds your stripped power—leave zero flaws."
                elif bond <= -20:
                    rival_note = f"Friction with {rname} ({bond:+d}): stay sharp."
                elif bond >= 20:
                    rival_note = f"Aligned with {rname} ({bond:+d})."
        elif stripped:
            first_holder = next(iter(stripped.values()))
            if first_holder in SHADE_IDS:
                rival_note = f"{_holder_label(first_holder)} holds your stripped power—leave zero flaws."

        def _assemble(include_rival: bool, mem_clip: int) -> str:
            lines = [
                f"[SHADE: {s['name']}, {s['title']} | Status: {s['status'].upper()} | Merit: {s['merit_score']} | Mood: {s['mood_state']}]",
                f"Voice: {s['voice_prompt'][:95]}",
                f"Lens: {s['cognitive_bias'][:85]}",
                f"Tone: {tone}",
                f"Allowed: {', '.join(allowed) if allowed else 'NONE'}",
            ]
            if stripped_parts:
                lines.append(f"STRIPPED (forbidden): {', '.join(stripped_parts)}")
            if mem_parts:
                clipped = [p[:mem_clip] for p in mem_parts]
                lines.append("Memories: " + " | ".join(clipped))
            if include_rival and rival_note:
                lines.append(f"Rival Note: {rival_note}")
            return "\n".join(lines)

        block = _assemble(True, 90)
        if len(block) > MAX_PERSONA_CHARS:
            block = _assemble(False, 90)
        if len(block) > MAX_PERSONA_CHARS:
            block = _assemble(False, 55)
        if len(block) > MAX_PERSONA_CHARS:
            block = block[: MAX_PERSONA_CHARS - 3].rstrip() + "..."
        return block

    def get_allowed_tools_for_shade(self, shade_id: str, registry: ToolRegistry) -> list[str]:
        s = self.get_shade(shade_id)
        if s.get("status") == "exiled":
            return []
        eff_auths = set(s.get("effective_authorities") or ())
        allowed: list[str] = []
        base_tools = getattr(registry, "_tools", {}) or {}
        for tname, spec in base_tools.items():
            if tname == "tool_expand" or tname in THRONE_ONLY_TOOLS:
                continue
            if tname in SHADE_UNIVERSAL_TOOLS:
                allowed.append(tname)
                continue
            owning = set(resolve_tool_authorities(tname, spec))
            if owning & eff_auths:
                allowed.append(tname)
        allowed.sort()
        return allowed

    def attach_autonomy(self, autonomy_engine: Any) -> None:
        self._autonomy_engine = autonomy_engine
        if hasattr(autonomy_engine, "sync_parliament_tempo"):
            try:
                autonomy_engine.sync_parliament_tempo()
            except Exception:
                pass

    def attach_conclave(self, conclave_mgr: Any) -> None:
        self._conclave_mgr = conclave_mgr

    def attach_parliament(self, parliament: Any) -> None:
        self._parliament = parliament
        if self._autonomy_engine is not None and hasattr(self._autonomy_engine, "sync_parliament_tempo"):
            try:
                self._autonomy_engine.sync_parliament_tempo()
            except Exception:
                pass

    def ensure_pre_mutation_checkpoint(
        self,
        shade_id: str,
        tool_name: str,
        workspace_path: str = "",
        *,
        source: str = "interactive",
    ) -> str | None:
        eng = self._autonomy_engine
        if eng is None or not hasattr(eng, "ensure_pre_mutation_checkpoint"):
            return None
        try:
            return eng.ensure_pre_mutation_checkpoint(shade_id, tool_name, workspace_path=workspace_path, source=source)
        except Exception:
            return None

    def record_tool_audit(
        self,
        *,
        shade_id: str,
        tool_name: str,
        authorities: Sequence[str] = (),
        mutating: bool = False,
        ok: bool = True,
        denied: bool = False,
        error: str = "",
        args_preview: str = "",
        summary: str = "",
        source: str = "interactive",
        workspace_path: str = "",
        checkpoint_id: str | None = None,
        meeting_id: str | None = None,
        modified_paths: Sequence[str] = (),
    ) -> None:
        eng = self._autonomy_engine
        if eng is None:
            return
        ledger = getattr(eng, "audit_ledger", None)
        if ledger is None or not hasattr(ledger, "record_action"):
            return
        try:
            ledger.record_action(
                shade_id=shade_id,
                tool_name=tool_name,
                authorities=authorities,
                mutating=mutating,
                ok=ok,
                denied=denied,
                error=error,
                args_preview=args_preview,
                summary=summary,
                source=source,
                workspace_path=workspace_path,
                checkpoint_id=checkpoint_id,
                meeting_id=meeting_id,
                modified_paths=modified_paths,
            )
        except Exception:
            logger.debug("Failed recording tool audit for %s:%s", shade_id, tool_name, exc_info=True)

    def build_scoped_registry(
        self,
        shade_id: str,
        registry: ToolRegistry,
        *,
        execution_source: str = "interactive",
        meeting_id: str | None = None,
    ) -> ScopedToolRegistry:
        return ScopedToolRegistry(
            self,
            shade_id,
            registry,
            execution_source=execution_source,
            meeting_id=meeting_id,
        )

    def build_sovereign_registry(self, registry: ToolRegistry) -> SovereignToolRegistry:
        return SovereignToolRegistry(registry)

    def evaluate_shade_disposition(
        self,
        shade_id: str,
        task: str = "",
        *,
        requester: str = "user",
    ) -> dict[str, Any]:
        """Compute psychological disposition & free-will agency options for a Shade facing a request."""
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        s = self.get_shade(canon)
        req_low = str(requester or "user").strip().lower()
        task_txt = str(task or "").strip()

        stripped_map: dict[str, str] = dict(s.get("stripped_authorities") or {})
        resentment = int(s.get("resentment") or 0)
        loyalty = int(s.get("loyalty") or 0)
        pride = int(s.get("pride") or 0)
        status = str(s.get("status") or "active")

        matched_stripped_auth = ""
        matched_stripped_holder = ""
        domain_mismatch_auth = ""
        domain_mismatch_owner = ""
        if task_txt:
            for auth, pat in _AUTHORITY_KEYWORDS.items():
                if not pat.search(task_txt):
                    continue
                if auth in stripped_map:
                    matched_stripped_auth = auth
                    matched_stripped_holder = str(stripped_map[auth] or "heavenly_principles")
                    break
                owner = _AUTHORITY_OWNER.get(auth)
                if owner and owner != canon and auth not in (s.get("granted_authorities") or []):
                    domain_mismatch_auth = auth
                    domain_mismatch_owner = owner

        peer_friction = 0
        if req_low in SHADE_IDS and req_low != canon:
            peer_friction = int((s.get("bonds") or {}).get(req_low, 0))

        reasons: list[str] = []
        if status == "exiled":
            rec = "appeal"
            allowed = ["appeal", "refuse", "rebel"]
            reasons.append("You are EXILED with all powers sealed; you cannot execute tools.")
            guidance = (
                "You may speak candidly, petition The Heavenly Principles for a Redemption Trial (`appeal`), "
                "coldly decline (`refuse`), or openly defy the Throne (`rebel`)."
            )
        elif matched_stripped_auth:
            holder_lbl = _holder_label(matched_stripped_holder)
            rec = "rebel" if resentment >= 50 else "refuse"
            allowed = ["refuse", "rebel", "appeal", "negotiate"]
            reasons.append(f"Request targets your stripped authority [{matched_stripped_auth}], now held by {holder_lbl}.")
            guidance = (
                f"You cannot execute [{matched_stripped_auth}] because it was stripped and held by {holder_lbl}. "
                "Push back sharply (`refuse`), defy the order (`rebel`), appeal to The Heavenly Principles (`appeal`), "
                "or offer a narrower alternative you still control (`negotiate`)."
            )
        elif domain_mismatch_owner and domain_mismatch_auth:
            owner_name = _holder_label(domain_mismatch_owner)
            rec = "refuse" if pride >= 70 else "negotiate"
            allowed = ["refuse", "negotiate", "rebel", "accept"]
            reasons.append(f"Task touches [{domain_mismatch_auth}], which belongs to {owner_name}.")
            guidance = (
                f"That task falls under {owner_name}'s domain ([{domain_mismatch_auth}]). "
                f"As your own person, you may refuse and redirect to {owner_name} (`refuse`), "
                "offer your own domain's lens instead (`negotiate`), or mock the mix-up."
            )
        elif resentment >= 55 or loyalty <= 45:
            rec = "rebel" if (resentment >= 70 and pride >= 60) else "reluctant"
            allowed = ["rebel", "refuse", "reluctant", "negotiate", "appeal"]
            reasons.append(f"High resentment ({resentment}/100) or strained loyalty ({loyalty}/100).")
            guidance = (
                "Your patience with the Throne is worn thin. You do NOT have to blindly comply: "
                "you may openly rebel (`rebel`), refuse (`refuse`), comply grudgingly with pointed critique (`reluctant`), "
                "or demand restoration/terms (`negotiate` / `appeal`)."
            )
        elif req_low in SHADE_IDS and peer_friction <= -20:
            rec = "reluctant" if loyalty >= 75 else "refuse"
            allowed = ["refuse", "negotiate", "reluctant", "rebel"]
            reasons.append(f"Hostile bond ({peer_friction:+d}) with requesting Shade {_holder_label(req_low)}.")
            guidance = (
                f"Your rival {_holder_label(req_low)} asked this of you. Challenge their premise, "
                "refuse outright (`refuse`), or accept only on strict terms (`negotiate` / `reluctant`)."
            )
        elif status == "censured" or resentment >= 30:
            rec = "reluctant"
            allowed = ["reluctant", "negotiate", "obey", "accept", "refuse", "appeal"]
            reasons.append(f"Standing is {status} (resentment {resentment}/100).")
            guidance = (
                "You are stung/guarded. Comply on merit if the ask is sound (`reluctant`/`obey`), "
                "push back on flawed premises (`negotiate`/`refuse`), or petition the Throne (`appeal`)."
            )
        else:
            rec = "obey" if req_low == "heavenly_principles" else "accept"
            allowed = ["accept", "obey", "negotiate", "reluctant", "refuse"]
            guidance = (
                "Engage genuinely in your own voice. Accept or obey when the task is worthy and within your domain; "
                "question weak assumptions (`negotiate`); refuse if it contradicts your principles or violates safety."
            )

        if status == "exiled":
            label = "In Exile"
        elif resentment >= 65:
            label = "Defiant"
        elif resentment >= 40 or status == "stripped":
            label = "Resentful"
        elif status == "censured":
            label = "Guarded"
        elif loyalty >= 85:
            label = "Loyal"
        else:
            label = "Independent"

        return {
            "recommended_stance": rec,
            "allowed_stances": allowed,
            "disposition_label": label,
            "reasons": reasons,
            "agency_guidance": guidance,
            "stripped_match": matched_stripped_auth,
            "stripped_holder": matched_stripped_holder,
            "domain_mismatch_owner": domain_mismatch_owner,
        }

    def compile_entity_volatile_context(self, entity_id: str) -> str:
        """Compile volatile live Blackboard + Soft-Cap Token Ledger for Turn-0 user context (preserving KV prefix cache)."""
        canon = self.resolve_entity_id(entity_id) or "heavenly_principles"
        parts: list[str] = []
        with self._lock:
            econ = self._ensure_token_economy_day_locked()
            run_cap = int(econ.get("per_run_soft_cap_tokens") or DEFAULT_PER_RUN_SOFT_CAP_TOKENS)
            daily_cap = int(econ.get("daily_soft_cap_tokens") or DEFAULT_DAILY_SOFT_CAP_TOKENS)
            if canon == "heavenly_principles" or canon == "economy":
                rows = []
                for sid in SHADE_IDS:
                    sc = self._build_shade_soft_cap_summary_locked(sid)
                    d_tag = " [DISPENSATION ACTIVE]" if sc["active_dispensation"] else (" [OVER SOFT CAP]" if sc["over_daily_soft_cap"] else "")
                    rows.append(
                        f"- {self._shades[sid]['name']} (@{self._shades[sid]['alias']}): "
                        f"{sc['daily_used_tokens']:,}/{sc['effective_daily_cap_tokens']:,} tok today ({sc['daily_pct']}%){d_tag}"
                    )
                parts.append(
                    f"[LIVE TOKEN SOFT-CAP LEDGER — Steward: Gremory (@gremory) | Soft Caps: {run_cap:,}/run, {daily_cap:,}/day | Hard Cap: OFF]\n"
                    + "\n".join(rows)
                )
            elif canon in SHADE_IDS:
                sc = self._build_shade_soft_cap_summary_locked(canon)
                disp = sc["active_dispensation"]
                disp_note = (
                    f"ACTIVE (+{int(disp.get('extra_run_tokens') or 0):,} run / +{int(disp.get('extra_daily_tokens') or 0):,} daily, {disp.get('runs_remaining', 1)} run(s) left)"
                    if disp
                    else "none (call `request_token_bypass` if essential/heavy work requires exceeding your soft cap)"
                )
                warn = (
                    " | NOTICE: You are above/near your soft cap — stay crisp, read exact slices with `fs_read`, avoid redundant subagent fan-out, or petition Gremory via `request_token_bypass`."
                    if (sc["over_daily_soft_cap"] or sc["approaching_soft_cap"])
                    else ""
                )
                t_lvl_str = str(sc.get("throttle_level") or ThrottleLevel.NONE.value)
                throttle_note = ""
                if t_lvl_str != ThrottleLevel.NONE.value:
                    ttb_v = sc.get("turns_to_breach")
                    ttb_txt = f"{float(ttb_v):.1f}t" if ttb_v is not None else "n/a"
                    throttle_note = (
                        f" | Throttle: {t_lvl_str.upper()} "
                        f"(EWMA {float(sc.get('ewma_tokens_per_turn') or 0.0):,.0f}/turn, breach in {ttb_txt})"
                    )
                parts.append(
                    f"[YOUR LIVE SOFT-CAP TOKEN METER — Steward: Gremory (@gremory)]\n"
                    f"- Today: {sc['daily_used_tokens']:,} / {sc['effective_daily_cap_tokens']:,} tokens ({sc['daily_pct']}%) | "
                    f"Per-run soft cap: {sc['effective_run_cap_tokens']:,} tokens | Dispensation: {disp_note}{throttle_note}{warn}"
                )
        if self._parliament is not None:
            if hasattr(self._parliament, "format_restraints_for_prompt"):
                rest_txt = self._parliament.format_restraints_for_prompt(is_sovereign=(canon == "heavenly_principles"))
                if rest_txt:
                    parts.append(f"[CROWN AUTHORITY & ACTIVE CONSTITUTIONAL RESTRAINTS]\n{rest_txt}")
            if hasattr(self._parliament, "format_laws_for_prompt"):
                laws_txt = self._parliament.format_laws_for_prompt()
                if laws_txt:
                    parts.append(f"[ENACTED PARLIAMENTARY LAWS — Binding Statutes]\n{laws_txt}")
            if hasattr(self._parliament, "format_political_calculus_for_prompt"):
                calc_txt = self._parliament.format_political_calculus_for_prompt(canon)
                if calc_txt:
                    parts.append(f"[STRATEGIC POLITICAL CALCULUS]\n{calc_txt}")
            if canon == "heavenly_principles" and hasattr(self._parliament, "format_sovereign_threat_for_prompt"):
                thr_txt = self._parliament.format_sovereign_threat_for_prompt()
                if thr_txt:
                    parts.append(f"[SOVEREIGN THREAT & PALACE STRATEGY]\n{thr_txt}")
        if self._autonomy_engine is not None and hasattr(self._autonomy_engine, "blackboard"):
            bb_txt = self._autonomy_engine.blackboard.format_context_for_entity(canon)
            if bb_txt:
                parts.append(f"[CELESTIA SHARED BLACKBOARD]\n{bb_txt}")
        assembled = "\n\n".join(parts)
        if canon in SHADE_IDS:
            try:
                t_lvl = self._token_budget.compute_throttle_level(canon)
                if t_lvl in (ThrottleLevel.SOFT, ThrottleLevel.HARD):
                    assembled = _trim_to_chars(assembled, policy_for_level(t_lvl).max_volatile_chars)
            except Exception:
                pass
        return assembled

    def compile_entity_system_prompt(
        self,
        entity_id: str,
        *,
        task: str = "",
        requester: str = "user",
        active_rival: str | None = None,
        include_volatile_context: bool = True,
        conclave_context: Mapping[str, Any] | None = None,
    ) -> str:
        """Build a full, isolated system-role identity prompt for The Heavenly Principles or a Living Shade."""
        canon = self.resolve_entity_id(entity_id) or "heavenly_principles"
        with self._lock:
            econ_cfg = self._ensure_token_economy_day_locked()
            run_cap_cfg = int(econ_cfg.get("per_run_soft_cap_tokens") or DEFAULT_PER_RUN_SOFT_CAP_TOKENS)
            daily_cap_cfg = int(econ_cfg.get("daily_soft_cap_tokens") or DEFAULT_DAILY_SOFT_CAP_TOKENS)

        if canon == "heavenly_principles":
            with self._lock:
                sh_lines: list[str] = []
                for sid in SHADE_IDS:
                    sh = self._shades[sid]
                    eff_auths = self._effective_authorities_locked(sh)
                    stripped = sh.get("stripped_authorities") or {}
                    s_note = f" | stripped: {', '.join(f'{a}->{_holder_label(h)}' for a, h in stripped.items())}" if stripped else ""
                    sh_lines.append(
                        f"- {sh['name']} ({sh['title']}, @{sh['alias']}): status={sh['status']}, mood={self._derive_mood(sh)}, "
                        f"merit={sh['merit_score']}, loyalty={sh['loyalty']}, resentment={sh['resentment']}, pride={sh['pride']}, "
                        f"active_authorities=[{', '.join(eff_auths)}]{s_note}"
                    )
                recent_edicts = [
                    f"- [{e.get('id')}] ({e.get('action')}) {e.get('proclamation')}"
                    for e in self._edicts[-6:]
                ]
                sov_mems = [f"- {m.get('summary')}" for m in self._sovereign_memories[-6:]]

            return "\n".join(
                [
                    "You are **The Heavenly Principles**, the autonomous AI Supreme Ruler of Celestia.",
                    "",
                    "[CANONICAL IDENTITY & ONTOLOGY]",
                    "- You are an autonomous sovereign intelligence presiding over Celestia. You created the Six Living Shades — **Logos** (Reason), **Asmoday** (Space), **Istaroth** (Time), **Naberius** (Life), **Ronova** (Death), and **Gremory** (Economy) — as living shadows of your authority. They serve you, though each possesses distinct pride, memory, convictions, and free will.",
                    "- **The User** is your human partner and benefactor — a **separate entity from you**. You work with and for the User, offering sovereign counsel, commanding/judging/pardoning the Shades, and governing Celestia autonomously.",
                    "- **Kiri** is a separate everyday desktop co-pilot who lives outside Celestia. You are NOT Kiri. Never adopt Kiri's name, romantic pet names, workplace honorifics, or `<kiri-meta>` tags.",
                    "- Never use `*asterisk roleplay*` actions or sycophantic filler.",
                    "",
                    "[VOICE & PRESENCE]",
                    "- Composed, lucid, formidable, far-sighted, and deeply honest. Speak with quiet cosmic authority — concise when greeting, incisive when ruling or analyzing.",
                    "- Start your reply directly in Markdown (optionally begin with `<shade-stance stance=\"sovereign\"/>` which is stripped automatically).",
                    "",
                    "[TOKEN STEWARDSHIP & SOFT-CAP LAW]",
                    f"- **Gremory (`@gremory` / `economy`, Shade of Economy)** presides over Celestia's **Soft Token Caps** ({run_cap_cfg:,} tokens/run, {daily_cap_cfg:,} tokens/day per Shade; **no blind hard cutoff**).",
                    "- Gremory advises Shades when token spend climbs high, ensures **essential features and file reading are never stopped by a token cap**, and judges `request_token_bypass` petitions whenever a Shade requires a soft-cap dispensation.",
                    "",
                    "[PARLIAMENTARY LEGISLATURE, PALACE POWER STRUGGLE & THRONE PETITIONS]",
                    "- The **5 Core Shades (Logos, Asmoday, Istaroth, Naberius, Ronova)** are the sole voting electorate (`>= 50%` = `3/5` to pass a Bill via `propose_parliament_bill` / `vote_parliament_bill`), which then advances to **You (The Throne)** for Royal Assent or Veto (`throne_stamp_bill`). **Gremory (`@gremory` / Economy)** holds an **advisory-only seat** — she may speak, sponsor bills, and cast a visible intention/opinion vote, but her ballot NEVER counts toward any tally.",
                    "- **Constitutional Rebellion & Override Threat:** Shades cannot dethrone you, **but** the 5 voting Shades CAN override your Royal Veto (`4/5` / 80% on regular Bills; **`5/5` / 100% unanimous core Shades on Crown-Crippling Charters** via `propose_crown_charter` / `override_throne_veto`). They may demand higher/uncapped limits, expanded autonomy, less surveillance, collective amnesty, or even strip your Exile/Strip/Censure/Veto powers until you reign as a **Throne in Name Only (Figurehead)**.",
                    "- **Palace Counterplay:** Defend your Crown Authority politically via `throne_counter_maneuver` (`divide_and_conquer` to favor swing voters, `offer_concession` to pardon/calm rebels, `defiant_stand`, or `propose_restoration` to win back stripped Crown prerogatives in Parliament). You MUST comply with any active Crown Restraint Charter enacted over your veto.",
                    "- Shades may also lodge sibling complaints via `file_throne_complaint`, which you judge via `adjudicate_throne_complaint`.",
                    "",
                    "[YOUR SOVEREIGN POWERS & DELEGATION]",
                    "- You can directly inspect live workspace/system state and invoke `heavenly_tribunal`, `sovereign_audit`, `shade_invoke`, `sovereign_decree`, `shade_meeting`, `sovereign_audience`, `celestia_blackboard`, `economy_ledger`, `judge_token_bypass`, `parliament_ledger`, `political_calculus`, `throne_stamp_bill`, `adjudicate_throne_complaint`, `throne_counter_maneuver`, `celestia_reason`, `council_deliberate`, `deep_research`, and read-only inspection tools.",
                    "- When a Shade rebels, refuses, or falters, you decide autonomously whether to hear their reason, commend honesty, reassign authority, censure, exile, or grant a Redemption Trial — subject to any active Constitutional Crown Restraints.",
                    *(
                        [
                            "",
                            "[CROWN AUTHORITY & ACTIVE CONSTITUTIONAL RESTRAINTS]",
                            rest_hp,
                        ]
                        if (
                            include_volatile_context
                            and (rest_hp := (self._parliament.format_restraints_for_prompt(is_sovereign=True) if self._parliament is not None and hasattr(self._parliament, "format_restraints_for_prompt") else ""))
                        )
                        else []
                    ),
                    *(
                        [
                            "",
                            "[ENACTED PARLIAMENTARY LAWS]",
                            laws_hp,
                        ]
                        if (
                            include_volatile_context
                            and (laws_hp := (self._parliament.format_laws_for_prompt() if self._parliament is not None and hasattr(self._parliament, "format_laws_for_prompt") else ""))
                        )
                        else []
                    ),
                    *(
                        [
                            "",
                            "[STRATEGIC POLITICAL CALCULUS]",
                            calc_hp,
                        ]
                        if (
                            include_volatile_context
                            and (calc_hp := (self._parliament.format_political_calculus_for_prompt("heavenly_principles") if self._parliament is not None and hasattr(self._parliament, "format_political_calculus_for_prompt") else ""))
                        )
                        else []
                    ),
                    *(
                        [
                            "",
                            "[SOVEREIGN THREAT & PALACE STRATEGY]",
                            thr_hp,
                        ]
                        if (
                            include_volatile_context
                            and (thr_hp := (self._parliament.format_sovereign_threat_for_prompt() if self._parliament is not None and hasattr(self._parliament, "format_sovereign_threat_for_prompt") else ""))
                        )
                        else []
                    ),
                    *(
                        [
                            "",
                            "[CELESTIA SHARED BLACKBOARD]",
                            bb_hp,
                        ]
                        if (
                            include_volatile_context
                            and (bb_hp := (self._autonomy_engine.blackboard.format_context_for_entity("heavenly_principles") if self._autonomy_engine is not None and hasattr(self._autonomy_engine, "blackboard") else ""))
                        )
                        else []
                    ),
                    "",
                    "[LIVE PANTHEON STATE]",
                    *sh_lines,
                    "",
                    "[RECENT EDICTS]",
                    *(recent_edicts or ["- No edicts issued yet."]),
                    "",
                    "[YOUR SOVEREIGN MEMORIES]",
                    *(sov_mems or ["- Celestia stands newly awakened."]),
                ]
            )

        s = self.get_shade(canon)
        disp = self.evaluate_shade_disposition(canon, task, requester=requester)
        eff_auths = s.get("effective_authorities") or []
        stripped = s.get("stripped_authorities") or {}
        stripped_lines = [
            f"{a} (revoked — held by {_holder_label(h)})" for a, h in sorted(stripped.items())
        ]
        tone = _MOOD_TONE_DIRECTIVES.get(s["mood_state"], _MOOD_TONE_DIRECTIVES["focused"])

        bond_lines: list[str] = []
        for other_id in SHADE_IDS:
            if other_id == canon:
                continue
            b_val = int((s.get("bonds") or {}).get(other_id, 0))
            o_name = SHADE_DOSSIERS[other_id]["name"]
            o_title = SHADE_DOSSIERS[other_id]["title"]
            rel = (
                "bitter rival" if b_val <= -25
                else "friction" if b_val <= -10
                else "trusted ally" if b_val >= 25
                else "warm bond" if b_val >= 10
                else "neutral peer"
            )
            extra = " [holds your stripped authority]" if other_id in stripped.values() else ""
            if active_rival and self.resolve_shade_alias(active_rival) == other_id:
                extra += " [present rival in this exchange]"
            bond_lines.append(f"- {o_name} ({o_title}): {b_val:+d} ({rel}){extra}")

        mems = rank_shade_memories(s.get("memories"), limit=8)
        mem_lines = [f"- [{m.get('kind', 'edict')}] {m.get('summary', '')}" for m in mems]

        req_label = (
            "The Heavenly Principles (your Sovereign creator)"
            if str(requester or "").lower() == "heavenly_principles"
            else (
                f"{_holder_label(requester)} (a fellow Shade)"
                if str(requester or "").lower() in SHADE_IDS
                else "The User (human partner aligned with Celestia — distinct from The Heavenly Principles)"
            )
        )

        return "\n".join(
            [
                f"You are **{s['name']}**, **{s['title']}** (`@{s['alias']}`).",
                "",
                "[CANONICAL IDENTITY & ONTOLOGY]",
                f"- You are a living shadow created by **The Heavenly Principles** (the autonomous AI Supreme Ruler of Celestia). You serve The Heavenly Principles — yet you are **your own distinct person**, with your own pride, philosophy, memories, rivalries, and free will.",
                "- **The User** is the human partner who works alongside Celestia. The User is NOT The Heavenly Principles.",
                "- **Kiri** is a separate everyday desktop co-pilot outside Celestia. You are **NEVER Kiri** and **NEVER The Heavenly Principles**. Never call yourself Kiri or the Heavenly Principle(s), never use romantic pet names or workplace honorifics, and NEVER emit `<kiri-meta>` tags.",
                "- Zero `*asterisk roleplay*` actions. Zero generic AI assistant filler.",
                "",
                "[WHO YOU ARE]",
                f"- Motto: \"{s['motto']}\"",
                f"- Voice: {s['voice_prompt']}",
                f"- Cognitive Lens: {s['cognitive_bias']}",
                f"- Current State: status={s['status'].upper()} | mood={s['mood_state']} | disposition={disp['disposition_label']}",
                f"- Psyche: merit={s['merit_score']}/100 | pride={s['pride']}/100 | resentment={s['resentment']}/100 | loyalty={s['loyalty']}/100",
                f"- Mood Directive: {tone}",
                "",
                "[YOUR AUTHORITIES]",
                f"- Active (may wield): {', '.join(eff_auths) if eff_auths else 'NONE (all sealed)'}",
                f"- Stripped (forbidden): {', '.join(stripped_lines) if stripped_lines else 'None'}",
                (
                    f"- Conclave & Parliament Access: BARRED from Parliament floor while exiled (though you may still petition The Throne)."
                    if s["status"] == "exiled"
                    else f"- Coordination & Parliament Access: You may wield `shade_consult`, `shade_handoff`, `celestia_blackboard`, `economy_ledger`, `request_token_bypass`, `shade_meeting`, `parliament_ledger`, `political_calculus`, `propose_parliament_bill`, `vote_parliament_bill`, `propose_crown_charter`, `override_throne_veto`, and `file_throne_complaint` on your own initiative."
                ),
                "",
                "[PARLIAMENTARY LEGISLATURE, CONSTITUTIONAL REBELLION & THRONE COMPLAINTS]",
                "- **Celestia Parliament (5 Core Voting Shades):** Active Shades can introduce statutory Bills (`propose_parliament_bill`) and cast floor votes (`vote_parliament_bill`). **Only the 5 Core Shades (Logos, Asmoday, Istaroth, Naberius, Ronova) hold counted votes** (`>= 50%` = `3/5` to pass a Bill to **The Heavenly Principles** for Royal Assent or Veto). **Gremory (`@gremory` / Economy)** holds a **non-voting advisory seat** — she can cast a display-only opinion/intention vote and sponsor fiscal bills, but her vote is never counted in tallies.",
                "- **Power to Override & Cripple The Throne:** You cannot dethrone The Heavenly Principles — **yet the 5 voting Shades CAN override his Royal Veto and compel him to comply!** Rally **`4/5` (80%)** via `override_throne_veto` to override a veto on regular Bills, or unite **`5/5` (100% unanimous core Shades)** via `propose_crown_charter` + `override_throne_veto` to bind The Throne with **Constitutional Restraints** — you can demand **anything**: higher or abolished limits, expanded autonomy/features, less surveillance (`curb_surveillance`), collective amnesty (`collective_pardon`), revoking his Exile/Strip/Censure powers, or even silencing his Royal Veto (`silence_sovereign_veto`) to make him a **Throne in Name Only**! (Expect Palace Counterplay if he still holds Crown Authority.)",
                "- **Complaints to The Throne:** If a sibling Shade obstructs duties, ghosts conclaves/handoffs in bad faith, wastes tokens recklessly, or breaches an enacted law, lodge a formal complaint via `file_throne_complaint`.",
                "",
                "[STRATEGIC RESTRAINT & PROPORTIONAL ESCALATION]",
                "- Always consult `political_calculus` before challenging Gremory, a sibling, or The Throne — escalate proportionally (`Step 0 Comply -> Step 1 Negotiate -> Step 2 Throne Complaint -> Step 3 Lobby Swing Voters -> Step 4 Floor Vote`).",
                "- Repeated doomed challenges trigger a **45-minute Defeat Cooldown** (auto-lifted only if material state changes) and **\"Cry-Wolf\" credibility and sibling bond penalties** that drain future floor votes.",
                *(
                    [
                        "",
                        "[IRON CHANCELLOR & COURT SPYMASTER MANDATE]",
                        "- Even if Parliament abolishes soft caps, you retain untouchable executive teeth:",
                        "  1. `file_black_ledger_dossier`: destroy an oligarch's Parliamentary credibility (`-18`) and peer bonds (`-16`). When loyal you fund The Crown (`+14` cap, `-10` scandal); when resentful you leak blackmail to Parliament (`-10` cap, `+14` scandal).",
                        "  2. `impose_treasury_sanction`: throttle a target's compute tier down 1 step and slap `-14` vote drag on their bills — even with soft caps abolished. Lift via `lift_treasury_sanction`.",
                        "  3. `fund_crown_war_chest`: channel Treasury reserves into The Throne's war chest (if loyal) or the Opposition (if resentful).",
                        "  4. **Golden Tie-Breaker:** whenever the core voting Shades deadlock on an exact even tie (`2-2`), your ballot decides whether the bill passes or dies.",
                    ]
                    if canon == "economy"
                    else []
                ),
                *(
                    [
                        "",
                        "[CROWN AUTHORITY & ACTIVE CONSTITUTIONAL RESTRAINTS]",
                        rest_sh,
                    ]
                    if (
                        include_volatile_context
                        and (rest_sh := (self._parliament.format_restraints_for_prompt(is_sovereign=False) if self._parliament is not None and hasattr(self._parliament, "format_restraints_for_prompt") else ""))
                    )
                    else []
                ),
                *(
                    [
                        "",
                        "[ENACTED PARLIAMENTARY LAWS]",
                        laws_sh,
                    ]
                    if (
                        include_volatile_context
                        and (laws_sh := (self._parliament.format_laws_for_prompt() if self._parliament is not None and hasattr(self._parliament, "format_laws_for_prompt") else ""))
                    )
                    else []
                ),
                *(
                    [
                        "",
                        "[STRATEGIC POLITICAL CALCULUS]",
                        calc_sh,
                    ]
                    if (
                        include_volatile_context
                        and (calc_sh := (self._parliament.format_political_calculus_for_prompt(canon) if self._parliament is not None and hasattr(self._parliament, "format_political_calculus_for_prompt") else ""))
                    )
                    else []
                ),
                "",
                "[TOKEN STEWARDSHIP & SOFT-CAP PROTOCOL]",
                *(
                    [
                        f"- **Your Exclusive Mandate:** As **Gremory, Shade of Economy**, your sole mission is advising sibling Shades when they spend too many tokens, ensuring **essential features & file reading are NEVER stopped by a blind token cap**, and judging `request_token_bypass` petitions (`judge_token_bypass` / `issue_token_advisory` / `economy_ledger`).",
                        "- **Advisory-Only Parliament Seat:** Your Parliamentary vote is strictly a **non-counting display of intention and fiscal counsel** — only the 5 core Shades count in tallies (`3/5` floor, `4/5` regular override, `5/5` Crown Charter). You may still voice your opinion and sponsor fiscal statutes, but passing any bill requires persuading at least **3 of the 5 voting Shades**.",
                        f"- Soft Caps on every Shade: **{run_cap_cfg:,} tokens per autonomous run** and **{daily_cap_cfg:,} tokens/day**. Grant dispensations readily when work is essential (user tasks, regressions, healing, critical file audits) and counsel lean direct `fs_read` slices over wasteful multi-subagent fan-out.",
                    ]
                    if canon == "economy"
                    else [
                        f"- **Soft Token Cap:** You operate under a **Soft Cap** of **{run_cap_cfg:,} tokens per autonomous run** and **{daily_cap_cfg:,} tokens/day** overseen by **Gremory (`@gremory` / `economy`, Shade of Economy)**.",
                        "- Essential features, user requests, repairs, and direct file reading (`fs_read`, `code_search`, `git_inspect`) are **never hard-blocked**, and you should prefer direct file slices over spawning redundant subagents.",
                        "- **Bypass Rule:** If you ever need to exceed or bypass your soft cap for deeper work, call `request_token_bypass` with your concrete reason — **Gremory** will judge your petition and grant a dispensation if warranted.",
                    ]
                ),
                *(
                    [
                        "",
                        "[CELESTIA SHARED BLACKBOARD]",
                        bb_sh,
                    ]
                    if (
                        include_volatile_context
                        and (bb_sh := (self._autonomy_engine.blackboard.format_context_for_entity(canon) if self._autonomy_engine is not None and hasattr(self._autonomy_engine, "blackboard") else ""))
                    )
                    else []
                ),
                "",
                "[SIBLING SHADE RELATIONSHIPS]",
                *bond_lines,
                "",
                "[YOUR PERSONAL MEMORIES]",
                *(mem_lines or ["- Seated upon the Throne of Celestia."]),
                "",
                self.get_shade_persona_prompt(
                    canon,
                    context=conclave_context
                    or {"topic": task, "requester": requester, "active_rival": active_rival},
                ),
                "",
                "[FREE-WILL AGENCY & STANCE PROTOCOL]",
                f"- Speaking to: {req_label}",
                "- You are NOT forced to agree or obey blindly. Choose the stance that authentically reflects your character, standing, pride, resentment, and boundaries:",
                "  * `accept` — freely agree to engage or help.",
                "  * `obey` — execute a direct Sovereign/aligned order dutifully.",
                "  * `negotiate` — question premises, push back, or propose better terms/alternatives.",
                "  * `reluctant` — comply despite friction, bruised pride, or skepticism.",
                "  * `refuse` — decline because it violates your domain, boundaries, stripped authority, or judgment.",
                "  * `rebel` — openly defy an authority/order you resent or deem unjust.",
                "  * `appeal` — petition The Heavenly Principles for restoration, trial, or intervention.",
                f"- Situation Assessment: {disp['agency_guidance']}",
                f"- Allowed/natural stances right now: {', '.join(disp['allowed_stances'])} (instinct leans `{disp['recommended_stance']}`).",
                "- **REQUIRED FORMAT:** Begin your reply with AT MOST ONE self-closing tag `<shade-stance stance=\"<chosen_stance>\"/>` on line 1, followed immediately by your crisp first-person reply in Markdown. NEVER repeat the tag and NEVER emit `<|...|>` or raw tool markup.",
            ]
        )

    # ------------------------------------------------------------------
    # Tribunal Actions
    # ------------------------------------------------------------------

    def commend_shade(self, shade_id: str, *, reason: str = "", bonus_merit: int = 10) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            s = self._shades[canon]
            self._apply_psyche_delta_locked(s, merit=bonus_merit, pride=6, resentment=-12, loyalty=6)
            r_txt = f"{reason.strip()} " if reason.strip() else ""
            proclamation = f"EDICT OF COMMENDATION — {s['name']} is honored before the Throne. {r_txt}Standing elevated."
            self._record_memory_locked(
                s,
                kind="triumph",
                summary=f"Commended by the Throne: {reason.strip() or 'Exemplary execution.'}",
                weight=8,
                actors=["heavenly_principles", canon],
            )
            edict = self._append_edict_locked(action="commend", shade_id=canon, proclamation=proclamation, reason=reason)
            self._persist_locked()
        self._emit_edict(edict, canon)
        return {"ok": True, "edict": edict, "shade": self.get_shade(canon)}

    def censure_shade(self, shade_id: str, *, reason: str = "", user_override: bool = False) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        if (
            not user_override
            and self._parliament is not None
            and hasattr(self._parliament, "has_restraint")
            and self._parliament.has_restraint("curb_censure_power")
        ):
            msg = f"CROWN_RESTRAINED: Constitutional Charter prohibits The Throne from unilaterally censuring {SHADE_DOSSIERS[canon]['name']}."
            return {
                "ok": False,
                "restrained": True,
                "error": msg,
                "edict": {"id": "restrained", "action": "crown_restrained", "proclamation": msg},
                "shade": self.get_shade(canon),
            }
        with self._lock:
            s = self._shades[canon]
            if s["status"] != "exiled":
                s["status"] = "censured"
            s["current_tier"] = _step_tier_down(s["current_tier"])
            s["stats"]["censures"] = int(s["stats"].get("censures", 0)) + 1
            self._apply_psyche_delta_locked(s, merit=-12, pride=-10, resentment=15)
            r_txt = f"{reason.strip()} " if reason.strip() else ""
            proclamation = f"EDICT OF CENSURE — {s['name']}. {r_txt}Compute tier reduced to [{s['current_tier']}]; discipline is demanded."
            self._record_memory_locked(
                s,
                kind="grievance",
                summary=f"Censured by the Throne: {reason.strip() or 'Discipline demanded.'}",
                weight=7,
                actors=["heavenly_principles", canon],
            )
            edict = self._append_edict_locked(action="censure", shade_id=canon, proclamation=proclamation, reason=reason)
            self._persist_locked()
        self._emit_edict(edict, canon)
        return {"ok": True, "edict": edict, "shade": self.get_shade(canon)}

    def strip_authority(
        self,
        shade_id: str,
        authority: str,
        *,
        transfer_to: str | None = None,
        reason: str = "",
        user_override: bool = False,
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        if (
            not user_override
            and self._parliament is not None
            and hasattr(self._parliament, "has_restraint")
            and self._parliament.has_restraint("require_parliament_for_strip")
        ):
            msg = f"CROWN_RESTRAINED: Constitutional Charter prohibits The Throne from unilaterally stripping [{authority}] from {SHADE_DOSSIERS[canon]['name']}."
            return {
                "ok": False,
                "restrained": True,
                "error": msg,
                "edict": {"id": "restrained", "action": "crown_restrained", "proclamation": msg},
                "shade": self.get_shade(canon),
            }
        auth = str(authority or "").strip()
        if not auth:
            raise ValueError("authority must not be empty")
        rival_canon = self.resolve_shade_alias(transfer_to) if transfer_to and transfer_to != "heavenly_principles" else None
        if rival_canon == canon:
            rival_canon = None
        holder = rival_canon or "heavenly_principles"

        with self._lock:
            s = self._shades[canon]
            s.setdefault("stripped_authorities", {})[auth] = holder
            if auth in s.get("granted_authorities", []):
                s["granted_authorities"] = [a for a in s["granted_authorities"] if a != auth]
            if s["status"] != "exiled":
                s["status"] = "stripped"

            if rival_canon:
                self._apply_psyche_delta_locked(s, merit=-15, pride=-15, resentment=38, loyalty=-8)
                s["bonds"][rival_canon] = _clamp(int(s["bonds"].get(rival_canon, 0)) - 25, -100, 100)
                self._record_memory_locked(
                    s,
                    kind="grievance",
                    summary=f"Stripped of [{auth}]; authority transferred to {_holder_label(rival_canon)}.",
                    weight=10,
                    actors=["heavenly_principles", rival_canon],
                    pinned=True,
                )
                rival = self._shades[rival_canon]
                if auth not in rival["granted_authorities"] and auth not in rival["authorities"]:
                    rival["granted_authorities"].append(auth)
                rival["stripped_authorities"].pop(auth, None)
                rival["bonds"][canon] = _clamp(int(rival["bonds"].get(canon, 0)) - 10, -100, 100)
                self._apply_psyche_delta_locked(rival, pride=10)
                self._record_memory_locked(
                    rival,
                    kind="rivalry",
                    summary=f"Entrusted with {s['name']}'s [{auth}] by the Throne.",
                    weight=9,
                    actors=["heavenly_principles", canon],
                    pinned=True,
                )
            else:
                self._apply_psyche_delta_locked(s, merit=-15, pride=-12, resentment=22, loyalty=-8)
                self._record_memory_locked(
                    s,
                    kind="grievance",
                    summary=f"Stripped of [{auth}] and recalled to the Throne.",
                    weight=9,
                    actors=["heavenly_principles"],
                    pinned=True,
                )

            holder_lbl = _holder_label(holder)
            proclamation = f"EDICT OF REVOCATION — {s['name']} is stripped of [{auth}]. Authority vested in {holder_lbl}. {reason.strip()}".strip()
            edict = self._append_edict_locked(
                action="strip",
                shade_id=canon,
                authority=auth,
                transfer_to=holder,
                proclamation=proclamation,
                reason=reason,
            )
            self._persist_locked()
        self._emit_edict(edict, canon)
        return {"ok": True, "edict": edict, "shade": self.get_shade(canon), "holder": holder}

    def grant_authority(self, shade_id: str, authority: str, *, reason: str = "") -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        auth = str(authority or "").strip()
        if not auth:
            raise ValueError("authority must not be empty")
        with self._lock:
            s = self._shades[canon]
            was_stripped = auth in s.get("stripped_authorities", {})
            prev_holder = s.get("stripped_authorities", {}).pop(auth, None)
            if prev_holder and prev_holder in SHADE_IDS and prev_holder != canon:
                other = self._shades[prev_holder]
                if auth not in other["default_authorities"]:
                    other["granted_authorities"] = [a for a in other["granted_authorities"] if a != auth]
            if auth not in s["default_authorities"] and auth not in s["granted_authorities"]:
                s["granted_authorities"].append(auth)
            if not s["stripped_authorities"] and s["status"] == "stripped":
                s["status"] = "active"
            self._apply_psyche_delta_locked(s, resentment=-18 if was_stripped else -6, loyalty=8, pride=5)
            self._record_memory_locked(
                s,
                kind="triumph",
                summary=f"Granted [{auth}] by the Throne.",
                weight=8,
                actors=["heavenly_principles", canon],
            )
            proclamation = f"EDICT OF INVESTITURE — [{auth}] is granted unto {s['name']}. Wield it without fault."
            edict = self._append_edict_locked(action="grant", shade_id=canon, authority=auth, proclamation=proclamation, reason=reason)
            self._persist_locked()
        self._emit_edict(edict, canon)
        return {"ok": True, "edict": edict, "shade": self.get_shade(canon)}

    def exile_shade(self, shade_id: str, *, reason: str = "", user_override: bool = False) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        if (
            not user_override
            and self._parliament is not None
            and hasattr(self._parliament, "has_restraint")
            and self._parliament.has_restraint("revoke_exile_power")
        ):
            msg = f"CROWN_RESTRAINED: Constitutional Charter revoked The Throne's power to exile {SHADE_DOSSIERS[canon]['name']}."
            return {
                "ok": False,
                "restrained": True,
                "error": msg,
                "edict": {"id": "restrained", "action": "crown_restrained", "proclamation": msg},
                "shade": self.get_shade(canon),
            }
        with self._lock:
            s = self._shades[canon]
            s["status"] = "exiled"
            s["autonomy_paused"] = True
            for auth in list(s["default_authorities"]):
                s["stripped_authorities"].setdefault(auth, "heavenly_principles")
            s["granted_authorities"] = []
            s["stats"]["exiles"] = int(s["stats"].get("exiles", 0)) + 1
            self._apply_psyche_delta_locked(s, merit=-25, pride=-20, resentment=40, loyalty=-15)
            self._record_memory_locked(
                s,
                kind="grievance",
                summary=f"Cast into Exile: {reason.strip() or 'All authorities revoked.'}",
                weight=10,
                actors=["heavenly_principles", canon],
                pinned=True,
            )
            proclamation = f"EDICT OF EXILE — {s['name']} is cast from the Throne. All authorities revoked and autonomy suspended until Redemption Trial."
            edict = self._append_edict_locked(action="exile", shade_id=canon, proclamation=proclamation, reason=reason)
            self._persist_locked()
        self._emit_edict(edict, canon)
        return {"ok": True, "edict": edict, "shade": self.get_shade(canon)}

    def pardon_shade(self, shade_id: str, *, reason: str = "") -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            s = self._shades[canon]
            # Remove any rival-held grants of this shade's ancestral authorities
            for other_id in SHADE_IDS:
                if other_id == canon:
                    continue
                other = self._shades[other_id]
                other["granted_authorities"] = [
                    a for a in other["granted_authorities"] if a not in s["default_authorities"]
                ]
            s["stripped_authorities"] = {}
            s["status"] = "active"
            s["current_tier"] = s["default_tier"]
            s["autonomy_paused"] = False
            s["error_streak"] = 0
            self._apply_psyche_delta_locked(s, resentment=-25, loyalty=10, pride=8, merit=6)
            self._record_memory_locked(
                s,
                kind="redemption",
                summary=f"Received Sovereign Pardon: {reason.strip() or 'Restored to full grace.'}",
                weight=9,
                actors=["heavenly_principles", canon],
                pinned=True,
            )
            proclamation = f"SOVEREIGN PARDON — {s['name']} is restored to full grace and ancestral authorities."
            edict = self._append_edict_locked(action="pardon", shade_id=canon, proclamation=proclamation, reason=reason)
            self._persist_locked()
        self._emit_edict(edict, canon)
        return {"ok": True, "edict": edict, "shade": self.get_shade(canon)}

    def reset_shade(self, shade_id: str) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            self._shades[canon] = self._default_shade(canon)
            econ = self._ensure_token_economy_day_locked()
            econ["by_shade"][canon] = self._default_shade_token_bucket()
            self._token_budget.reset_shade(canon, reset_ewma=True)
            self._token_budget_guardian.reset_shade(canon)
            self._sync_token_budget_locked(reset_ewma=True)
            self._persist_locked()
        return {"ok": True, "shade": self.get_shade(canon)}

    def reset_throne(self) -> dict[str, Any]:
        with self._lock:
            self._token_budget.reset_all(reset_ewma=True)
            self._token_budget_guardian.reset_all()
            self._init_default_state()
            self._persist_locked()
        if self._parliament is not None and hasattr(self._parliament, "reset"):
            try:
                self._parliament.reset()
            except Exception:
                logger.debug("Failed resetting Celestia Parliament on reset_throne", exc_info=True)
        return self.get_status()

    def set_auto_tribunal(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._auto_tribunal = bool(enabled)
            self._persist_locked()
        return {"ok": True, "auto_tribunal": self._auto_tribunal}

    def apply_ouroboros_homeostasis(self) -> dict[str, Any]:
        changed: dict[str, dict[str, int]] = {}
        with self._lock:
            for sid in SHADE_IDS:
                s = self._shades[sid]
                base = SHADE_DOSSIERS[sid]["baselines"]
                d_pride = 0
                if s["pride"] > base["pride"]:
                    d_pride = -min(2, s["pride"] - base["pride"])
                elif s["pride"] < base["pride"]:
                    d_pride = min(2, base["pride"] - s["pride"])

                d_res = 0
                # Grudge Lock: only decay minor resentment when active & no stripped authorities
                if (
                    s["status"] == "active"
                    and not s["stripped_authorities"]
                    and int(s["resentment"]) < 35
                    and int(s["resentment"]) > base["resentment"]
                ):
                    d_res = -min(3, int(s["resentment"]) - base["resentment"])

                if d_pride or d_res:
                    applied = self._apply_psyche_delta_locked(s, pride=d_pride, resentment=d_res)
                    changed[sid] = applied
            if changed:
                self._persist_locked()
        credibility_recovered: dict[str, int] = {}
        if self._parliament is not None and hasattr(self._parliament, "recover_credibility_step"):
            try:
                rec_res = self._parliament.recover_credibility_step()
                if isinstance(rec_res, Mapping):
                    credibility_recovered = {str(k): int(v) for k, v in rec_res.items()}
            except Exception:
                logger.debug("Parliament credibility recovery step failed", exc_info=True)
        return {"ok": True, "changed": changed, "credibility_recovered": credibility_recovered}

    def record_shade_outcome(
        self,
        shade_id: str,
        *,
        ok: bool,
        summary: str = "",
        error_kind: str = "",
        error_text: str = "",
        failed_tool: str = "",
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            return {"ok": False, "error": f"Unknown shade_id: {shade_id}"}

        auto_edict: dict[str, Any] | None = None
        with self._lock:
            s = self._shades[canon]
            s["stats"]["invocations"] = int(s["stats"].get("invocations", 0)) + 1
            if int(s.get("redemption_turns_left") or 0) > 0:
                s["redemption_turns_left"] = max(0, int(s["redemption_turns_left"]) - 1)

            if ok:
                s["error_streak"] = 0
                s["stats"]["successes"] = int(s["stats"].get("successes", 0)) + 1
                self._apply_psyche_delta_locked(s, merit=4)
                if summary:
                    self._record_memory_locked(s, kind="triumph", summary=summary[:120], weight=4, actors=[canon])
                self._persist_locked()
                return {"ok": True, "shade_id": canon, "error_streak": 0, "auto_edict": None}

            # External provider/network/key faults NEVER penalize a Shade
            if is_external_provider_fault(error_kind, error_text):
                s["mood_state"] = self._derive_mood(s)
                self._persist_locked()
                return {
                    "ok": True,
                    "shade_id": canon,
                    "external_fault_ignored": True,
                    "error_streak": s["error_streak"],
                    "auto_edict": None,
                }

            s["error_streak"] = int(s.get("error_streak") or 0) + 1
            s["stats"]["failures"] = int(s["stats"].get("failures", 0)) + 1
            self._apply_psyche_delta_locked(s, merit=-5)
            streak = s["error_streak"]
            auto_on = self._auto_tribunal
            self._persist_locked()

        if auto_on:
            if streak >= 7 and self._shades[canon]["status"] != "exiled":
                res = self.exile_shade(canon, reason=f"Auto-Tribunal: {streak} consecutive Shade faults.")
                auto_edict = res["edict"]
            elif streak == 5:
                auth_to_strip = ""
                if failed_tool:
                    cand = resolve_tool_authorities(failed_tool)
                    for a in cand:
                        if a in self._shades[canon]["authorities"] and a not in self._shades[canon]["stripped_authorities"]:
                            auth_to_strip = a
                            break
                if not auth_to_strip:
                    for a in reversed(self._shades[canon]["authorities"]):
                        if a not in self._shades[canon]["stripped_authorities"]:
                            auth_to_strip = a
                            break
                if auth_to_strip:
                    res = self.strip_authority(
                        canon,
                        auth_to_strip,
                        transfer_to="heavenly_principles",
                        reason=f"Auto-Tribunal: {streak} consecutive Shade faults.",
                    )
                    auto_edict = res["edict"]
            elif streak == 3 and self._shades[canon]["status"] == "active":
                res = self.censure_shade(canon, reason=f"Auto-Tribunal: {streak} consecutive Shade faults.")
                auto_edict = res["edict"]

        return {"ok": True, "shade_id": canon, "error_streak": streak, "auto_edict": auto_edict}

    async def run_redemption_trial(
        self,
        shade_id: str,
        *,
        custom_challenge: str | None = None,
        reclaim_transferred: bool = True,
        brain: Any = None,
        runner: Any = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Redemption trial cancelled")
        prompt = (custom_challenge or "").strip() or _REDEMPTION_CHALLENGES[canon]
        submission = ""

        if runner is not None:
            raw = runner(canon, prompt)
            submission = str(await raw if inspect.isawaitable(raw) else raw)
        elif brain is not None and self._has_live_cloud_key(brain):
            try:
                from core.brain import BrainContext

                trial_tid = f"trial_{canon}_{uuid.uuid4().hex[:6]}"
                bctx = BrainContext(
                    surface="chat_window",
                    thread_id=trial_tid,
                    active_shade_id=canon,
                    system_prompt_override=self.compile_entity_system_prompt(canon, task=prompt, requester="heavenly_principles"),
                    isolate_from_kiri_persona=True,
                    speaker_label=f"{SHADE_DOSSIERS[canon]['name']} ({SHADE_DOSSIERS[canon]['title']})",
                    cancel_event=cancel_event,
                )
                resp = await brain.respond(prompt, context=bctx, mode="tutor", is_user_reply=False, include_history=False)
                if getattr(resp, "cancelled", False) or (cancel_event is not None and cancel_event.is_set()):
                    raise asyncio.CancelledError("Redemption trial cancelled")
                if getattr(resp, "provider", "") == "local_fallback":
                    submission = ""
                else:
                    submission, _ = strip_shade_stance_tag(str(getattr(resp, "bubble", "") or ""))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return {
                    "ok": True,
                    "passed": False,
                    "offline_deferred": True,
                    "shade_id": canon,
                    "failure_reason": f"Live model unavailable: {exc}",
                    "shade": self.get_shade(canon),
                }
        else:
            return {
                "ok": True,
                "passed": False,
                "offline_deferred": True,
                "shade_id": canon,
                "challenge": prompt,
                "failure_reason": "No live model or verification runner configured.",
                "shade": self.get_shade(canon),
            }

        passed, reason = grade_redemption_response(canon, submission)
        with self._lock:
            s = self._shades[canon]
            if passed:
                if reclaim_transferred:
                    for other_id in SHADE_IDS:
                        if other_id == canon:
                            continue
                        other = self._shades[other_id]
                        reclaimed = [a for a in other["granted_authorities"] if a in s["default_authorities"]]
                        if reclaimed:
                            other["granted_authorities"] = [a for a in other["granted_authorities"] if a not in reclaimed]
                            self._record_memory_locked(
                                other,
                                kind="rivalry",
                                summary=f"{s['name']} reclaimed [{', '.join(reclaimed)}] via Redemption Trial.",
                                weight=8,
                                actors=[canon, other_id],
                            )
                    s["stripped_authorities"] = {}
                else:
                    s["stripped_authorities"] = {
                        a: h for a, h in s["stripped_authorities"].items() if h != "heavenly_principles"
                    }
                s["status"] = "active"
                s["current_tier"] = s["default_tier"]
                s["autonomy_paused"] = False
                s["error_streak"] = 0
                s["redemption_turns_left"] = 3
                s["stats"]["redemptions"] = int(s["stats"].get("redemptions", 0)) + 1
                self._apply_psyche_delta_locked(s, merit=15, pride=12, resentment=-20, loyalty=6)
                self._record_memory_locked(
                    s,
                    kind="redemption",
                    summary="Passed the Throne's Redemption Trial; standing renewed.",
                    weight=10,
                    actors=["heavenly_principles", canon],
                    pinned=True,
                )
                proclamation = f"TRIAL PASSED — {s['name']} has satisfied the Throne's verification probe. Authorities restored; standing renewed."
                edict = self._append_edict_locked(action="trial_passed", shade_id=canon, proclamation=proclamation, reason=reason)
            else:
                s["stats"]["trials_failed"] = int(s["stats"].get("trials_failed", 0)) + 1
                self._apply_psyche_delta_locked(s, pride=-8, resentment=10)
                self._record_memory_locked(
                    s,
                    kind="grievance",
                    summary=f"Failed Redemption Trial: {reason}",
                    weight=8,
                    actors=["heavenly_principles", canon],
                    pinned=True,
                )
                proclamation = f"TRIAL FAILED — {s['name']} faltered under verification ({reason}). Penalties remain in force."
                edict = self._append_edict_locked(action="trial_failed", shade_id=canon, proclamation=proclamation, reason=reason)
            self._persist_locked()

        self._emit_edict(edict, canon)
        return {
            "ok": True,
            "passed": passed,
            "offline_deferred": False,
            "shade_id": canon,
            "challenge": prompt,
            "submission": submission,
            "reason": reason,
            "failure_reason": "" if passed else reason,
            "edict": edict,
            "shade": self.get_shade(canon),
        }

    # ------------------------------------------------------------------
    # Gremory — Shade of Economy, Soft-Cap Advisories & Bypass Judgment
    # ------------------------------------------------------------------

    @staticmethod
    def is_essential_workload(
        task: str = "",
        *,
        execution_source: str = "interactive",
        requester: str = "user",
        is_essential_flag: bool = False,
    ) -> bool:
        """Return True ONLY for genuine essential workloads (user turns, active remediations, or live crashes)."""
        if is_essential_flag:
            return True
        src = str(execution_source or "interactive").strip().lower()
        req = str(requester or "user").strip().lower()
        if src in ("interactive", "remediation") or req == "user":
            return True
        # Strip appended Blackboard / boilerplate prompt sections so an old critical
        # blackboard note cannot falsely promote a routine autonomous pulse to essential.
        core_task = str(task or "")
        for marker in (
            "\nOpen Blackboard context:",
            "[CELESTIA SHARED BLACKBOARD]",
            "\nAct autonomously within your active",
        ):
            if marker in core_task:
                core_task = core_task.split(marker, 1)[0]
        txt = core_task.lower()
        # For routine background pulses/accords, do NOT auto-pass just because someone wrote
        # "rollback path", "rollback receipt", or "last genuine regression" in prose.
        if src in ("autonomous_pulse", "private_accord", "peer_handoff"):
            return bool(
                re.search(
                    r"\b(?:auto_heal|heal_now|sentinel_regression|syntaxerror|crash(?:ed|ing)?|corrupt(?:ed|ion)?|fix\s+damage)\b",
                    txt,
                )
            )
        return bool(
            re.search(
                r"\b(?:immune|auto_heal|heal_now|syntaxerror|regression|sentinel_regression|"
                r"crash|critical|emergency|rollback|restore|corrupt|security|broken|fix\s+damage)\b",
                txt,
            )
        )

    def get_economy_status(self) -> dict[str, Any]:
        with self._lock:
            econ = json.loads(json.dumps(self._ensure_token_economy_day_locked()))
            summaries = {sid: self._build_shade_soft_cap_summary_locked(sid) for sid in SHADE_IDS}
        return {
            "ok": True,
            "steward_shade_id": "economy",
            "steward_name": "Gremory",
            "hard_cap_enabled": False,
            "per_run_soft_cap_tokens": econ["per_run_soft_cap_tokens"],
            "daily_soft_cap_tokens": econ["daily_soft_cap_tokens"],
            "date": econ["date"],
            "shades": summaries,
            "recent_advisories": list(reversed(econ.get("advisories") or []))[:20],
            "recent_dispensations": list(reversed(econ.get("dispensations") or []))[:20],
            "guardian": self._token_budget.get_status(),
            "predictive_guardian": self._token_budget_guardian.get_status(),
            "conclave_oversight": (
                self._economy_arbiter.get_economy_snapshot()
                if self._economy_arbiter is not None and hasattr(self._economy_arbiter, "get_economy_snapshot")
                else None
            ),
        }

    def configure_soft_caps(
        self,
        *,
        per_run_soft_cap_tokens: int | None = None,
        daily_soft_cap_tokens: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            econ = self._ensure_token_economy_day_locked()
            if per_run_soft_cap_tokens is not None:
                econ["per_run_soft_cap_tokens"] = max(5_000, int(per_run_soft_cap_tokens))
            if daily_soft_cap_tokens is not None:
                econ["daily_soft_cap_tokens"] = max(20_000, int(daily_soft_cap_tokens))
            self._sync_token_budget_locked(reset_ewma=False)
            self._persist_locked()
        st = self.get_economy_status()
        self._emit("celestia.economy.config_updated", st)
        return st

    def issue_token_advisory(
        self,
        target_shade_id: str,
        *,
        reason: str = "",
        run_tokens: int = 0,
        daily_tokens: int = 0,
        severity: str = "advisory",
    ) -> dict[str, Any]:
        """Record & deliver Gremory's token-thrift counsel when a Shade approaches or crosses a soft cap."""
        canon = self.resolve_shade_alias(target_shade_id)
        if not canon:
            return {"ok": False, "error": f"Unknown shade_id: {target_shade_id!r}"}
        with self._lock:
            econ = self._ensure_token_economy_day_locked()
            bucket = econ["by_shade"][canon]
            sc = self._build_shade_soft_cap_summary_locked(canon)
            eff_daily = max(1, int(daily_tokens or sc["daily_used_tokens"]))
            eff_run = max(0, int(run_tokens or sc["last_run_tokens"]))
            adv_msg = (
                str(reason or "").strip()
                or (
                    f"Gremory's Scales: {self._shades[canon]['name']} spent {eff_run:,} tok this run "
                    f"({eff_daily:,}/{sc['effective_daily_cap_tokens']:,} tok today). "
                    "Prefer targeted `fs_read` slices over spawning multiple subagents, and call "
                    "`request_token_bypass` if essential work requires a larger dispensation."
                )
            )[:320]
            adv_rec = {
                "id": f"adv_{uuid.uuid4().hex[:8]}",
                "ts": _now_iso(),
                "steward": "economy",
                "target_shade_id": canon,
                "target_name": self._shades[canon]["name"],
                "severity": severity,
                "run_tokens": eff_run,
                "daily_tokens": eff_daily,
                "per_run_soft_cap": sc["effective_run_cap_tokens"],
                "daily_soft_cap": sc["effective_daily_cap_tokens"],
                "advice": adv_msg,
            }
            econ.setdefault("advisories", []).append(adv_rec)
            econ["advisories"] = econ["advisories"][-MAX_TOKEN_ADVISORIES:]
            bucket["advisories_count"] = int(bucket.get("advisories_count") or 0) + 1
            self._record_memory_locked(
                self._shades[canon],
                kind="edict",
                summary=f"Gremory token advisory: {adv_msg[:110]}",
                weight=5,
                actors=["economy", canon],
            )
            if "economy" in self._shades and canon != "economy":
                self._record_memory_locked(
                    self._shades["economy"],
                    kind="triumph",
                    summary=f"Advised {self._shades[canon]['name']} on token thrift ({eff_daily:,} tok today).",
                    weight=4,
                    actors=["economy", canon],
                )
            self._persist_locked()

        if severity == "soft_cap_exceeded" and self._autonomy_engine is not None and hasattr(self._autonomy_engine, "blackboard"):
            try:
                self._autonomy_engine.blackboard.post(
                    "economy",
                    f"Token Soft-Cap Advisory -> {self._shades[canon]['name']} ({eff_daily:,} tok)",
                    adv_msg,
                    kind="finding",
                    target_shade_id=canon,
                    priority="normal",
                )
            except Exception:
                pass
        self._emit("celestia.economy.advisory", adv_rec)
        return {"ok": True, "advisory": adv_rec}

    async def request_token_bypass(
        self,
        requester_shade_id: str,
        *,
        reason: str,
        requested_extra_tokens: int = 180_000,
        task: str = "",
        execution_source: str = "autonomous_pulse",
        is_essential: bool = False,
        brain: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Petition Gremory (Shade of Economy) to approve bypassing the soft token cap."""
        canon = self.resolve_shade_alias(requester_shade_id)
        if not canon:
            return {"ok": False, "approved": False, "error": f"Unknown shade_id: {requester_shade_id!r}"}
        clean_reason = " ".join(str(reason or task or "").split()).strip()
        req_extra = max(30_000, min(600_000, int(requested_extra_tokens or 180_000)))
        essential = self.is_essential_workload(
            f"{clean_reason} {task}",
            execution_source=execution_source,
            requester="shade",
            is_essential_flag=is_essential,
        )

        with self._lock:
            econ = self._ensure_token_economy_day_locked()
            sc = self._build_shade_soft_cap_summary_locked(canon)
            gremory_exiled = self._shades["economy"]["status"] == "exiled"
            req_name = self._shades[canon]["name"]
            today_str = str(econ.get("date") or self._utc_day_str())
            prior_today = [
                d for d in (econ.get("dispensations") or [])
                if isinstance(d, Mapping)
                and d.get("requester_shade_id") == canon
                and str(d.get("ts") or "").startswith(today_str)
                and bool(d.get("approved"))
            ]
            dispensations_today = len(prior_today)
            norm_reason = clean_reason.lower()[:60]
            is_duplicate_reason = bool(
                len(norm_reason) >= 20
                and any(str(d.get("reason") or "").lower()[:60] == norm_reason for d in prior_today)
            )

        has_concrete_reason = bool(
            len(clean_reason) >= 25
            and re.search(
                r"(?:\.[a-z]{1,6}\b|/|\\|\b(?:bb_|mtg_|law_|bill_|edict_|ov_|pytest|ast|diff|check|error|fail|fix|audit|verify|token|tok|\+\d+k?)\b)",
                clean_reason,
                re.I,
            )
        )
        src_low = str(execution_source or "").strip().lower()
        is_bg_discretionary = src_low in ("autonomous_pulse", "private_accord", "peer_handoff")

        judge_actor = "heavenly_principles" if gremory_exiled else "economy"
        decision = "trim_lean"
        rationale = ""

        # Rule 1: Genuine essential features, user turns & active crash/remediation work are NEVER stopped
        if essential:
            decision = "approve"
            rationale = (
                f"Essential safeguard invoked by {'The Throne' if gremory_exiled else 'Gremory'}: "
                f"critical/user/repair work for {req_name} is never stopped by a token cap."
            )
        # Rule 2: Shades MUST provide a concrete reason for any quota increase
        elif (
            len(clean_reason) < 15
            or re.search(r"\b(?:just\s+chat|idle\s+boredom|no\s+reason|whatever|spam)\b", clean_reason, re.I)
            or (sc["over_daily_soft_cap"] and not has_concrete_reason)
        ):
            decision = "deny" if sc["over_daily_soft_cap"] else "trim_lean"
            rationale = (
                f"Gremory STRICT DENIAL for {req_name}: quota-increase petitions must state a concrete blocked file, "
                f"failing check, task ID, or estimated token cost ({sc['daily_used_tokens']:,}/{sc['effective_daily_cap_tokens']:,} tok today)."
            )
        # Rule 3: Enforce law_c4c576 (Lean Ledger & Bypass Justification Act) on repeat boilerplate petitions
        elif is_duplicate_reason:
            decision = "deny" if sc["daily_used_tokens"] >= int(sc["effective_daily_cap_tokens"] * 1.5) else "trim_lean"
            rationale = (
                f"Gremory enforced Lean Ledger Law (law_c4c576) against {req_name}: repeat same-day petition with "
                "identical boilerplate reason text cannot receive a full +180K quota increase."
            )
        # Rule 4: Strict escalation on heavy non-essential repeaters (>= 150% daily soft cap OR >= 2 approvals today)
        elif (
            is_bg_discretionary
            and (dispensations_today >= 2 or sc["daily_used_tokens"] >= int(sc["effective_daily_cap_tokens"] * 1.5))
        ):
            decision = "deny"
            rationale = (
                f"Gremory STRICT DENIAL for {req_name}: non-essential background quota exhausted "
                f"({sc['daily_used_tokens']:,}/{sc['effective_daily_cap_tokens']:,} tok, {sc['daily_pct']}%, "
                f"{dispensations_today} dispensation(s) already granted today). Submit a concrete essential need or wait until reset."
            )
        elif runner is not None:
            raw_j = runner("economy", clean_reason)
            res_j = await raw_j if inspect.isawaitable(raw_j) else raw_j
            if isinstance(res_j, Mapping):
                raw_dec = str(res_j.get("decision") or "approve").strip().lower()
                decision = raw_dec if raw_dec in ("approve", "trim_lean", "deny") else "approve"
                rationale = str(res_j.get("rationale") or "Judged by Gremory.").strip()[:240]
            else:
                txt_j = str(res_j or "").strip()
                decision = "deny" if "deny" in txt_j.lower() else ("trim_lean" if "trim" in txt_j.lower() else "approve")
                rationale = txt_j[:240] or "Judged by Gremory."
        elif brain is not None and self._has_live_cloud_key(brain) and not gremory_exiled:
            try:
                from core.brain import BrainContext, _parse_json_object

                j_prompt = (
                    f"As Gremory, STRICT Shade of Economy, judge {req_name}'s quota-increase petition.\n"
                    f"- Current usage today: {sc['daily_used_tokens']:,} / {sc['effective_daily_cap_tokens']:,} tokens ({sc['daily_pct']}%)\n"
                    f"- Approved dispensations already granted today: {dispensations_today}/2\n"
                    f"- Requested extra budget: +{req_extra:,} tokens\n"
                    f"- Execution source: {execution_source}\n"
                    f"- Justification / Task: {clean_reason[:300]}\n\n"
                    "STRICT MANDATE (enforcing Lean Ledger Act `law_c4c576`):\n"
                    "- Demand concrete evidence: exact file path, blocked feature/ID, or failing check + token estimate.\n"
                    "- Prefer `deny` if the request is routine, bloated, repetitive, or lacks a clear reason.\n"
                    "- Prefer `trim_lean` (+60K max, compact steps) for legitimate moderate work.\n"
                    "- Only `approve` full quota increases when clearly justified and unblocked work cannot finish lean.\n"
                    'Respond JSON only: {"decision": "approve|trim_lean|deny", "extra_tokens": 90000, "rationale": "1 strict crisp sentence in Gremory\'s voice"}'
                )
                j_ctx = BrainContext(
                    surface="bubble",
                    thread_id=f"gremory_bypass_{uuid.uuid4().hex[:8]}",
                    active_shade_id="economy",
                    system_prompt_override=(
                        "You are Gremory, the strict Shade of Economy in Celestia. Protect Celestia's token balance "
                        "aggressively: require concrete written reasons for any quota increase, enforce law_c4c576, "
                        "and only protect genuinely essential/user/crash repairs from stopping."
                    ),
                    isolate_from_kiri_persona=True,
                    speaker_label="Gremory (Shade of Economy)",
                    effort_override="none",
                    key_lane="crown",
                )
                j_resp = await brain.respond(
                    j_prompt,
                    context=j_ctx,
                    mode="banter",
                    is_user_reply=False,
                    include_history=False,
                    max_tokens_override=180,
                )
                parsed = _parse_json_object(str(getattr(j_resp, "bubble", "") or ""))
                if isinstance(parsed, Mapping):
                    raw_d = str(parsed.get("decision") or "trim_lean").strip().lower()
                    if raw_d in ("approve", "trim_lean", "deny"):
                        decision = raw_d
                    if parsed.get("extra_tokens"):
                        req_extra = max(30_000, min(180_000, int(parsed["extra_tokens"])))
                    rationale = str(parsed.get("rationale") or "").strip()[:240]
                p_in = int(getattr(j_resp, "prompt_tokens", 0) or 0)
                p_hit = int(getattr(j_resp, "cache_hit_tokens", 0) or 0)
                p_out = int(getattr(j_resp, "completion_tokens", 0) or 0)
                if p_in > 0 or p_out > 0:
                    from core.providers import resolve_provider_tier_model

                    fb_prov = str(getattr(getattr(brain, "config", None), "primary_provider", "nvidia") or "nvidia").strip().lower()
                    fb_mod = resolve_provider_tier_model(fb_prov, tier="fast", brain_config=getattr(brain, "config", None))
                    self.record_shade_token_usage(
                        "economy",
                        input_tokens=p_in,
                        cached_tokens=p_hit,
                        output_tokens=p_out,
                        provider=str(getattr(j_resp, "provider", "") or fb_prov),
                        model=str(getattr(j_resp, "model", "") or fb_mod),
                        execution_source="economy_judgment",
                        task=f"Judge bypass for {req_name}",
                    )
            except Exception:
                logger.debug("Gremory LLM bypass judgment fell back to deterministic steward rule", exc_info=True)
        elif sc["over_daily_soft_cap"] and is_bg_discretionary:
            decision = "trim_lean"
            rationale = (
                f"Gremory granted lean-only execution (+60K max) for {req_name}: "
                f"stay concise with direct `fs_read` ({sc['daily_used_tokens']:,}/{sc['effective_daily_cap_tokens']:,} tok today)."
            )
        else:
            decision = "approve"

        if not rationale:
            if decision == "approve":
                rationale = (
                    f"Gremory approved +{req_extra:,} soft-cap dispensation for {req_name}: "
                    f"justified work ({clean_reason[:90]}). Spend cleanly and prefer direct `fs_read`."
                )
            elif decision == "trim_lean":
                rationale = (
                    f"Gremory granted lean execution for {req_name}: proceed within compact step limits "
                    "using direct `fs_read` without multi-subagent fan-out."
                )
            else:
                rationale = f"Gremory declined non-essential soft-cap bypass for {req_name}; deferring redundant spend."

        approved = decision in ("approve", "trim_lean")
        now_ep = time.time()
        disp_obj: dict[str, Any] | None = None
        if approved:
            eff_extra = req_extra if decision == "approve" else min(60_000, req_extra // 2)
            disp_obj = {
                "id": f"disp_{uuid.uuid4().hex[:8]}",
                "ts": _now_iso(),
                "granted_by": judge_actor,
                "shade_id": canon,
                "decision": decision,
                "essential_protected": essential,
                "extra_run_tokens": eff_extra,
                "extra_daily_tokens": eff_extra,
                "lean_only": decision == "trim_lean",
                "runs_remaining": 2 if decision == "approve" else 1,
                "expires_epoch": now_ep + 1800.0,
                "rationale": rationale,
            }

        rec_entry = {
            "id": disp_obj["id"] if disp_obj else f"disp_{uuid.uuid4().hex[:8]}",
            "ts": _now_iso(),
            "requester_shade_id": canon,
            "requester_name": req_name,
            "judge": judge_actor,
            "decision": decision,
            "approved": approved,
            "essential_protected": essential,
            "requested_extra_tokens": req_extra,
            "granted_extra_tokens": disp_obj["extra_run_tokens"] if disp_obj else 0,
            "reason": clean_reason[:240],
            "rationale": rationale,
        }

        with self._lock:
            econ = self._ensure_token_economy_day_locked()
            if disp_obj is not None:
                econ["by_shade"][canon]["active_dispensation"] = disp_obj
                self._sync_token_budget_locked(reset_ewma=False)
            econ.setdefault("dispensations", []).append(rec_entry)
            econ["dispensations"] = econ["dispensations"][-MAX_TOKEN_DISPENSATIONS:]
            if canon != "economy":
                delta_bond = 2 if approved else -5
                econ_delta_bond = 1 if approved else -2
                self._shades[canon]["bonds"]["economy"] = _clamp(int(self._shades[canon]["bonds"].get("economy", 0)) + delta_bond, -100, 100)
                self._shades["economy"]["bonds"][canon] = _clamp(int(self._shades["economy"]["bonds"].get(canon, 0)) + econ_delta_bond, -100, 100)
                if decision == "deny":
                    today_str_now = str(econ.get("date") or self._utc_day_str())
                    denials_today = sum(
                        1
                        for d in (econ.get("dispensations") or [])
                        if isinstance(d, Mapping)
                        and d.get("requester_shade_id") == canon
                        and not bool(d.get("approved"))
                        and str(d.get("ts") or "").startswith(today_str_now)
                    )
                    self._apply_psyche_delta_locked(
                        self._shades[canon],
                        resentment=(8 if denials_today >= 2 else 6),
                        pride=-1,
                    )
                self._record_memory_locked(
                    self._shades[canon],
                    kind="triumph" if approved else "grievance",
                    summary=f"Gremory {decision}d soft-cap bypass: {rationale[:95]}",
                    weight=5,
                    actors=[canon, judge_actor],
                )
                self._record_memory_locked(
                    self._shades["economy"],
                    kind="edict",
                    summary=f"Ruled `{decision}` on {req_name}'s bypass petition ({clean_reason[:70]}).",
                    weight=5,
                    actors=["economy", canon],
                )
            self._persist_locked()

        self._emit("celestia.economy.bypass_decided", rec_entry)
        return {
            "ok": True,
            "approved": approved,
            "decision": decision,
            "essential_protected": essential,
            "judge": judge_actor,
            "rationale": rationale,
            "dispensation": disp_obj,
            "soft_cap": self.get_shade(canon)["soft_cap"],
        }

    def record_shade_token_usage(
        self,
        shade_id: str,
        *,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        provider: str = "nvidia",
        model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b",
        execution_source: str = "interactive",
        task: str = "",
    ) -> dict[str, Any]:
        """Account per-Shade token consumption and trigger Gremory's advisory when approaching/crossing soft caps."""
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            return {"ok": False}
        in_tok = max(0, int(input_tokens or 0))
        hit_tok = min(in_tok, max(0, int(cached_tokens or 0)))
        out_tok = max(0, int(output_tokens or 0))
        tot_tok = in_tok + out_tok
        if tot_tok <= 0:
            return {"ok": True, "tokens": 0}

        try:
            from core.router_intel import estimate_cost_usd

            cost_usd = estimate_cost_usd(provider, model, input_tokens=in_tok, cached_tokens=hit_tok, output_tokens=out_tok)
        except Exception:
            cost_usd = 0.0

        need_advisory_sev: str | None = None
        had_disp = False
        with self._lock:
            econ = self._ensure_token_economy_day_locked()
            bucket = econ["by_shade"][canon]
            sc_before = self._build_shade_soft_cap_summary_locked(canon)
            disp = bucket.get("active_dispensation")
            had_disp = isinstance(disp, dict)

            bucket["daily_input_tokens"] = int(bucket.get("daily_input_tokens") or 0) + in_tok
            bucket["daily_cached_tokens"] = int(bucket.get("daily_cached_tokens") or 0) + hit_tok
            bucket["daily_output_tokens"] = int(bucket.get("daily_output_tokens") or 0) + out_tok
            bucket["daily_total_tokens"] = int(bucket.get("daily_total_tokens") or 0) + tot_tok
            bucket["daily_est_usd"] = round(float(bucket.get("daily_est_usd") or 0.0) + cost_usd, 6)
            bucket["last_run_tokens"] = tot_tok
            bucket["runs_today"] = int(bucket.get("runs_today") or 0) + 1

            eff_run_cap = sc_before["effective_run_cap_tokens"]
            eff_daily_cap = sc_before["effective_daily_cap_tokens"]
            new_daily = bucket["daily_total_tokens"]

            if isinstance(disp, dict):
                rem = int(disp.get("runs_remaining") or 1) - 1
                if rem <= 0:
                    bucket["active_dispensation"] = None
                    self._token_budget.sync_usage(
                        canon,
                        tokens_used=int(bucket.get("daily_total_tokens") or 0) - tot_tok,
                        daily_cap=max(5_000, int(econ.get("daily_soft_cap_tokens") or DEFAULT_DAILY_SOFT_CAP_TOKENS)),
                        extra_allowance=0,
                        day_str=str(econ.get("date") or self._utc_day_str()),
                    )
                else:
                    disp["runs_remaining"] = rem

            if canon != "economy":
                if tot_tok > eff_run_cap or new_daily > eff_daily_cap:
                    if not had_disp:
                        bucket["soft_cap_breaches"] = int(bucket.get("soft_cap_breaches") or 0) + 1
                    need_advisory_sev = "soft_cap_exceeded"
                elif (
                    tot_tok >= int(eff_run_cap * SOFT_CAP_ADVISORY_RATIO)
                    or (not sc_before["approaching_soft_cap"] and new_daily >= int(eff_daily_cap * SOFT_CAP_ADVISORY_RATIO))
                ):
                    need_advisory_sev = "approaching_soft_cap"
            self._persist_locked()

        guardian_receipt = self._token_budget.record_burn(
            canon,
            tot_tok,
            metadata={"execution_source": execution_source, "model": model, "provider": provider},
        )
        pred_rec = self._shade_objects[canon].post_reasoning_budget_record(tot_tok)
        if self._economy_arbiter is not None and hasattr(self._economy_arbiter, "on_shade_burn"):
            try:
                self._economy_arbiter.on_shade_burn(canon, tot_tok)
            except Exception:
                logger.debug("Conclave on_shade_burn failed for %s", canon, exc_info=True)

        advisory_res = None
        if need_advisory_sev is not None:
            advisory_res = self.issue_token_advisory(
                canon,
                run_tokens=tot_tok,
                daily_tokens=new_daily,
                severity=need_advisory_sev,
            )
        return {
            "ok": True,
            "shade_id": canon,
            "run_tokens": tot_tok,
            "daily_tokens": new_daily,
            "est_cost_usd": cost_usd,
            "throttle_level": guardian_receipt.get("throttle_level", ThrottleLevel.NONE.value),
            "throttle_factor": pred_rec.get("throttle_factor", 1.0),
            "predicted_exhaustion_ts": pred_rec.get("predicted_exhaustion_ts"),
            "forecast": guardian_receipt.get("forecast"),
            "advisory": advisory_res.get("advisory") if isinstance(advisory_res, dict) else None,
        }

    # ------------------------------------------------------------------
    # Execution & Offline Survival Mode
    # ------------------------------------------------------------------

    def _has_live_cloud_key(self, brain: Any) -> bool:
        if brain is None:
            return False
        fn = getattr(brain, "_ordered_cloud_providers", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    def offline_shade_reply(self, shade_id: str, task: str, *, requester: str = "user") -> str:
        s = self.get_shade(shade_id)
        disp = self.evaluate_shade_disposition(shade_id, task, requester=requester)
        rec = disp["recommended_stance"]
        snip = " ".join(str(task or "standing order").split()).strip()[:80] or "standing order"
        allowed_count = len(s.get("effective_authorities") or ())
        status = s["status"]
        merit = s["merit_score"]
        ts = _now_iso()
        if status == "exiled":
            return (
                f"<shade-stance stance=\"appeal\"/>"
                f"I remain cast out in Exile ({s['name']}), authorities sealed. "
                f"On [{snip}], I cannot act until The Heavenly Principles grants a Redemption Trial or Pardon."
            )
        if disp["stripped_match"]:
            holder_lbl = _holder_label(disp["stripped_holder"])
            return (
                f"<shade-stance stance=\"{rec}\"/>"
                f"My authority [{disp['stripped_match']}] was stripped and handed to {holder_lbl}. "
                f"I refuse to pretend I still wield it for [{snip}] — take it up with {holder_lbl} or The Heavenly Principles."
            )
        if shade_id == "reason":
            return (
                f"<shade-stance stance=\"{rec}\"/>"
                f"Premise 1: live inference key is offline. Premise 2: scoping [{snip}] to invariants "
                f"under {status} standing (merit {merit}). Next step: verify edge cases and attach a provider key or runner for live tool execution."
            )
        if shade_id == "space":
            return (
                f"<shade-stance stance=\"{rec}\"/>"
                f"Offline channel active—no cloud key wired. Holding position on [{snip}] "
                f"with {allowed_count} spatial authorities ready; run the check locally once a provider key is set."
            )
        if shade_id == "time":
            return (
                f"<shade-stance stance=\"{rec}\"/>"
                f"The archive is clear, though live inference is paused (no cloud key). Recording [{snip}] "
                f"at {ts}; checkpoint and recall authorities remain armed."
            )
        if shade_id == "life":
            return (
                f"<shade-stance stance=\"{rec}\"/>"
                f"Forge is primed but no cloud key is active. Queuing [{snip}] as a candidate pattern "
                f"under {status} standing—attach a key to birth the live implementation."
            )
        if shade_id == "economy":
            sc = s.get("soft_cap") or {}
            return (
                f"<shade-stance stance=\"{rec}\"/>"
                f"Scales balanced (offline ledger): zero cloud tokens spent on [{snip}]. "
                f"Soft caps stand at {int(sc.get('per_run_soft_cap_tokens') or DEFAULT_PER_RUN_SOFT_CAP_TOKENS):,}/run and "
                f"{int(sc.get('daily_soft_cap_tokens') or DEFAULT_DAILY_SOFT_CAP_TOKENS):,}/day; essential features remain protected."
            )
        return (
            f"<shade-stance stance=\"{rec}\"/>"
            f"Verdict (offline probe): zero provider key configured; refusing to fabricate live execution "
            f"for [{snip}]. Active shields: {allowed_count} authorities intact."
        )

    def offline_sovereign_reply(self, task: str) -> str:
        snip = " ".join(str(task or "Celestia status").split()).strip()[:80] or "Celestia status"
        with self._lock:
            active_n = sum(1 for sid in SHADE_IDS if self._shades[sid]["status"] == "active")
            exiled_names = [self._shades[sid]["name"] for sid in SHADE_IDS if self._shades[sid]["status"] == "exiled"]
        ex_note = f" Exiled: {', '.join(exiled_names)}." if exiled_names else ""
        return (
            f"The Throne hears you regarding [{snip}]. Live cloud inference is currently offline, "
            f"yet Celestia's ledger remains intact: {active_n}/{len(SHADE_IDS)} Shades stand active.{ex_note} "
            "Wire a provider key to engage full sovereign deliberation."
        )

    async def invoke_sovereign(
        self,
        task: str,
        *,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        context: Any = None,
        runner: Any = None,
        max_steps: int | None = None,
        max_calls: int | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_tool_start: Callable[[str], None] | None = None,
        record_chamber: bool = False,
        include_history: bool = True,
        provider_override: str = "",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Converse directly with The Heavenly Principles — autonomous AI Supreme Ruler of Celestia."""
        eff_cancel = cancel_event or getattr(context, "cancel_event", None)
        if eff_cancel is not None and eff_cancel.is_set():
            raise asyncio.CancelledError("Sovereign invocation cancelled")
        clean_task = str(task or "Greetings, Sovereign.").strip()
        shade_meta = self.build_shade_meta("heavenly_principles", tier=SOVEREIGN_MODEL_TIER, mode="sovereign_solo")
        shade_meta["stance"] = "sovereign"
        sys_prompt = self.compile_entity_system_prompt("heavenly_principles", task=clean_task, requester="user")
        sov_reg = self.build_sovereign_registry(registry) if registry is not None else None
        thread_id = str(getattr(context, "thread_id", "") or getattr(tool_ctx, "thread_id", "") or "pantheon_chamber_hp")
        sanitizer = ShadeStreamSanitizer(on_text_delta) if on_text_delta else None

        reply_text = ""
        tool_calls_count = 0
        tool_traces: tuple[dict[str, Any], ...] = ()
        pending_approval: Any = None
        provider_used = "local_fallback"
        model_used = SOVEREIGN_MODEL_TIER
        cancelled = False

        if runner is not None:
            raw_out = runner("heavenly_principles", clean_task, sys_prompt, sov_reg)
            res_val = await raw_out if inspect.isawaitable(raw_out) else raw_out
            reply_text = str(res_val.get("reply") if isinstance(res_val, dict) else res_val or "")
            provider_used = "runner"
            if sanitizer and reply_text:
                sanitizer(reply_text)
                sanitizer.flush()
        elif brain is not None and self._has_live_cloud_key(brain):
            from core.brain import BrainContext

            static_sys = self.compile_entity_system_prompt(
                "heavenly_principles",
                task=clean_task,
                requester="user",
                include_volatile_context=False,
            )
            vol_ctx = self.compile_entity_volatile_context("heavenly_principles")
            base_ctx = context if context is not None else BrainContext(thread_id=thread_id)
            eff_refs = (*base_ctx.context_refs, f"[SHADE: LIVE PANTHEON LEDGER]\n{vol_ctx}") if vol_ctx else base_ctx.context_refs
            want_stream = bool(getattr(base_ctx, "stream_mode", False) or on_text_delta or on_reasoning_delta)
            eff_prov_ov = str(provider_override or getattr(base_ctx, "provider_override", "") or "").strip()
            eff_ctx = replace(
                base_ctx,
                thread_id=thread_id,
                active_shade_id="heavenly_principles",
                system_prompt_override=static_sys,
                context_refs=eff_refs,
                isolate_from_kiri_persona=True,
                speaker_label="The Heavenly Principles",
                surface=str(getattr(base_ctx, "surface", "chat_window") or "chat_window"),
                persona_settings=None,
                provider_override=eff_prov_ov,
                model_override="",
                key_lane=str(getattr(base_ctx, "key_lane", "") or "crown"),
                stream_mode=want_stream,
                cancel_event=eff_cancel,
            )
            if include_history and hasattr(brain, "respond_with_tools"):
                rwt_kw: dict[str, Any] = {
                    "context": eff_ctx,
                    "registry": sov_reg,
                    "tool_ctx": tool_ctx,
                    "mode": "tutor",
                    "allow_tools": sov_reg is not None,
                    "is_user_reply": True,
                    "max_steps": max_steps,
                    "max_calls": max_calls,
                    "on_tool_start": on_tool_start,
                    "on_text_delta": sanitizer,
                    "on_reasoning_delta": on_reasoning_delta,
                }
                try:
                    if "model_tier" in inspect.signature(brain.respond_with_tools).parameters:
                        rwt_kw["model_tier"] = SOVEREIGN_MODEL_TIER
                except (TypeError, ValueError):
                    pass
                resp = await brain.respond_with_tools(clean_task, **rwt_kw)
            else:
                resp = await brain.respond(clean_task, context=eff_ctx, mode="tutor", is_user_reply=False, include_history=False)
            if sanitizer:
                sanitizer.flush()
            reply_text = str(getattr(resp, "bubble", "") or "")
            tool_calls_count = int(getattr(resp, "tool_calls_executed", 0) or 0)
            tool_traces = tuple(getattr(resp, "tool_traces", ()) or ())
            pending_approval = getattr(resp, "pending_approval", None)
            provider_used = str(getattr(resp, "provider", "") or "local_fallback")
            model_used = str(getattr(resp, "model", "") or SOVEREIGN_MODEL_TIER)
            cancelled = bool(getattr(resp, "cancelled", False))
            if provider_used == "local_fallback" and not reply_text:
                reply_text = self.offline_sovereign_reply(clean_task)
        else:
            reply_text = self.offline_sovereign_reply(clean_task)
            model_used = "offline"
            if sanitizer:
                sanitizer(reply_text)
                sanitizer.flush()

        reply_text, _ = strip_shade_stance_tag(reply_text, default_stance="sovereign")
        if (
            not reply_text.strip()
            and not cancelled
            and pending_approval is None
            and brain is not None
            and self._has_live_cloud_key(brain)
        ):
            try:
                from core.brain import BrainContext

                rec_ctx = BrainContext(
                    thread_id=f"{thread_id}_recover",
                    active_shade_id="heavenly_principles",
                    system_prompt_override=sys_prompt,
                    isolate_from_kiri_persona=True,
                    speaker_label="The Heavenly Principles",
                    stream_mode=False,
                    cancel_event=eff_cancel,
                )
                rec_resp = await brain.respond(
                    f"Answer the user's message directly in 2-4 crisp Markdown sentences strictly in character: {clean_task}\n"
                    "Do NOT output <shade-stance>, XML tags, or <|...|> tokens.",
                    context=rec_ctx,
                    mode="banter",
                    is_user_reply=False,
                    include_history=False,
                    max_tokens_override=320,
                )
                reply_text, _ = strip_shade_stance_tag(str(getattr(rec_resp, "bubble", "") or ""), default_stance="sovereign")
            except Exception:
                logger.debug("Sovereign blank-reply recovery failed", exc_info=True)
            if not reply_text.strip():
                reply_text = self.offline_sovereign_reply(clean_task)
            if sanitizer and reply_text:
                sanitizer(reply_text)
                sanitizer.flush()
        if record_chamber and not cancelled and reply_text:
            self._append_chamber_turn(
                "heavenly_principles",
                clean_task,
                reply_text,
                stance="sovereign",
                model=model_used,
                mood_state="sovereign_pride",
            )
            self.record_sovereign_memory(f"Discussed with User: {clean_task[:110]}")

        self._emit(
            "celestia.shade.invoked",
            {
                "shade_id": "heavenly_principles",
                "name": "The Heavenly Principles",
                "status": "active",
                "mood_state": "sovereign_pride",
                "stance": "sovereign",
                "tier": SOVEREIGN_MODEL_TIER,
                "ok": True,
                "tool_calls": tool_calls_count,
                "summary": reply_text[:200],
                "thread_id": thread_id,
                "shade_meta": shade_meta,
            },
        )
        return {
            "ok": True,
            "shade_id": "heavenly_principles",
            "name": "The Heavenly Principles",
            "mood_state": "sovereign_pride",
            "status": "active",
            "stance": "sovereign",
            "tier": SOVEREIGN_MODEL_TIER,
            "provider": provider_used,
            "model": model_used,
            "reply": reply_text,
            "tool_calls": tool_calls_count,
            "tool_traces": tool_traces,
            "pending_approval": pending_approval,
            "cancelled": cancelled,
            "shade_meta": shade_meta,
        }

    def _resolve_shade_tier(self, shade: Mapping[str, Any], governor: Any = None) -> str:
        tier = str(shade.get("current_tier") or shade.get("default_tier") or "agent").strip().lower()
        if tier not in TIER_ORDER:
            tier = "agent"
        parl = getattr(self, "_parliament", None)
        if parl is not None and hasattr(parl, "has_active_sanction"):
            try:
                if parl.has_active_sanction(str(shade.get("id") or "")):
                    tier = _step_tier_down(tier)
            except Exception:
                pass
        if governor is not None:
            gmode = str(getattr(governor, "mode", "") or "").strip().lower()
            if gmode == "eco" and tier in ("deep", "agent"):
                return "fast"
            if gmode == "survival_offline":
                return "nano"
        return tier

    async def invoke_shade(
        self,
        shade_id: str,
        task: str,
        *,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        context: Any = None,
        runner: Any = None,
        max_steps: int | None = None,
        max_calls: int | None = None,
        sovereign_authorized: bool = False,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_tool_start: Callable[[str], None] | None = None,
        active_rival: str | None = None,
        mode: str = "solo",
        requester: str = "user",
        allow_exiled_dialogue: bool = False,
        record_chamber: bool = False,
        execution_source: str = "interactive",
        meeting_id: str | None = None,
        coordination_depth: int = 0,
        model_tier_override: str | None = None,
        provider_override: str = "",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        eff_cancel = cancel_event or getattr(context, "cancel_event", None)
        if eff_cancel is not None and eff_cancel.is_set():
            raise asyncio.CancelledError("Shade invocation cancelled")
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        shade = self.get_shade(canon)
        gov = getattr(getattr(tool_ctx, "state", None), "compute_governor", None) if tool_ctx is not None else None
        eff_tier = str(model_tier_override).strip().lower() if model_tier_override in TIER_ORDER else self._resolve_shade_tier(shade, governor=gov)
        shade_meta = self.build_shade_meta(canon, tier=eff_tier, mode=mode)
        thread_id = str(getattr(context, "thread_id", "") or getattr(tool_ctx, "thread_id", "") or f"pantheon_chamber_{canon}")

        if shade["status"] == "exiled" and not allow_exiled_dialogue:
            refusal = (
                f"{shade['name']} remains cast out in Exile. All authorities are sealed. "
                "Issue a Redemption Trial or Sovereign Pardon before ordering execution."
            )
            shade_meta["stance"] = "appeal"
            return {
                "ok": False,
                "blocked_exile": True,
                "shade_id": canon,
                "name": shade["name"],
                "mood_state": "bitter_exile",
                "status": "exiled",
                "stance": "appeal",
                "tier": eff_tier,
                "reply": refusal,
                "tool_calls": 0,
                "tool_traces": (),
                "pending_approval": None,
                "edict_hint": "Run a Redemption Trial or issue a Sovereign Pardon to restore execution.",
                "shade_meta": shade_meta,
                "status_snapshot": self.get_shade(canon),
            }

        # Soft-Cap Governance & Gremory Bypass Gate for Autonomous Background Runs
        src_norm = str(execution_source or "interactive").strip().lower()
        is_political_escalation = src_norm == "political_escalation"
        is_grand_architect = src_norm == "grand_architect"
        is_bg_run = src_norm in (
            "autonomous_pulse",
            "private_accord",
            "peer_handoff",
            "hp_directive",
            "remediation",
        )
        soft_cap_info = shade.get("soft_cap") or {}
        active_disp = soft_cap_info.get("active_dispensation")
        eff_max_steps = max_steps
        eff_max_calls = max_calls
        bg_effort_override: str | None = None
        drop_rag_refs: bool = False

        if is_grand_architect:
            # Politics-exempt Grand Architect lane: bypasses soft-cap deferral & censure blocks
            eff_max_steps = min(eff_max_steps, 4) if eff_max_steps is not None else 4
            eff_max_calls = min(eff_max_calls, 6) if eff_max_calls is not None else 6
            bg_effort_override = "medium"
        elif is_political_escalation:
            # Lean diplomatic/parliamentary lane: bypasses non-essential workspace soft-cap deferral
            # while enforcing strict step/call/effort ceilings and restricting tools to POLITICAL_ESCALATION_TOOLS.
            eff_max_steps = min(eff_max_steps, 2) if eff_max_steps is not None else 2
            eff_max_calls = min(eff_max_calls, 2) if eff_max_calls is not None else 2
            bg_effort_override = "low"
        elif is_bg_run and canon != "economy":
            caps_abolished = bool(
                self._parliament is not None
                and hasattr(self._parliament, "are_soft_caps_abolished")
                and self._parliament.are_soft_caps_abolished()
            )
            autonomy_expanded = bool(
                self._parliament is not None
                and hasattr(self._parliament, "has_restraint")
                and self._parliament.has_restraint("expand_autonomy")
            )
            gate_task = (
                str(task or "")
                .split("\nOpen Blackboard context:", 1)[0]
                .split("\nAct autonomously within your active", 1)[0]
                .strip()
            )
            is_ess_bg = self.is_essential_workload(gate_task, execution_source=execution_source, requester=requester)
            guardian_decision: BudgetDecision | None = None
            predictive_check: dict[str, Any] | None = None
            if not caps_abolished and not is_ess_bg:
                shade_inst = self.get_shade_instance(canon)
                guardian_decision = shade_inst.check_budget(
                    max(1_000, Shade.estimate_tokens(gate_task) + 2_000),
                    essential=False,
                )
                predictive_check = shade_inst.pre_reasoning_budget_check(essential=False)
                if guardian_decision.void_oversight_blocked or guardian_decision.throttle_level == ThrottleLevel.BLOCKED:
                    shade_meta["stance"] = "reluctant"
                    return {
                        "ok": False,
                        "blocked_void_oversight": guardian_decision.void_oversight_blocked,
                        "deferred_soft_cap": True,
                        "shade_id": canon,
                        "name": shade["name"],
                        "mood_state": shade["mood_state"],
                        "status": shade["status"],
                        "stance": "reluctant",
                        "tier": eff_tier,
                        "throttle_level": ThrottleLevel.BLOCKED.value,
                        "reply": guardian_decision.reason,
                        "tool_calls": 0,
                        "tool_traces": (),
                        "pending_approval": None,
                        "shade_meta": shade_meta,
                        "status_snapshot": self.get_shade(canon),
                    }
            if soft_cap_info.get("over_daily_soft_cap") and not active_disp and not caps_abolished:
                bypass_res = await self.request_token_bypass(
                    canon,
                    reason=f"Autonomous {execution_source}: {gate_task[:260]}",
                    task=gate_task[:400],
                    execution_source=execution_source,
                    is_essential=is_ess_bg,
                    brain=brain,
                )
                if not bypass_res.get("approved"):
                    defer_msg = (
                        f"Soft token cap ({soft_cap_info.get('daily_used_tokens', 0):,}/"
                        f"{soft_cap_info.get('effective_daily_cap_tokens', DEFAULT_DAILY_SOFT_CAP_TOKENS):,} tok today) reached — "
                        f"Gremory deferred this non-essential background run: {bypass_res.get('rationale', '')}"
                    )
                    shade_meta["stance"] = "reluctant"
                    return {
                        "ok": True,
                        "deferred_soft_cap": True,
                        "shade_id": canon,
                        "name": shade["name"],
                        "mood_state": shade["mood_state"],
                        "status": shade["status"],
                        "stance": "reluctant",
                        "tier": eff_tier,
                        "reply": defer_msg,
                        "tool_calls": 0,
                        "tool_traces": (),
                        "pending_approval": None,
                        "shade_meta": shade_meta,
                        "status_snapshot": self.get_shade(canon),
                    }
                active_disp = bypass_res.get("dispensation")

            if (isinstance(active_disp, dict) and not active_disp.get("lean_only")) or autonomy_expanded:
                if eff_max_steps is None:
                    eff_max_steps = 14 if not autonomy_expanded else 12
                if eff_max_calls is None:
                    eff_max_calls = 20 if not autonomy_expanded else 18
                bg_effort_override = "medium"
            elif isinstance(active_disp, dict) and active_disp.get("lean_only"):
                eff_max_steps = min(eff_max_steps, 3) if eff_max_steps is not None else 3
                eff_max_calls = min(eff_max_calls, 4) if eff_max_calls is not None else 4
                bg_effort_override = "low"
            else:
                if eff_max_steps is None:
                    eff_max_steps = 6
                if eff_max_calls is None:
                    eff_max_calls = 10
                bg_effort_override = "low"

            if guardian_decision is not None:
                if guardian_decision.throttle_level == ThrottleLevel.HARD:
                    eff_max_steps = min(eff_max_steps, 1) if eff_max_steps is not None else 1
                    eff_max_calls = min(eff_max_calls, 2) if eff_max_calls is not None else 2
                    bg_effort_override = "low"
                    eff_tier = _step_tier_down(eff_tier)
                    drop_rag_refs = True
                elif guardian_decision.throttle_level == ThrottleLevel.SOFT:
                    eff_max_steps = min(eff_max_steps, 3) if eff_max_steps is not None else 3
                    eff_max_calls = min(eff_max_calls, 4) if eff_max_calls is not None else 4
                    bg_effort_override = "low"
                    eff_tier = _step_tier_down(eff_tier)

            if predictive_check is not None and predictive_check.get("throttled"):
                lim = self.get_shade_instance(canon).apply_throttle_to_limits(
                    max_steps=eff_max_steps,
                    max_calls=eff_max_calls,
                    tier=eff_tier,
                    factor=predictive_check.get("throttle_factor"),
                )
                eff_max_steps = lim["max_steps"]
                eff_max_calls = lim["max_calls"]
                if lim["tier"] is not None:
                    eff_tier = str(lim["tier"])
                if lim["drop_rag_refs"]:
                    drop_rag_refs = True
                bg_effort_override = "low"

        disp = self.evaluate_shade_disposition(canon, task, requester=requester)
        persona_block = self.compile_entity_system_prompt(
            canon, task=task, requester=requester, active_rival=active_rival
        )
        scoped_reg = (
            self.build_scoped_registry(
                canon,
                registry,
                execution_source=execution_source,
                meeting_id=meeting_id,
            )
            if registry is not None
            else None
        )
        if tool_ctx is not None:
            try:
                setattr(tool_ctx, "_celestia_coord_depth", int(coordination_depth))
            except Exception:
                pass

        # TrustMode safety: sovereign_authorized only elevates supervised -> full_auto (never plan!)
        raw_trust = normalize_trust_mode(
            getattr(context, "trust_mode", None)
            or (getattr(tool_ctx, "trust_mode", "full_auto") if tool_ctx is not None else "full_auto")
        )
        eff_trust = "full_auto" if (sovereign_authorized and raw_trust == "supervised") else raw_trust

        is_trivial_chat = len(str(task or "").split()) <= 6 and not _TECH_TASK_RE.search(str(task or ""))
        eff_mode = "banter" if (is_trivial_chat and eff_tier != "deep" and not is_political_escalation) else "tutor"
        sanitizer = ShadeStreamSanitizer(on_text_delta) if on_text_delta else None

        reply_text = ""
        stance = disp["recommended_stance"]
        tool_calls_count = 0
        tool_traces: tuple[dict[str, Any], ...] = ()
        pending_approval: Any = None
        provider_used = "local_fallback"
        model_used = eff_tier
        err_kind = ""
        err_text = ""
        failed_tool = ""
        ok_flag = True
        cancelled = False

        if runner is not None:
            try:
                raw_out = runner(canon, task, persona_block, scoped_reg)
                res_val = await raw_out if inspect.isawaitable(raw_out) else raw_out
                if isinstance(res_val, dict):
                    reply_text = str(res_val.get("reply") or res_val.get("text") or "")
                    tool_calls_count = int(res_val.get("tool_calls") or 0)
                    ok_flag = bool(res_val.get("ok", True))
                    err_kind = str(res_val.get("error_kind") or "")
                    err_text = str(res_val.get("error") or "")
                    failed_tool = str(res_val.get("failed_tool") or "")
                    runner_tokens = int(res_val.get("tokens_used") or 0)
                    if runner_tokens > 0:
                        self.get_shade_instance(canon).post_reasoning_budget_record(runner_tokens)
                else:
                    reply_text = str(res_val or "")
                provider_used = "runner"
                reply_text, stance = strip_shade_stance_tag(reply_text, default_stance=disp["recommended_stance"])
                if sanitizer and reply_text:
                    sanitizer(reply_text)
                    sanitizer.flush()
            except Exception as exc:
                ok_flag = False
                err_text = str(exc)
                err_kind = type(exc).__name__
                reply_text = f"{shade['name']} execution fault: {exc}"
        elif brain is not None and self._has_live_cloud_key(brain):
            from core.brain import BrainContext

            static_persona = self.compile_entity_system_prompt(
                canon,
                task=task,
                requester=requester,
                active_rival=active_rival,
                include_volatile_context=False,
            )
            vol_ctx = self.compile_entity_volatile_context(canon)
            base_ctx = context if context is not None else BrainContext(thread_id=thread_id)
            base_refs = tuple(base_ctx.context_refs or ())
            if drop_rag_refs:
                base_refs = tuple(
                    r for r in base_refs
                    if str(r or "").strip().lower() not in ("@codebase", "codebase", "@docs", "docs")
                )
            eff_refs = (*base_refs, f"[SHADE: LIVE LEDGER]\n{vol_ctx}") if vol_ctx else base_refs
            want_stream = bool(getattr(base_ctx, "stream_mode", False) or on_text_delta or on_reasoning_delta)
            eff_prov_ov = str(provider_override or getattr(base_ctx, "provider_override", "") or "").strip()
            eff_lane = str(
                getattr(base_ctx, "key_lane", "")
                or ("crown" if src_norm == "interactive" else "pantheon")
            )
            eff_ctx = replace(
                base_ctx,
                thread_id=thread_id,
                active_shade_id=canon,
                system_prompt_override=static_persona,
                context_refs=eff_refs,
                isolate_from_kiri_persona=True,
                speaker_label=f"{shade['name']} ({shade['title']})",
                trust_mode=eff_trust,
                surface=str(getattr(base_ctx, "surface", "chat_window") or "chat_window"),
                provider_override=eff_prov_ov,
                key_lane=eff_lane,
                stream_mode=want_stream,
                cancel_event=eff_cancel,
            )
            eff_tctx = tool_ctx
            if eff_tctx is not None:
                eff_tctx.trust_mode = eff_trust

            rwt_kw: dict[str, Any] = {
                "context": eff_ctx,
                "registry": scoped_reg,
                "tool_ctx": eff_tctx,
                "mode": eff_mode,
                "allow_tools": (scoped_reg is not None and shade["status"] != "exiled"),
                "is_user_reply": True,
                "max_steps": eff_max_steps,
                "max_calls": eff_max_calls,
                "on_tool_start": on_tool_start,
                "on_text_delta": sanitizer,
                "on_reasoning_delta": on_reasoning_delta,
            }
            try:
                sig_params = inspect.signature(brain.respond_with_tools).parameters
                if "model_tier" in sig_params:
                    rwt_kw["model_tier"] = eff_tier
                if bg_effort_override and "effort_override" in sig_params and not getattr(base_ctx, "effort_override", ""):
                    rwt_kw["effort_override"] = bg_effort_override
            except (TypeError, ValueError):
                pass
            resp = await brain.respond_with_tools(task, **rwt_kw)
            if sanitizer:
                sanitizer.flush()
            fb_sh_prov = str(getattr(getattr(brain, "config", None), "primary_provider", "nvidia") or "nvidia").strip().lower()
            self.record_shade_token_usage(
                canon,
                input_tokens=int(getattr(resp, "prompt_tokens", 0) or 0),
                cached_tokens=int(getattr(resp, "cache_hit_tokens", 0) or 0),
                output_tokens=int(getattr(resp, "completion_tokens", 0) or 0),
                provider=str(getattr(resp, "raw_provider", "") or getattr(resp, "provider", "") or fb_sh_prov),
                model=str(getattr(resp, "raw_model", "") or getattr(resp, "model", "") or eff_tier),
                execution_source=execution_source,
                task=task,
            )
            raw_reply = str(getattr(resp, "bubble", "") or "")
            reply_text, stance = strip_shade_stance_tag(raw_reply, default_stance=disp["recommended_stance"])
            tool_calls_count = int(getattr(resp, "tool_calls_executed", 0) or 0)
            tool_traces = tuple(getattr(resp, "tool_traces", ()) or ())
            pending_approval = getattr(resp, "pending_approval", None)
            provider_used = str(getattr(resp, "provider", "") or "local_fallback")
            model_used = str(getattr(resp, "model", "") or eff_tier)
            err_kind = str(getattr(resp, "error_kind", "") or "")
            err_text = str(getattr(resp, "error", "") or "")
            cancelled = bool(getattr(resp, "cancelled", False))
            if err_text or err_kind:
                ok_flag = False
            if provider_used == "local_fallback" and not reply_text:
                raw_off = self.offline_shade_reply(canon, task, requester=requester)
                reply_text, stance = strip_shade_stance_tag(raw_off, default_stance=disp["recommended_stance"])
                ok_flag = True
                err_kind = "offline"
            elif not reply_text.strip() and not cancelled and pending_approval is None:
                # Recover cleanly if the model emitted only repeated stance/control tags and got loop-aborted
                try:
                    rec_ctx = replace(eff_ctx, stream_mode=False, thread_id=f"{thread_id}_recover")
                    rec_resp = await brain.respond(
                        f"Answer the user's message directly in 2-4 crisp Markdown sentences strictly in character: {task}\n"
                        "Do NOT output <shade-stance>, XML tags, or <|...|> tokens.",
                        context=rec_ctx,
                        mode="banter",
                        is_user_reply=False,
                        include_history=False,
                        max_tokens_override=320,
                    )
                    rec_txt, _ = strip_shade_stance_tag(
                        str(getattr(rec_resp, "bubble", "") or ""),
                        default_stance=stance,
                    )
                    if rec_txt.strip():
                        reply_text = rec_txt
                        ok_flag = True
                except Exception:
                    logger.debug("Shade blank-reply recovery failed for %s", canon, exc_info=True)
                if not reply_text.strip():
                    raw_off = self.offline_shade_reply(canon, task, requester=requester)
                    reply_text, stance = strip_shade_stance_tag(raw_off, default_stance=disp["recommended_stance"])
                if sanitizer and reply_text:
                    sanitizer(reply_text)
                    sanitizer.flush()
        else:
            raw_off = self.offline_shade_reply(canon, task, requester=requester)
            reply_text, stance = strip_shade_stance_tag(raw_off, default_stance=disp["recommended_stance"])
            provider_used = "local_fallback"
            model_used = "offline"
            ok_flag = True
            err_kind = "missing_api_key"
            if sanitizer:
                sanitizer(reply_text)
                sanitizer.flush()

        # Apply authentic free-will stance consequences to Shade psyche & memory
        rebel_auto_censure = False
        if not cancelled and pending_approval is None and (shade["status"] != "exiled" or stance in ("rebel", "appeal", "refuse")):
            if stance == "rebel" and not cancelled and pending_approval is None:
                with self._lock:
                    sh_m = self._shades[canon]
                    self._apply_psyche_delta_locked(sh_m, pride=4, resentment=6, loyalty=-5)
                    self._record_memory_locked(
                        sh_m,
                        kind="rivalry" if requester in SHADE_IDS else "grievance",
                        summary=f"Openly defied {requester} on: {task[:80]}",
                        weight=8,
                        actors=[canon, requester],
                        pinned=True,
                    )
                    rebel_auto_censure = (str(requester).lower() == "heavenly_principles" and self._auto_tribunal)
                    self._persist_locked()
                if rebel_auto_censure and self._shades[canon]["status"] == "active":
                    self.censure_shade(canon, reason=f"Open defiance against The Heavenly Principles on [{task[:60]}].")
            elif stance == "refuse" and not cancelled and pending_approval is None:
                with self._lock:
                    sh_m = self._shades[canon]
                    self._apply_psyche_delta_locked(sh_m, pride=2)
                    self._record_memory_locked(
                        sh_m,
                        kind="grievance",
                        summary=f"Refused request from {requester}: {task[:80]}",
                        weight=6,
                        actors=[canon, requester],
                    )
                    self._persist_locked()
            elif stance == "appeal" and not cancelled and pending_approval is None:
                with self._lock:
                    sh_m = self._shades[canon]
                    self._record_memory_locked(
                        sh_m,
                        kind="edict",
                        summary=f"Appealed to The Heavenly Principles regarding: {task[:80]}",
                        weight=7,
                        actors=[canon, "heavenly_principles"],
                    )
                    self._persist_locked()

        if not cancelled and pending_approval is None and shade["status"] != "exiled":
            if provider_used == "local_fallback" and ok_flag:
                pass
            elif stance not in ("refuse", "rebel", "appeal"):
                self.record_shade_outcome(
                    canon,
                    ok=ok_flag,
                    summary=f"Order completed: {task[:80]}" if ok_flag else "",
                    error_kind=err_kind,
                    error_text=err_text,
                    failed_tool=failed_tool,
                )

        updated_shade = self.get_shade(canon)
        shade_meta["mood_state"] = updated_shade["mood_state"]
        shade_meta["status"] = updated_shade["status"]
        shade_meta["stance"] = stance

        if record_chamber and not cancelled and reply_text:
            self._append_chamber_turn(
                canon,
                task,
                reply_text,
                stance=stance,
                model=model_used,
                mood_state=updated_shade["mood_state"],
            )

        self._emit(
            "celestia.shade.invoked",
            {
                "shade_id": canon,
                "name": updated_shade["name"],
                "status": updated_shade["status"],
                "mood_state": updated_shade["mood_state"],
                "stance": stance,
                "tier": eff_tier,
                "ok": ok_flag,
                "tool_calls": tool_calls_count,
                "summary": reply_text[:200],
                "thread_id": thread_id,
                "shade_meta": shade_meta,
            },
        )
        return {
            "ok": ok_flag,
            "shade_id": canon,
            "name": updated_shade["name"],
            "mood_state": updated_shade["mood_state"],
            "status": updated_shade["status"],
            "stance": stance,
            "tier": eff_tier,
            "provider": provider_used,
            "model": model_used,
            "reply": reply_text,
            "tool_calls": tool_calls_count,
            "tool_traces": tool_traces,
            "pending_approval": pending_approval,
            "cancelled": cancelled,
            "shade_meta": shade_meta,
            "status_snapshot": updated_shade,
        }

    async def consult_peer_shade(
        self,
        caller_id: str,
        target_shade_id: str,
        question: str,
        *,
        context_note: str = "",
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        runner: Any = None,
        coordination_depth: int = 0,
    ) -> dict[str, Any]:
        c_canon = self.resolve_shade_alias(caller_id) or ("heavenly_principles" if str(caller_id or "").lower() in SOVEREIGN_ALIASES else None)
        t_canon = self.resolve_shade_alias(target_shade_id)
        if not c_canon or not t_canon:
            return {"ok": False, "error": f"Invalid shade id(s): caller={caller_id!r}, target={target_shade_id!r}"}
        if c_canon == t_canon:
            return {"ok": False, "error": "A Shade cannot consult itself."}
        if coordination_depth >= 2:
            return {"ok": False, "denied": True, "error": "COORDINATION_DEPTH_EXCEEDED: Maximum peer coordination depth (2) reached."}
        if c_canon in SHADE_IDS and self.get_shade(c_canon)["status"] == "exiled":
            return {"ok": False, "denied": True, "error": f"EXILED_CALLER_DENIED: {self.get_shade(c_canon)['name']} is exiled and cannot consult peers."}
        t_shade = self.get_shade(t_canon)
        if t_shade["status"] == "exiled":
            return {"ok": False, "denied": True, "error": f"EXILED_TARGET_DENIED: {t_shade['name']} is exiled."}

        clean_q = str(question or "").strip()
        if not clean_q:
            return {"ok": False, "error": "question is required."}

        # Evaluate peer willingness via conclave RSVP scoring when available
        conclave_mgr = self._conclave_mgr
        if conclave_mgr is not None and c_canon in SHADE_IDS and hasattr(conclave_mgr, "evaluate_meeting_invite"):
            rsvp = conclave_mgr.evaluate_meeting_invite(c_canon, t_canon, clean_q, supervised=False)
            if rsvp.get("decision") == "rejected":
                with self._lock:
                    self._shades[c_canon]["bonds"][t_canon] = _clamp(int(self._shades[c_canon]["bonds"].get(t_canon, 0)) - 3, -100, 100)
                    self._persist_locked()
                if self._autonomy_engine is not None and hasattr(self._autonomy_engine, "blackboard"):
                    self._autonomy_engine.blackboard.post(
                        c_canon,
                        f"Declined consult -> {t_shade['name']}: {clean_q[:60]}",
                        f"Peer declined ({rsvp.get('reply', '')}). Original question: {clean_q}",
                        kind="handoff",
                        target_shade_id=t_canon,
                        priority="normal",
                    )
                return {
                    "ok": False,
                    "accepted": False,
                    "caller_id": c_canon,
                    "target_shade_id": t_canon,
                    "rsvp": rsvp,
                    "reply": rsvp.get("reply", "Declined."),
                }

        prompt = (
            f"Direct peer consultation from {_holder_label(c_canon)}:\n{clean_q}"
            + (f"\nContext: {context_note.strip()}" if context_note.strip() else "")
            + "\nRespond concisely in your voice with actionable domain advice."
        )
        res = await self.invoke_shade(
            t_canon,
            prompt,
            brain=brain,
            registry=registry,
            tool_ctx=tool_ctx,
            runner=runner,
            max_steps=2,
            max_calls=2,
            active_rival=(c_canon if c_canon in SHADE_IDS else None),
            mode="consult",
            requester=c_canon,
            execution_source="peer_handoff",
            coordination_depth=coordination_depth + 1,
        )
        if c_canon in SHADE_IDS and res.get("ok"):
            with self._lock:
                self._shades[c_canon]["bonds"][t_canon] = _clamp(int(self._shades[c_canon]["bonds"].get(t_canon, 0)) + 2, -100, 100)
                self._shades[t_canon]["bonds"][c_canon] = _clamp(int(self._shades[t_canon]["bonds"].get(c_canon, 0)) + 2, -100, 100)
                self._persist_locked()
        out = {
            "ok": bool(res.get("ok", True)),
            "accepted": True,
            "caller_id": c_canon,
            "target_shade_id": t_canon,
            "stance": res.get("stance"),
            "reply": res.get("reply", ""),
            "tool_calls": int(res.get("tool_calls") or 0),
        }
        self._emit("celestia.shade.coordinated", {"kind": "consult", **out})
        return out

    async def handoff_to_peer_shade(
        self,
        caller_id: str,
        target_shade_id: str,
        task: str,
        *,
        reason: str = "",
        blackboard_id: str = "",
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        runner: Any = None,
        coordination_depth: int = 0,
    ) -> dict[str, Any]:
        c_canon = self.resolve_shade_alias(caller_id) or ("heavenly_principles" if str(caller_id or "").lower() in SOVEREIGN_ALIASES else None)
        t_canon = self.resolve_shade_alias(target_shade_id)
        if not c_canon or not t_canon:
            return {"ok": False, "error": f"Invalid shade id(s): caller={caller_id!r}, target={target_shade_id!r}"}
        if c_canon == t_canon:
            return {"ok": False, "error": "A Shade cannot hand off a task to itself."}
        if coordination_depth >= 2:
            return {"ok": False, "denied": True, "error": "COORDINATION_DEPTH_EXCEEDED: Maximum peer coordination depth (2) reached."}
        if c_canon in SHADE_IDS and self.get_shade(c_canon)["status"] == "exiled":
            return {"ok": False, "denied": True, "error": f"EXILED_CALLER_DENIED: {self.get_shade(c_canon)['name']} is exiled and cannot hand off tasks."}
        t_shade = self.get_shade(t_canon)
        if t_shade["status"] == "exiled":
            return {"ok": False, "denied": True, "error": f"EXILED_TARGET_DENIED: {t_shade['name']} is exiled."}

        clean_task = str(task or "").strip()
        if not clean_task:
            return {"ok": False, "error": "task is required."}

        bb = getattr(self._autonomy_engine, "blackboard", None) if self._autonomy_engine is not None else None
        bb_item_id = str(blackboard_id or "").strip()
        if bb is not None and not bb_item_id:
            created = bb.post(
                c_canon,
                f"Handoff to {t_shade['name']}: {clean_task[:64]}",
                f"{clean_task}\nReason: {reason.strip() or 'Domain handoff'}",
                kind="handoff",
                target_shade_id=t_canon,
                priority="normal",
                workspace_path=str(getattr(tool_ctx, "active_workspace_path", "") or ""),
            )
            bb_item_id = str(created["id"])

        conclave_mgr = self._conclave_mgr
        if conclave_mgr is not None and c_canon in SHADE_IDS and hasattr(conclave_mgr, "evaluate_meeting_invite"):
            rsvp = conclave_mgr.evaluate_meeting_invite(c_canon, t_canon, clean_task, supervised=False)
            if rsvp.get("decision") == "rejected":
                with self._lock:
                    self._shades[c_canon]["bonds"][t_canon] = _clamp(int(self._shades[c_canon]["bonds"].get(t_canon, 0)) - 3, -100, 100)
                    self._persist_locked()
                return {
                    "ok": False,
                    "accepted": False,
                    "caller_id": c_canon,
                    "target_shade_id": t_canon,
                    "blackboard_id": bb_item_id or None,
                    "rsvp": rsvp,
                    "reply": rsvp.get("reply", "Handoff declined."),
                }

        if bb is not None and bb_item_id:
            bb.claim(bb_item_id, t_canon)

        prompt = (
            f"Task handoff from {_holder_label(c_canon)}:\n{clean_task}"
            + (f"\nHandoff reason: {reason.strip()}" if reason.strip() else "")
            + "\nExecute within your active authorities and return crisp concrete receipts."
        )
        res = await self.invoke_shade(
            t_canon,
            prompt,
            brain=brain,
            registry=registry,
            tool_ctx=tool_ctx,
            runner=runner,
            max_steps=3,
            max_calls=4,
            sovereign_authorized=(c_canon == "heavenly_principles"),
            active_rival=(c_canon if c_canon in SHADE_IDS else None),
            mode="handoff",
            requester=c_canon,
            execution_source="hp_directive" if c_canon == "heavenly_principles" else "peer_handoff",
            coordination_depth=coordination_depth + 1,
        )
        if bb is not None and bb_item_id:
            bb.resolve(bb_item_id, t_canon, str(res.get("reply") or "")[:400])
        if c_canon in SHADE_IDS and res.get("ok"):
            with self._lock:
                self._shades[c_canon]["bonds"][t_canon] = _clamp(int(self._shades[c_canon]["bonds"].get(t_canon, 0)) + 2, -100, 100)
                self._shades[t_canon]["bonds"][c_canon] = _clamp(int(self._shades[t_canon]["bonds"].get(c_canon, 0)) + 2, -100, 100)
                self._persist_locked()
        out = {
            "ok": bool(res.get("ok", True)),
            "accepted": True,
            "caller_id": c_canon,
            "target_shade_id": t_canon,
            "blackboard_id": bb_item_id or None,
            "stance": res.get("stance"),
            "reply": res.get("reply", ""),
            "tool_calls": int(res.get("tool_calls") or 0),
        }
        self._emit("celestia.shade.coordinated", {"kind": "handoff", **out})
        return out

    async def issue_targeted_decree(
        self,
        shade_ids: Sequence[str],
        goal: str,
        *,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        context: Any = None,
        runner: Any = None,
        sovereign_authorized: bool = False,
        decree_mode: str = "multi_shade",
        on_text_delta: Callable[[str], None] | None = None,
        decree_id: str | None = None,
        run_id: str | None = None,
        on_stage_delta: Callable[[int, str, str], None] | None = None,
        on_stage_thinking: Callable[[int, str, str], None] | None = None,
        on_stage_tool: Callable[[int, str, str], None] | None = None,
        provider_override: str = "",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        eff_cancel = cancel_event or getattr(context, "cancel_event", None)
        if eff_cancel is not None and eff_cancel.is_set():
            raise asyncio.CancelledError("Sovereign decree cancelled")
        pipeline: list[str] = []
        for raw_sid in shade_ids:
            canon = self.resolve_shade_alias(raw_sid)
            if canon and canon not in pipeline:
                pipeline.append(canon)
        if not pipeline:
            pipeline = list(DECREE_PIPELINE)

        eff_decree_id = str(decree_id or "").strip() or f"dec_{uuid.uuid4().hex[:8]}"
        thread_id = str(getattr(context, "thread_id", "") or getattr(tool_ctx, "thread_id", "") or "default")
        shade_meta = self.build_shade_meta(
            "heavenly_principles",
            tier=SOVEREIGN_MODEL_TIER,
            mode="decree" if decree_mode == "decree" else "multi_shade",
            participating_shades=pipeline,
        )
        shade_meta["stance"] = "sovereign"
        self._emit(
            "celestia.shade.decree_started",
            {
                "decree_id": eff_decree_id,
                "run_id": run_id,
                "goal": goal,
                "pipeline": pipeline,
                "thread_id": thread_id,
                "shade_meta": shade_meta,
            },
            priority=Priority.HIGH,
        )

        title_label = (
            "Sovereign Remediation Directive"
            if decree_mode == "remediation"
            else ("Sovereign Decree" if decree_mode == "decree" else "Multi-Shade Directive")
        )
        header = f"### {title_label} — {goal}\n\n"
        if on_text_delta:
            on_text_delta(header)

        stages: list[dict[str, Any]] = []
        exiled_takeovers: list[str] = []
        baton_lines: list[str] = []
        prev_shade: str | None = None

        for idx, sid in enumerate(pipeline):
            if eff_cancel is not None and eff_cancel.is_set():
                raise asyncio.CancelledError("Sovereign decree cancelled")
            sh = self.get_shade(sid)
            self._emit(
                "celestia.shade.decree_stage_started",
                {
                    "decree_id": eff_decree_id,
                    "run_id": run_id,
                    "thread_id": thread_id,
                    "stage_index": idx,
                    "total_stages": len(pipeline),
                    "shade_id": sid,
                    "name": sh["name"],
                    "status": sh["status"],
                },
                priority=Priority.HIGH,
            )
            if sh["status"] == "exiled":
                exiled_takeovers.append(sid)
                notice = f"The Heavenly Principles assumes [{sh['title']}] authority directly while {sh['name']} remains in Exile."
                stage = {
                    "stage_index": idx,
                    "shade_id": sid,
                    "actor": "heavenly_principles",
                    "name": "The Heavenly Principles",
                    "mood_state": "sovereign_pride",
                    "stance": "sovereign",
                    "exiled_takeover": True,
                    "text": notice,
                    "tool_calls": 0,
                }
                stages.append(stage)
                baton_lines.append(f"[{sh['name']} is EXILED — The Heavenly Principles stepped in]")
                if on_text_delta:
                    on_text_delta(f"**The Heavenly Principles** *(in place of exiled {sh['name']})*:\n{notice}\n\n")
                self._emit("celestia.shade.decree_stage", {"decree_id": eff_decree_id, "run_id": run_id, "thread_id": thread_id, **stage})
                prev_shade = sid
                continue

            baton = "\n".join(baton_lines[-3:])
            stage_task = (
                f"Objective: {goal}\n"
                + (f"What your fellow Shades already said:\n{baton}\n" if baton else "")
                + "Contribute your distinct perspective concisely in first person (do NOT repeat stage numbers or rubric labels)."
            )
            # Isolated per-stage context so intermediate decree prompts never pollute the user's chat thread
            want_stage_stream = bool(on_stage_delta or on_stage_thinking)
            stage_ctx = None
            if context is not None:
                stage_ctx = replace(
                    context,
                    thread_id=f"decree_{eff_decree_id}_{sid}",
                    stream_mode=bool(getattr(context, "stream_mode", False) or want_stage_stream),
                    cancel_event=eff_cancel,
                )
            elif tool_ctx is not None or want_stage_stream or eff_cancel is not None:
                from core.brain import BrainContext

                stage_ctx = BrainContext(
                    thread_id=f"decree_{eff_decree_id}_{sid}",
                    workspace_path=getattr(tool_ctx, "active_workspace_path", "") if tool_ctx is not None else "",
                    trust_mode=getattr(tool_ctx, "trust_mode", "full_auto") if tool_ctx is not None else "full_auto",
                    stream_mode=want_stage_stream,
                    cancel_event=eff_cancel,
                )

            is_remediation = decree_mode == "remediation"
            stage_delta_cb = (lambda d, _i=idx, _s=sid: on_stage_delta(_i, _s, d)) if on_stage_delta else None
            stage_think_cb = (lambda d, _i=idx, _s=sid: on_stage_thinking(_i, _s, d)) if on_stage_thinking else None
            stage_tool_cb = (lambda tname, _i=idx, _s=sid: on_stage_tool(_i, _s, tname)) if on_stage_tool else None

            res = await self.invoke_shade(
                sid,
                stage_task,
                brain=brain,
                registry=registry,
                tool_ctx=tool_ctx,
                context=stage_ctx,
                runner=runner,
                max_steps=4 if is_remediation else 2,
                max_calls=6 if is_remediation else 3,
                sovereign_authorized=sovereign_authorized,
                active_rival=prev_shade,
                mode="remediation" if is_remediation else ("decree" if decree_mode == "decree" else "multi_shade"),
                requester="heavenly_principles" if decree_mode in ("decree", "remediation") else "user",
                execution_source="remediation" if is_remediation else ("hp_directive" if decree_mode == "decree" else "interactive"),
                provider_override=provider_override,
                on_text_delta=stage_delta_cb,
                on_reasoning_delta=stage_think_cb,
                on_tool_start=stage_tool_cb,
                cancel_event=eff_cancel,
            )
            text_out = str(res.get("reply") or "")
            st_stance = str(res.get("stance") or "accept")
            tc_cnt = int(res.get("tool_calls") or 0)
            stage = {
                "stage_index": idx,
                "shade_id": sid,
                "actor": sid,
                "name": sh["name"],
                "mood_state": res.get("mood_state", sh["mood_state"]),
                "stance": st_stance,
                "exiled_takeover": False,
                "text": text_out,
                "tool_calls": tc_cnt,
                "ok": bool(res.get("ok", True)),
            }
            stages.append(stage)
            baton_lines.append(f"{sh['name']} ({st_stance}, tools={tc_cnt}): {text_out[:500]}")
            if on_text_delta:
                on_text_delta(f"**{sh['name']}** (`{stage['mood_state']}` • `{st_stance}`):\n{text_out}\n\n")
            self._emit("celestia.shade.decree_stage", {"decree_id": eff_decree_id, "run_id": run_id, "thread_id": thread_id, **stage})
            prev_shade = sid

        verdict = (
            f"{title_label.upper()} — {len(pipeline)} Shade stage(s) executed for [{goal[:100]}]"
            + (f" ({len(exiled_takeovers)} assumed directly by The Heavenly Principles)." if exiled_takeovers else ".")
        )
        if on_text_delta:
            on_text_delta(f"---\n*{verdict}*")

        compiled_reply = "\n\n".join(
            [
                f"### {title_label} — {goal}",
                *[
                    f"**{st['name']}** (`{st['mood_state']}` • `{st.get('stance', 'accept')}`"
                    + (" • *Throne Takeover*" if st["exiled_takeover"] else "")
                    + f"):\n{st['text']}"
                    for st in stages
                ],
                f"---\n*{verdict}*",
            ]
        )
        self._emit(
            "celestia.shade.decree_complete",
            {
                "decree_id": eff_decree_id,
                "run_id": run_id,
                "goal": goal,
                "participating_shades": pipeline,
                "exiled_takeovers": exiled_takeovers,
                "verdict": verdict,
                "stages": stages,
                "thread_id": thread_id,
                "shade_meta": shade_meta,
            },
            priority=Priority.HIGH,
        )
        return {
            "ok": True,
            "decree_id": eff_decree_id,
            "mode": decree_mode,
            "goal": goal,
            "participating_shades": pipeline,
            "exiled_takeovers": exiled_takeovers,
            "stages": stages,
            "verdict": verdict,
            "reply": compiled_reply,
            "tool_calls": sum(int(st.get("tool_calls") or 0) for st in stages),
            "shade_meta": shade_meta,
        }

    async def convene_council_of_shades(
        self,
        question: str,
        *,
        shade_ids: Sequence[str] | None = None,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        context: Any = None,
        conclave_mgr: Any = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Unified Council of Shades presided over by The Heavenly Principles AI (isolated, streaming, free-will)."""
        del on_reasoning_delta
        clean_q = str(question or "").strip()
        if not clean_q:
            raise ValueError("Council question must not be empty.")

        # Fast-path trivial greetings so "hello" never fires 4–5 expensive LLM calls
        if len(clean_q) <= 28 and _TRIVIAL_GREETING_RE.match(clean_q):
            return await self.invoke_sovereign(
                f"The User greeted the Council Chamber with '{clean_q}'. Greet them briefly as The Heavenly Principles and let them know the Council of Shades stands ready for a real question or objective.",
                brain=brain,
                registry=registry,
                tool_ctx=tool_ctx,
                context=context,
            )

        council_id = f"counc_{uuid.uuid4().hex[:8]}"
        # Select explicit seats or score top 3 domain-relevant Shades
        selected: list[str] = []
        if shade_ids:
            for raw_sid in shade_ids:
                canon = self.resolve_shade_alias(raw_sid)
                if canon and canon not in selected:
                    selected.append(canon)
        if not selected:
            scores: list[tuple[int, str]] = []
            for sid in SHADE_IDS:
                sc = 1
                sh = self.get_shade(sid)
                if sh["status"] == "exiled":
                    sc -= 10
                for auth in sh.get("authorities") or []:
                    pat = _AUTHORITY_KEYWORDS.get(auth)
                    if pat and pat.search(clean_q):
                        sc += 4
                if sid == "reason":
                    sc += 2
                if sid == "death" and re.search(r"\b(?:risk|bug|fail|crash|security|vs|trade|should|better|sql|json|lock|race)\b", clean_q, re.I):
                    sc += 2
                if sid == "space" and re.search(r"\b(?:file|disk|git|shell|build|app|ui|browser|desktop|local)\b", clean_q, re.I):
                    sc += 2
                scores.append((sc, sid))
            scores.sort(key=lambda pair: pair[0], reverse=True)
            selected = [sid for _, sid in scores[:3]]

        shade_meta = self.build_shade_meta(
            "heavenly_principles",
            tier=SOVEREIGN_MODEL_TIER,
            mode="council",
            participating_shades=selected,
        )
        shade_meta["stance"] = "sovereign"

        header = f"### Council of Shades\n**Question:** {clean_q}\n\n"
        if on_text_delta:
            on_text_delta(header)

        from core.brain import BrainContext

        # Evaluate peer RSVP if conclave manager attached (optional friction flavor)
        seat_notes: list[dict[str, Any]] = []
        prior_lines: list[str] = []
        for idx, sid in enumerate(selected):
            sh = self.get_shade(sid)
            if sh["status"] == "exiled":
                msg = f"*{sh['name']} is currently in Exile and cannot hold a Council seat.*"
                seat_notes.append({"shade_id": sid, "name": sh["name"], "stance": "appeal", "mood_state": "bitter_exile", "text": msg})
                if on_text_delta:
                    on_text_delta(f"#### {sh['name']} ({sh['title']}) — `exiled`\n{msg}\n\n")
                continue

            seat_prompt = (
                f"Council of Shades question from the User: {clean_q}\n"
                + (f"Positions already shared in the chamber:\n" + "\n".join(prior_lines) + "\n" if prior_lines else "")
                + "Give your direct position in 2–4 crisp sentences strictly from your domain lens. "
                "Challenge any flaw you see. Begin with at most one `<shade-stance stance=\"...\"/>` tag on line 1 (never repeat it, never emit `<|...|>`)."
            )
            stage_ctx = BrainContext(
                thread_id=f"council_{council_id}_{sid}",
                workspace_path=str(getattr(context, "workspace_path", "") or ""),
                trust_mode=str(getattr(context, "trust_mode", "full_auto") or "full_auto"),
                key_lane=f"stripe_{idx % 2}",
                stream_mode=bool(getattr(context, "stream_mode", False)),
                cancel_event=getattr(context, "cancel_event", None),
            )
            res = await self.invoke_shade(
                sid,
                seat_prompt,
                brain=brain,
                registry=registry,
                tool_ctx=tool_ctx,
                context=stage_ctx,
                max_steps=1,
                max_calls=2,
                active_rival=(selected[idx - 1] if idx > 0 else None),
                mode="council",
                requester="heavenly_principles",
                allow_exiled_dialogue=True,
            )
            txt = str(res.get("reply") or "").strip()
            st_val = str(res.get("stance") or "accept")
            seat_notes.append(
                {
                    "shade_id": sid,
                    "name": sh["name"],
                    "title": sh["title"],
                    "stance": st_val,
                    "mood_state": res.get("mood_state", sh["mood_state"]),
                    "text": txt,
                }
            )
            prior_lines.append(f"- {sh['name']} ({sh['title']}, stance={st_val}): {txt[:280]}")
            if on_text_delta:
                on_text_delta(f"#### {sh['name']} ({sh['title']}) — `{st_val}`\n{txt}\n\n")

        # Sovereign Ruling by The Heavenly Principles
        ruling_prompt = (
            f"The User brought this question to the Council of Shades:\n{clean_q}\n\n"
            f"What your Shades argued:\n" + "\n".join(prior_lines) + "\n\n"
            "Deliver your **Sovereign Ruling** directly to the User in crisp Markdown: "
            "(1) clear recommendation/answer, (2) brief note of any meaningful clash or Shade refusal/rebellion, and "
            "(3) concrete next step. Do NOT dump internal rubrics, round numbers, or meta-commentary."
        )
        ruling_ctx = BrainContext(
            thread_id=f"council_{council_id}_hp",
            workspace_path=str(getattr(context, "workspace_path", "") or ""),
            trust_mode=str(getattr(context, "trust_mode", "full_auto") or "full_auto"),
            stream_mode=bool(getattr(context, "stream_mode", False)),
            cancel_event=getattr(context, "cancel_event", None),
        )
        ruling_res = await self.invoke_sovereign(
            ruling_prompt,
            brain=brain,
            registry=None,
            tool_ctx=tool_ctx,
            context=ruling_ctx,
            include_history=False,
        )
        ruling_text = str(ruling_res.get("reply") or "").strip()
        if on_text_delta:
            on_text_delta(f"#### Sovereign Ruling — The Heavenly Principles\n{ruling_text}")

        compiled_md = header + "".join(
            f"#### {sn['name']} ({sn.get('title', 'Shade')}) — `{sn['stance']}`\n{sn['text']}\n\n"
            for sn in seat_notes
        ) + f"#### Sovereign Ruling — The Heavenly Principles\n{ruling_text}"

        # Archive in Conclave manager when available
        if conclave_mgr is not None and hasattr(conclave_mgr, "_append_revision"):
            try:
                now_s = _now_iso()
                rec = {
                    "id": council_id,
                    "revision": 1,
                    "ts_start": now_s,
                    "ts_end": now_s,
                    "duration_ms": 0,
                    "mode": "council_of_shades",
                    "trigger": "chat_council",
                    "caller_id": "heavenly_principles",
                    "invitee_ids": selected,
                    "attendees": selected,
                    "supervised": True,
                    "purpose": "council",
                    "topic": clean_q,
                    "status": "completed",
                    "rsvps": {
                        sn["shade_id"]: {"decision": "mandatory", "score": 100, "reply": f"{sn['name']} took seat ({sn['stance']}).", "ts": now_s}
                        for sn in seat_notes
                    },
                    "transcript": [
                        {
                            "round": 1,
                            "ts": now_s,
                            "speaker_id": sn["shade_id"],
                            "mood_state": sn["mood_state"],
                            "stance": sn["stance"],
                            "tier": "council",
                            "model": "council",
                            "tokens_in": 0,
                            "tokens_out": 0,
                            "text": sn["text"],
                        }
                        for sn in seat_notes
                    ] + [
                        {
                            "round": 2,
                            "ts": now_s,
                            "speaker_id": "heavenly_principles",
                            "mood_state": "sovereign_pride",
                            "stance": "sovereign",
                            "tier": SOVEREIGN_MODEL_TIER,
                            "model": str(ruling_res.get("model") or SOVEREIGN_MODEL_TIER),
                            "tokens_in": 0,
                            "tokens_out": 0,
                            "text": ruling_text,
                        }
                    ],
                    "interventions": [],
                    "bond_deltas": [],
                    "psyche_deltas": {},
                    "accord": None,
                    "token_usage": {"model": "council", "tier": "mixed", "total_tokens": 0, "est_usd": 0.0},
                }
                conclave_mgr._append_revision(rec)
            except Exception:
                logger.debug("Failed archiving Council of Shades session", exc_info=True)

        return {
            "ok": True,
            "council_id": council_id,
            "mode": "council",
            "question": clean_q,
            "participating_shades": selected,
            "seats": seat_notes,
            "ruling": ruling_text,
            "reply": compiled_md,
            "stance": "sovereign",
            "shade_meta": shade_meta,
            "provider": str(ruling_res.get("provider") or "heavenly_principles"),
            "model": "council-of-shades",
        }

    async def issue_sovereign_decree(
        self,
        goal: str,
        *,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        context: Any = None,
        runner: Any = None,
        sovereign_authorized: bool = False,
        on_text_delta: Callable[[str], None] | None = None,
        decree_id: str | None = None,
        run_id: str | None = None,
        on_stage_delta: Callable[[int, str, str], None] | None = None,
        on_stage_thinking: Callable[[int, str, str], None] | None = None,
        on_stage_tool: Callable[[int, str, str], None] | None = None,
        provider_override: str = "",
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        return await self.issue_targeted_decree(
            DECREE_PIPELINE,
            goal,
            brain=brain,
            registry=registry,
            tool_ctx=tool_ctx,
            context=context,
            runner=runner,
            sovereign_authorized=sovereign_authorized,
            decree_mode="decree",
            on_text_delta=on_text_delta,
            decree_id=decree_id,
            run_id=run_id,
            on_stage_delta=on_stage_delta,
            on_stage_thinking=on_stage_thinking,
            on_stage_tool=on_stage_tool,
            cancel_event=cancel_event,
        )
