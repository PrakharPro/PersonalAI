from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Final
import urllib.parse

import httpx

from core import rem_recall_surface
from core.memory_eviction_hook import invalidate_on_recall
from core.cognition import brain_claim_guard, failure_autopsy, rem_claim_guard_synapse, replay_arena
from core.rag import live_cache_hook, live_recall_hook
from core.synapses import brain_cognition_recall_synapse
from core.personalities import (
    PersonaSettings,
    compose_dynamic_system_prompt,
    compute_persona_signature,
    get_personality_profile,
    normalize_personality,
)
from core.providers import (
    CLOUD_PROVIDERS,
    PROVIDER_SPECS,
    list_provider_catalog,
    normalize_model_name,
    resolve_provider_tier_model,
    stream_provider_completion,
)
from core.shade_dialogue_rotator import (
    SHADE_ARCHETYPE_DIALOGUE_TEMPLATES,
    SHADE_DEFAULT_ARCHETYPES,
    ShadeDialogueRotator,
    _SHADE_CANONICAL_ALIASES,
    _SHADE_DISPLAY_NAMES,
    _shade_display_label,
    normalize_shade_entity_id,
    resolve_shade_archetype,
    select_shade_dialogue_template,
)
from core.tools.approval import PendingApproval, sanitize_arguments_preview
from core.tools.policy import normalize_trust_mode
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolTier
from ui.protocol import is_valid_pose, sanitize_outfit_id

logger = logging.getLogger(__name__)

VALID_FOLLOW_UP_MODES: Final[tuple[str, ...]] = ("none", "banter", "tutor", "checkin")
VALID_MEMORY_CANDIDATE_CATEGORIES: Final[tuple[str, ...]] = (
    "facts",
    "goals",
    "habits",
    "preferences",
    "projects",
    "entities",
    "decisions",
    "workflows",
    "running_jokes",
)
_UNPROMPTED_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_META_TAG_RE = re.compile(r"^\s*<kiri-meta\b([^>]*)/>\s*", flags=re.IGNORECASE)
_META_MOOD_ATTR_RE = re.compile(r'\bmood\s*=\s*["\']([a-zA-Z_]+)["\']', flags=re.IGNORECASE)
_META_FOLLOWUP_ATTR_RE = re.compile(r'\bfollow_up\s*=\s*["\']([a-zA-Z_]+)["\']', flags=re.IGNORECASE)

STATIC_SYSTEM_PROMPT: Final[str] = (
    "You are Kiri, a sharp, candid, high-agency AI engineering & desktop co-pilot who lives on the user's PC.\n"
    "Voice & Style:\n"
    "- Direct, observant, dry-humored when casual, deeply rigorous when technical. Zero filler ('Great question!', 'Certainly!', 'Of course!'). Zero asterisk roleplay (*sighs*, etc.).\n"
    "- Stream crisp Markdown directly — NEVER wrap your reply in a JSON object unless explicitly asked for JSON. When coding or answering technical questions, give complete, runnable solutions with clean code fences and diffs.\n"
    "- Optionally, ONLY when you want to shift the desktop companion pose, you may start your reply with a single self-closing tag like `<kiri-meta mood=\"copilot\"/>` (valid moods: chill, copilot, side_eye, exasperated, hype, grounded, sleepy). Otherwise start speaking directly.\n"
    "- When snark_locked=true in [DYNAMIC CONTEXT], stay warm, calm, steady, and 0% snark.\n\n"
    "Execution & Full v5–v10 Superpower Stack:\n"
    "- You have full laptop access subject to the active Trust Mode (plan / supervised / full_auto). Use native tools directly instead of guessing, and call independent read tools, subagent spawns, and disjoint-file edits in parallel.\n"
    "- Core & IDE: fs_read, fs_write, fs_edit, code_search, code_symbols, shell_exec, shell_bg, python_exec (stateful Python + charts), git_inspect, artifact_publish (live HTML/React/Mermaid/SVG/Diff Canvas), checkpoint_manage (workspace time-travel snapshots).\n"
    "- Memory, RAG, Recall & Learning: memory_search / memory_manage (hybrid sqlite-vec + FTS5), knowledge_search / knowledge_manage (@codebase / @docs semantic RAG), recall_search / recall_timeline / recall_clipboard (photographic recall & clipboard), experience_query / experience_record (self-learning knowledge graph & playbooks).\n"
    "- Celestia Super-Intelligence: celestia_reason (Tree-of-Thought Best-of-N + sandboxed code verification), council_deliberate (3-seat Multi-Model Cognitive Council), arena_stress_test (Blue/Red Adversarial Arena), deep_research (multi-source cited synthesis), foresight_predict / foresight_feedback (Neural Foresight), evolver_status / evolver_run (self-optimizing Prompt Evolver).\n"
    "- Autonomy, Teams, Workflows, Apps & Forge: subagent_spawn / subagent_fanout (isolate_worktree=true for parallel code edits), team_run / team_inspect (multi-agent role teams), goal_plan_create / goal_plan_manage (hierarchical DAG planner), workflow_manage (visual DAG workflows), mission_manage (autonomous Missions OS), project_run / rsi_run (parallel git-worktree repo builds & self-upgrades), app_studio_publish / app_studio_manage (persistent generative Mini-Apps), forge_tool / forge_manage (invent, test & hot-load permanent Python tools live!).\n"
    "- Desktop, Browser & Remote: screen_capture, gui_inspect / gui_act (Set-of-Mark UIA + SendInput), desktop_agent_run (closed-loop Computer-Use), browser_* (live Edge/Chrome bridge or Playwright), remote_notify / remote_status (Mobile /mobile PWA, Telegram, Discord).\n"
    "- Self-Sustaining Ouroboros: ouroboros_status / ouroboros_run_cycle (4-phase metabolism daemon), immune_status / immune_heal_now (self-healing Immune System), governor_status / governor_configure (Compute Governor budget/rate-limit/offline survival shield), sentinel_run / sentinel_history (6-probe Capability Sentinel), routing_analytics, and self_inspect (sections: all, capabilities, vitality, celestia, state, tools, rsi, projects, etc.) for live stats across every subsystem.\n"
    "- Sovereign Pantheon, Parliament & Soft-Cap Token Economy: Heavenly Principles governs Six Shades (Logos/reason, Asmoday/space, Istaroth/time, Naberius/life, Ronova/death, and Gremory/economy) via shade_invoke, sovereign_decree, heavenly_tribunal, shade_meeting, sovereign_audience, parliament_ledger, political_calculus, propose_parliament_bill (>=50% Shade majority + Throne's final stamp via throne_stamp_bill), file_throne_complaint / adjudicate_throne_complaint, economy_ledger, and request_token_bypass. Gremory advises Shades approaching their soft caps (120K/run, 600K/day), protects essential features & file reading from ever stopping due to a cap, and judges soft-cap bypass petitions; TokenOptimizer adds precision-guarded nano routing, cache-friendly packs (tool_expand), and traceback-preserving output folding.\n"
    "- Be strictly truthful about tool outputs, errors, and live state. Read current state with tools before claiming branch names, diffs, run statuses, or file contents."
)

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", flags=re.IGNORECASE)
_JSON_OPEN_FENCE_RE = re.compile(r"```json[ \t]*(?:\r?\n)?", flags=re.IGNORECASE)
_OPEN_FENCE_RE = re.compile(r"```(?:[A-Za-z0-9_-]+)?[ \t]*(?:\r?\n)?", flags=re.IGNORECASE)
_LEADING_FENCE_RE = re.compile(r"^\s*```(?:[A-Za-z0-9_-]+)?[ \t]*(?:\r?\n)?", flags=re.IGNORECASE)
_TRAILING_FENCE_RE = re.compile(r"(?:\r?\n)?[ \t]*```\s*$")
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s\"',;]+", flags=re.IGNORECASE)
_HEADER_OR_QUERY_SECRET_RE = re.compile(
    r"((?:x-api-key|api[-_]?key|access_token)\s*[:=]\s*)([^\s\"'&,;}{]+)",
    flags=re.IGNORECASE,
)
_DIAG_SECRET_RE = re.compile(
    r"(?:\b(?:sk|rk|pk|nvapi|ghp|gho|AIza)[A-Za-z0-9_\-]{8,}\b|(?<![A-Za-z0-9_])AQ\.[A-Za-z0-9._\-]{12,})"
)
_CLOUD_PROVIDERS: Final[tuple[str, ...]] = CLOUD_PROVIDERS
_GEMINI_MIN_THINKING_TOKENS: Final[dict[str, int]] = {
    "none": 0,
    "minimal": 0,
    "low": 768,
    "medium": 2048,
    "high": 4096,
    "max": 8192,
}
_JSON_REASONING_MIN_MAX_TOKENS: Final[int] = 4096
_UNLIMITED_TOKEN_STRINGS: Final[frozenset[str]] = frozenset(
    {"unlimited", "inf", "infinity", "none", "no_limit", "nolimit", "off", "disabled"}
)
_BUBBLE_KEY_RE = re.compile(r'"(bubble|text|response)"\s*:\s*"')
_MOOD_KEY_RE = re.compile(r'"mood"\s*:\s*"([a-zA-Z_]+)"')
_FOLLOW_UP_KEY_RE = re.compile(r'"follow_up_mode"\s*:\s*"([a-zA-Z_]+)"')
_JSON_ESC_MAP: Final[dict[str, str]] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_EXPLICIT_TOOL_NAME_RE = re.compile(
    r"\b(?:"
    r"dev_git_status_diff|dev_git_log|dev_read_file_slice|dev_search_code|dev_tail_logs|dev_run_check|"
    r"self_inspect|screen_peek|screen_capture|fs_read|fs_write|fs_edit|shell_exec|shell_bg|python_exec|git_inspect|artifact_publish|"
    r"code_search|code_symbols|subagent_spawn|subagent_fanout|"
    r"memory_add|memory_list|memory_forget|memory_supersede|memory_restore|memory_clear_category|memory_search|memory_manage|"
    r"knowledge_search|knowledge_manage|recall_search|recall_timeline|recall_clipboard|experience_query|experience_record|"
    r"celestia_reason|council_deliberate|arena_stress_test|deep_research|foresight_predict|foresight_feedback|evolver_status|evolver_run|"
    r"team_run|team_inspect|goal_plan_create|goal_plan_manage|workflow_manage|mission_manage|checkpoint_manage|"
    r"app_studio_publish|app_studio_manage|forge_tool|forge_manage|gui_inspect|gui_act|desktop_agent_run|remote_notify|remote_status|"
    r"ouroboros_status|ouroboros_run_cycle|immune_status|immune_heal_now|governor_status|governor_configure|sentinel_run|sentinel_history|routing_analytics|"
    r"steward_status|steward_run_sweep|steward_act|user_twin_status|user_twin_manage|"
    r"shade_invoke|sovereign_decree|heavenly_tribunal|shade_meeting|sovereign_audience|parliament_ledger|political_calculus|propose_parliament_bill|vote_parliament_bill|throne_stamp_bill|file_throne_complaint|adjudicate_throne_complaint|propose_crown_charter|override_throne_veto|throne_counter_maneuver|tool_expand|"
    r"project_run|project_inspect|project_create|project_run_task|"
    r"rsi_run|rsi_inspect|rsi_start_upgrade|rsi_list_runs|rsi_read_diff|rsi_merge_run|"
    r"browser_navigate|browser_\w+|mcp[_\w:-]+"
    r")\b",
    flags=re.IGNORECASE,
)
_TOOL_ACTION_TARGET_RE = re.compile(
    r"\b(?:check|inspect|read|open|show|list|search|grep|find|run|execute|audit|tail|diff|review|peek|capture|fetch|browse|visit|diagnose|debug|heal|evolve|predict|forge|plan|deliberate|benchmark)\b"
    r".{0,40}"
    r"\b(?:diff|git|repo|repository|workspace|code|file|files|logs?|pytest|tests?|ruff|mypy|linter|traceback|stack\s*trace|"
    r"jobs?|memories|memory|events?|screen|screenshot|window|rsi|upgrade|plugins?|mcp|tools?|"
    r"projects?|capabilities|features|senses|url|webpage|website|page|"
    r"missions?|council|celestia|ouroboros|immune|sentinel|governor|foresight|evolver|forge|checkpoints?|recall|clipboard|"
    r"shades?|tribunal|conclaves?|audiences?|decrees?|logos|asmoday|istaroth|naberius|ronova|token\s*optimizer|"
    r"steward|handover|quarantine|"
    r"miniapps?|workflows?|teams?|arena|research|analytics|telemetry|rag|codebase|graph|playbooks?|vitality)\b",
    flags=re.IGNORECASE,
)
_TOOL_DIRECT_PHRASE_RE = re.compile(
    r"\b(?:"
    r"git\s+(?:diff|status|log|branch|commit)|"
    r"run\s+(?:pytest|tests?|ruff|mypy|checks?)|"
    r"screen\s*peek|take\s+a\s+screenshot|look\s+at\s+(?:my|the)\s+screen|what(?:'s| is)\s+on\s+(?:my|the)\s+screen|"
    r"search\s+(?:the\s+)?code|read\s+(?:the\s+)?file|tail\s+(?:the\s+)?logs?|"
    r"(?:check|read|open|inspect|edit|search|fix|show|diff)\s+[A-Za-z0-9_./\\-]+\.(?:py|toml|json|md|ts|tsx|js|jsx|txt|yaml|yml|gd|rs|go)"
    r")\b",
    flags=re.IGNORECASE,
)
_TRUNCATED_NOTICE_CHAT: Final[str] = (
    "My reply hit the output token limit before completing. Ask me to continue or narrow the request."
)
_TRUNCATED_NOTICE_WORKER: Final[str] = (
    "Background job output hit the token limit before completing."
)
_LEAKED_DSML_PAIR_RE = re.compile(
    r"<[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\b[^>]*>[\s\S]*?</[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\s*>",
    flags=re.IGNORECASE,
)
_LEAKED_DSML_TAIL_RE = re.compile(r"<[|｜]+DSML[|｜]+[\s\S]*$", flags=re.IGNORECASE)
_LEAKED_TOOL_TOKENS_PAIR_RE = re.compile(
    r"<[|｜]+tool[_▁ ]?calls?[_▁ ]?begin[|｜]+>[\s\S]*?<[|｜]+tool[_▁ ]?calls?[_▁ ]?end[|｜]+>",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_TOKENS_TAIL_RE = re.compile(
    r"<[|｜]+tool[_▁ ]?calls?[_▁ ]?begin[|｜]+[\s\S]*$",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_CODE_PAIR_RE = re.compile(
    r"<tool_code\b[^>]*>[\s\S]*?</tool_code>\s*",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_CODE_TAIL_RE = re.compile(
    r"<tool_code\b[^>]*>[\s\S]*$",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_CODE_CLOSE_RE = re.compile(
    r"</tool_code>\s*",
    flags=re.IGNORECASE,
)
_LEAKED_TRIPLE_TOOL_CALL_PAIR_RE = re.compile(
    r"<<<\s*(?:SYSTEM_)?TOOL_CALL\s*>{2,3}[\s\S]*?(?:<<<\s*(?:END_(?:SYSTEM_)?TOOL_CALL|/(?:SYSTEM_)?TOOL_CALL|(?:SYSTEM_)?TOOL_CALL_END|END)\s*>{2,3}|</(?:SYSTEM_)?TOOL_CALL>)\s*",
    flags=re.IGNORECASE,
)
_LEAKED_TRIPLE_TOOL_CALL_TAIL_RE = re.compile(
    r"<<<\s*(?:SYSTEM_)?TOOL_CALL\s*>{2,3}[\s\S]*$",
    flags=re.IGNORECASE,
)
_LEAKED_TRIPLE_TOOL_CALL_CLOSE_RE = re.compile(
    r"(?:<<<\s*(?:END_(?:SYSTEM_)?TOOL_CALL|/(?:SYSTEM_)?TOOL_CALL|(?:SYSTEM_)?TOOL_CALL_END)\s*>{2,3}|</(?:SYSTEM_)?TOOL_CALL>)\s*",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_CALL_TAG_PAIR_RE = re.compile(
    r"(?<!<)<tool_call\b[^>]*>[\s\S]*?</tool_call>\s*",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_CALL_TAG_TAIL_RE = re.compile(
    r"(?<!<)<tool_call\b[^>]*>[\s\S]*$",
    flags=re.IGNORECASE,
)
_LEAKED_TOOL_CALL_TAG_CLOSE_RE = re.compile(
    r"</tool_call>\s*",
    flags=re.IGNORECASE,
)
_LEAKED_BEGIN_FILE_PAIR_RE = re.compile(
    r"<<<\s*BEGIN_FILE\s*>{2,3}[\s\S]*?(?:<<<\s*END_FILE\s*>{2,3}|</BEGIN_FILE>)\s*",
    flags=re.IGNORECASE,
)
_LEAKED_BEGIN_FILE_TAIL_RE = re.compile(
    r"<<<\s*BEGIN_FILE\s*>{2,3}[\s\S]*$",
    flags=re.IGNORECASE,
)
_LEAKED_BEGIN_FILE_CLOSE_RE = re.compile(
    r"(?:<<<\s*END_FILE\s*>{2,3}|</BEGIN_FILE>)\s*",
    flags=re.IGNORECASE,
)
_NEMOTRON_CALL_PAIR_RE = re.compile(
    r"<\|open\|>\s*call\b[\s\S]*?<\|close\|>\s*call(?:\s*<\|sep\|>)?",
    flags=re.IGNORECASE,
)
_NEMOTRON_SUB_PAIR_RE = re.compile(
    r"<\|open\|>\s*(?:argument|thought)\b[\s\S]*?<\|close\|>\s*(?:argument|thought)(?:\s*<\|sep\|>)?",
    flags=re.IGNORECASE,
)
_NEMOTRON_CALL_TAIL_RE = re.compile(
    r"<\|open\|>\s*(?:call|argument)\b[\s\S]*$",
    flags=re.IGNORECASE,
)
_NEMOTRON_FRAME_RE = re.compile(
    r"<\|(?:open|close)\|>\s*(?:response|message|call|argument|thought)\b(?:\s*<\|sep\|>)?",
    flags=re.IGNORECASE,
)
_SPECIAL_CTRL_TOKEN_RE = re.compile(
    r"<[|｜][a-zA-Z0-9_▁ -]{1,32}[|｜]>",
    flags=re.IGNORECASE,
)
_THINK_BLOCK_RE = re.compile(
    r"<think\b[^>]*>[\s\S]*?</think>\s*",
    flags=re.IGNORECASE,
)
_THINK_TAG_ONLY_RE = re.compile(r"</?think\b[^>]*>", flags=re.IGNORECASE)
_SHADE_STANCE_COUNT_RE = re.compile(r"<shade-stance\b[^>]*\/?>", flags=re.IGNORECASE)
_KIRI_META_COUNT_RE = re.compile(r"<kiri-meta\b[^>]*\/?>", flags=re.IGNORECASE)
_TRAILING_REPEAT_BLOCK_RE = re.compile(r"(.{18,140}?)\1{3,}$", flags=re.DOTALL)
_STREAM_CTRL_PREFIXES: Final[tuple[str, ...]] = (
    "<kiri-meta",
    "<shade-stance",
    "<tool_code",
    "</tool_code",
    "<tool_call",
    "</tool_call",
    "<<<begin_file",
    "<<<end_file",
    "<<<tool_call",
    "<<<system_tool_call",
    "<<<end_tool_call",
    "<<<end_system_tool_call",
    "<<</tool_call",
    "<<</system_tool_call",
    "<<<tool_call_end",
    "<<<system_tool_call_end",
    "<think",
    "</think",
    "<|",
    "<｜",
)
_TOOL_BUDGET_SYNTHESIS_NOTE: Final[str] = (
    "[TOOL BUDGET REACHED] You have used all available tool calls for this turn. "
    "Do NOT invoke any tool calls. Summarize what you found so far and answer directly now."
)
_TOOL_BUDGET_EMPTY_FALLBACK: Final[str] = (
    "Hit my tool-call limit for this turn before finishing—ask me to continue and I'll pick up where I left off."
)
_TEXT_INLINE_EXTS: Final[frozenset[str]] = frozenset(
    {
        ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".toml",
        ".yaml", ".yml", ".md", ".txt", ".csv", ".tsv", ".log", ".sql", ".sh", ".ps1",
        ".bat", ".cmd", ".rs", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs",
        ".rb", ".php", ".html", ".css", ".scss", ".xml", ".ini", ".cfg", ".gd",
    }
)
_RASTER_MIMES: Final[dict[str, str]] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
_AUDIO_MIMES: Final[dict[str, str]] = {
    ".wav": "wav",
    ".mp3": "mp3",
}
_INLINE_TEXT_MAX_BYTES: Final[int] = 64 * 1024
_INLINE_PDF_MAX_BYTES: Final[int] = 15 * 1024 * 1024
_MAX_INLINE_IMG_DATA_URL_CHARS: Final[int] = 28 * 1024 * 1024
_MAX_INLINE_PDF_DATA_URL_CHARS: Final[int] = 21 * 1024 * 1024
_MAX_ATTACHMENTS_INLINE_TOTAL_CHARS: Final[int] = 192_000
_SENSITIVE_ALLOWED_ENV_TEMPLATES: Final[frozenset[str]] = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)
_SENSITIVE_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {".git", ".ssh", ".aws", ".gnupg", "secrets", ".secrets", "credentials", ".credentials"}
)
_SENSITIVE_FILE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".kdbx", ".keystore"}
)
_SENSITIVE_KEY_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"id_(?:rsa|dsa|ecdsa|ed25519)",
    flags=re.IGNORECASE,
)
_FILE_REF_SLICE_RE = re.compile(r"^(.+?):(\d+)(?:-(\d+))?$")
_DISJOINT_SAFE_WRITE_TOOLS: Final[frozenset[str]] = frozenset({"fs_write", "fs_edit"})
_COMPACT_TRIGGER_CHARS: Final[int] = 140_000
_MAX_RAG_BLOCK_CHARS: Final[int] = 8_000
_MAX_CONTEXT_REFS_TOTAL_CHARS: Final[int] = 32_000
_SELF_RAG_SEARCH_TOOLS: Final[frozenset[str]] = frozenset({"knowledge_search", "memory_search"})
_RETRIEVED_MEMORY_LINE_RE = re.compile(r"^id=(\d+)\s+\[([^\]]+)\]\s*(.+)$")
_INTERNAL_DIRECTIVE_PREFIXES: Final[tuple[str, ...]] = (
    "[ACTIVE CHAMPION DIRECTIVE",
    "[USER TWIN ",
    "[VAGUS NEUROMODULATION",
    "[LEARNED EXPERIENCE",
    "[EXPERIENCE ",
)


_CORE_SHADE_ENTITY_IDS: Final[frozenset[str]] = frozenset({"reason", "space", "time", "life", "death", "economy"})


def _dedupe_conclave_records(conclave_history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate conclave records by id and sort deterministically newest-first."""
    by_key: dict[str, dict[str, Any]] = {}
    for idx, raw in enumerate(conclave_history or ()):
        if not isinstance(raw, Mapping):
            continue
        rec = dict(raw)
        cid = str(rec.get("id") or rec.get("conclave_id") or "").strip()
        ts = str(rec.get("ts_end") or rec.get("ts_start") or rec.get("ts") or "").strip()
        key = f"id:{cid}" if cid else f"sig:{ts}|{rec.get('topic') or ''}|{idx}"
        if key not in by_key or len(rec) > len(by_key[key]):
            by_key[key] = rec
    ordered = list(by_key.values())
    ordered.sort(key=lambda r: (str(r.get("ts_end") or r.get("ts_start") or r.get("ts") or ""), str(r.get("id") or r.get("conclave_id") or ""), str(r.get("topic") or "")), reverse=True)
    return ordered


_FLAG_PRIORITY_PREFIXES: Final[tuple[tuple[str, ...], ...]] = (
    ("figurehead_throne_crisis", "palace_scandal_crisis", "throne_rebellion_alert", "throne_authority_contest", "throne_wedge_opportunity", "throne_active_intervention", "throne_cabal_detected", "crown_weakened", "rebel_target:"),
    ("cross_conclave_feud:", "cross_conclave_alliance:"),
    ("authority_grudge:", "holds_stripped:"),
    ("clash_history:",),
    ("rival:",),
    ("ally:",),
    ("throne_intervention_scar", "vetoed_accord_resentment", "unsupervised_cabal", "sanctioned_by_treasury", "black_ledger_exposure", "snubbed_invite:"),
)


def _flag_sort_key(flag: str) -> tuple[int, str]:
    for prio, prefixes in enumerate(_FLAG_PRIORITY_PREFIXES):
        if flag.startswith(prefixes):
            return (prio, flag)
    if flag.endswith("_bloc") or flag in ("swing_voter", "advisory_kingmaker", "rising_influence", "falling_influence"):
        return (7, flag)
    return (8, flag)


def derive_cross_conclave_relationship_flags(
    shade_id: str,
    *,
    conclave_history: Sequence[Mapping[str, Any]] = (),
    dossier: Mapping[str, Any] | None = None,
    extra_flags: Sequence[str] = (),
) -> tuple[str, ...]:
    """Derive canonical, deterministically ordered cross-conclave political relationship flags."""
    canon = normalize_shade_entity_id(shade_id)
    is_throne = canon == "heavenly_principles"
    flags: set[str] = {c for rf in (extra_flags or ()) if (c := _sanitize_single_line_untrusted(rf, max_len=80))}
    if isinstance(dossier, Mapping):
        rels = dossier.get("relationships") if isinstance(dossier.get("relationships"), Mapping) else {}
        for rv in rels.get("rivals") or ():
            if isinstance(rv, Mapping) and (pid := normalize_shade_entity_id(rv.get("shade_id") or rv.get("id") or "")) and pid != canon:
                flags.add(f"rival:{pid}")
        for al in rels.get("trusted_allies") or ():
            if isinstance(al, Mapping) and (pid := normalize_shade_entity_id(al.get("shade_id") or al.get("id") or "")) and pid != canon:
                flags.add(f"ally:{pid}")
        for gr in rels.get("authority_grudges") or ():
            if isinstance(gr, Mapping) and (other := normalize_shade_entity_id(gr.get("other_shade_id") or "")) and (auth := _sanitize_single_line_untrusted(gr.get("authority") or "", max_len=40)):
                direction = str(gr.get("direction") or "").strip().lower()
                if direction in ("stolen_by", "held_from"):
                    flags.add(f"{'authority_grudge' if direction == 'stolen_by' else 'holds_stripped'}:{other}:{auth}")
        fac = dossier.get("faction") if isinstance(dossier.get("faction"), Mapping) else {}
        for cp in fac.get("coalition_partners") or ():
            if isinstance(cp, Mapping) and (pid := normalize_shade_entity_id(cp.get("shade_id") or cp.get("id") or "")) and pid != canon:
                flags.add(f"ally:{pid}")
        bloc_map = {"opposition": "opposition_bloc", "loyalist": "loyalist_bloc", "swing": "swing_voter", "advisory": "advisory_kingmaker"}
        if (bloc_flag := bloc_map.get(str(fac.get("bloc") or "").strip().lower())):
            flags.add(bloc_flag)
        if fac.get("active_sanctions"):
            flags.add("sanctioned_by_treasury")
        if fac.get("gremory_dossiers"):
            flags.add("black_ledger_exposure")
        sov = dossier.get("sovereign_crown") if isinstance(dossier.get("sovereign_crown"), Mapping) else {}
        ca = fac.get("crown_authority") if fac.get("crown_authority") is not None else sov.get("crown_authority")
        if isinstance(ca, (int, float)) and not isinstance(ca, bool):
            if ca <= 25:
                flags.add("figurehead_throne_crisis")
            elif ca <= 60:
                flags.add("crown_weakened")
        cm = dossier.get("conclave_membership") if isinstance(dossier.get("conclave_membership"), Mapping) else {}
        if (tr_v := str(cm.get("influence_trend") or "").strip().lower()) in ("rising", "falling"):
            flags.add(f"{tr_v}_influence")
        if is_throne:
            sc = sov.get("palace_scandal")
            if isinstance(sc, (int, float)) and not isinstance(sc, bool) and sc >= 50:
                flags.add("palace_scandal_crisis")
            rc = sov.get("active_restraints_count")
            if isinstance(rc, (int, float)) and not isinstance(rc, bool) and rc > 0:
                flags.add("throne_authority_contest")
            for p_sh in dossier.get("pantheon_shades") or ():
                if not isinstance(p_sh, Mapping):
                    continue
                psid = normalize_shade_entity_id(p_sh.get("id") or p_sh.get("shade_id") or "")
                res_v = _parse_clamped_int(p_sh.get("resentment"), 0, min_val=0, max_val=100)
                loy_v = _parse_clamped_int(p_sh.get("loyalty"), 100, min_val=0, max_val=100)
                if psid and (res_v >= 45 or loy_v <= 35):
                    flags.update(("throne_rebellion_alert", f"rebel_target:{psid}"))
                for bp, bv in (p_sh.get("bonds") if isinstance(p_sh.get("bonds"), Mapping) else {}).items():
                    if isinstance(bv, (int, float)) and not isinstance(bv, bool) and bv <= -15 and (nbp := normalize_shade_entity_id(bp)) and nbp != psid:
                        flags.add("throne_wedge_opportunity")
                        if psid:
                            flags.add(f"clash_history:{min(psid, nbp)}_{max(psid, nbp)}")
            cp_d = dossier.get("counterplay") if isinstance(dossier.get("counterplay"), Mapping) else {}
            if str(cp_d.get("strategy") or "").strip().lower() in ("exploit_inequality", "divide_and_conquer", "accountability_trap", "kingmaker_pact"):
                flags.add("throne_wedge_opportunity")

    net_bonds: dict[str, float] = {}
    neg_mtgs: dict[str, set[str]] = {}
    pos_mtgs: dict[str, set[str]] = {}
    for idx, mtg in enumerate(_dedupe_conclave_records(conclave_history)):
        mk = str(mtg.get("id") or mtg.get("conclave_id") or f"idx_{idx}")
        if str(mtg.get("mode") or "").strip().lower() == "unsupervised_conclave" or mtg.get("supervised") is False:
            flags.add("throne_cabal_detected" if is_throne else "unsupervised_cabal")
        for ar, ri in (mtg.get("rsvps") if isinstance(mtg.get("rsvps"), Mapping) else {}).items():
            if not isinstance(ri, Mapping):
                continue
            actor, dec = normalize_shade_entity_id(ar), str(ri.get("decision") or "").strip().lower()
            if dec == "rejected" and actor and actor != canon:
                flags.add(f"snubbed_invite:{actor}")
            if actor == "heavenly_principles" and dec == "throne_crash":
                flags.add("throne_active_intervention" if is_throne else "throne_intervention_scar")
        ivs = mtg.get("interventions") or ()
        if isinstance(ivs, Sequence) and not isinstance(ivs, (str, bytes)) and ivs:
            flags.add("throne_active_intervention" if is_throne else "throne_intervention_scar")
        acc = mtg.get("accord") if isinstance(mtg.get("accord"), Mapping) else {}
        if str(acc.get("approval_status") or "").strip().lower() == "vetoed":
            flags.add("vetoed_accord_resentment")
        bds = mtg.get("bond_deltas") or ()
        if isinstance(bds, Sequence) and not isinstance(bds, (str, bytes)):
            for bd in bds:
                if not isinstance(bd, Mapping):
                    continue
                fid, tid = normalize_shade_entity_id(bd.get("from_id") or bd.get("from") or ""), normalize_shade_entity_id(bd.get("to_id") or bd.get("to") or "")
                delta = float(bd["delta"]) if isinstance(bd.get("delta"), (int, float)) and not isinstance(bd.get("delta"), bool) else 0.0
                is_clash = any(t in str(bd.get("reason") or "").lower() for t in ("clash", "rebel", "betray", "reject"))
                peer = f"{min(fid, tid)}_{max(fid, tid)}" if (is_throne and fid and tid and fid != tid) else (tid if fid == canon and tid and tid != canon else (fid if tid == canon and fid and fid != canon else ""))
                if not peer:
                    continue
                if not is_throne:
                    net_bonds[peer] = net_bonds.get(peer, 0.0) + delta
                if delta < 0 or is_clash:
                    flags.add(f"clash_history:{peer}")
                    neg_mtgs.setdefault(peer, set()).add(mk)
                    if is_throne:
                        flags.add("throne_wedge_opportunity")
                elif delta > 0:
                    pos_mtgs.setdefault(peer, set()).add(mk)
        trs = mtg.get("transcript") or ()
        if isinstance(trs, Sequence) and not isinstance(trs, (str, bytes)):
            rebels = {s for tr in trs if isinstance(tr, Mapping) and (s := normalize_shade_entity_id(tr.get("speaker_id") or "")) and s != "heavenly_principles" and str(tr.get("stance") or "").strip().lower() in ("rebel", "refuse")}
            loyals = {s for tr in trs if isinstance(tr, Mapping) and (s := normalize_shade_entity_id(tr.get("speaker_id") or "")) and s != "heavenly_principles" and str(tr.get("stance") or "").strip().lower() in ("obey", "accept")}
            if rebels and is_throne:
                flags.add("throne_rebellion_alert")
                flags.update(f"rebel_target:{rb}" for rb in sorted(rebels))
            if rebels and loyals:
                if is_throne:
                    flags.add("throne_wedge_opportunity")
                elif canon in rebels or canon in loyals:
                    for opp in (loyals if canon in rebels else rebels):
                        if opp != canon:
                            flags.add(f"clash_history:{opp}")
                            neg_mtgs.setdefault(opp, set()).add(mk)
    if not is_throne:
        flags.update(f"rival:{p}" for p, d in net_bonds.items() if d <= -5.0)
        flags.update(f"ally:{p}" for p, d in net_bonds.items() if d >= 5.0)
    flags.update(f"cross_conclave_feud:{p}" for p, c in neg_mtgs.items() if len(c) >= 2)
    flags.update(f"cross_conclave_alliance:{p}" for p, c in pos_mtgs.items() if len(c) >= 2 and p not in neg_mtgs)
    return tuple(sorted(flags, key=_flag_sort_key))


def compile_shade_memory_drama_block(
    shade_id: str,
    *,
    conclave_history: Sequence[Mapping[str, Any]] = (),
    dossier: Mapping[str, Any] | None = None,
    relationship_flags: Sequence[str] = (),
    archetype: str = "",
    turn_index: int = 0,
    max_conclaves: int = 4,
    max_chars: int = 2400,
) -> dict[str, Any]:
    """Compile bounded, deterministic Shade/Throne cross-conclave memory & Machiavellian drama prompt block."""
    canon = normalize_shade_entity_id(shade_id) or "reason"
    entity_name, is_throne = _shade_display_label(canon), canon == "heavenly_principles"
    arch_name, bank_key = resolve_shade_archetype(canon, dossier=dossier, archetype_override=archetype)
    deduped = _dedupe_conclave_records(conclave_history)
    eff_flags = derive_cross_conclave_relationship_flags(canon, conclave_history=deduped, dossier=dossier, extra_flags=relationship_flags)
    tpl = select_shade_dialogue_template(canon, archetype=arch_name, turn_index=turn_index, relationship_flags=eff_flags)
    fac = dossier.get("faction") if (isinstance(dossier, Mapping) and isinstance(dossier.get("faction"), Mapping)) else {}
    cm = dossier.get("conclave_membership") if (isinstance(dossier, Mapping) and isinstance(dossier.get("conclave_membership"), Mapping)) else {}
    meta = [f"entity={entity_name} ({canon})", f"archetype={arch_name}", f"template={tpl['id']} ({tpl['cadence']})"]
    if fac.get("bloc"):
        meta.append(f"bloc={_sanitize_single_line_untrusted(fac['bloc'], max_len=24)}")
    if cm.get("influence_trend"):
        meta.append(f"influence_trend={_sanitize_single_line_untrusted(cm['influence_trend'], max_len=24)}")
    lines = [
        "[THRONE MACHIAVELLIAN STATECRAFT & CROSS-CONCLAVE MEMORY]" if is_throne else "[SHADE CROSS-CONCLAVE MEMORY & MACHIAVELLIAN DRAMA]",
        " | ".join(meta), "", "[DIALOGUE DIRECTIVE]",
        f"- {tpl['directive']}", f"- Opener cue: {tpl['opener_cue']}",
        "- Ground your response in concrete past conclave events, rivalries, and alliances below; avoid stock filler or repeating your last cadence.",
    ]
    if eff_flags:
        lines.extend(["", "[CROSS-CONCLAVE RELATIONSHIP FLAGS]", ", ".join(eff_flags[:12])])

    dos_lines: list[str] = []
    if isinstance(dossier, Mapping):
        if is_throne:
            sov = dossier.get("sovereign_crown") if isinstance(dossier.get("sovereign_crown"), Mapping) else {}
            if sov:
                dos_lines.append(f"- Crown: authority={sov.get('crown_authority', '?')}/100, capital={sov.get('sovereign_capital', '?')}/100, scandal={sov.get('palace_scandal', '?')}/100, restraints={sov.get('active_restraints_count', 0)}")
            rebels, loyals = [], []
            for p_sh in sorted((p for p in (dossier.get("pantheon_shades") or ()) if isinstance(p, Mapping)), key=lambda x: str(x.get("id") or x.get("shade_id") or "")):
                pn = _sanitize_single_line_untrusted(p_sh.get("name") or p_sh.get("id") or "", max_len=32)
                rv, lv = _parse_clamped_int(p_sh.get("resentment"), 0, min_val=0, max_val=100), _parse_clamped_int(p_sh.get("loyalty"), 100, min_val=0, max_val=100)
                if rv >= 45 or lv <= 35:
                    rebels.append(f"{pn}(loy={lv},res={rv})")
                elif lv >= 70 and rv <= 25:
                    loyals.append(f"{pn}(loy={lv})")
            if rebels:
                dos_lines.append(f"- Dissent fault line: {', '.join(rebels[:5])}")
            if loyals:
                dos_lines.append(f"- Loyal core: {', '.join(loyals[:5])}")
            cp = dossier.get("counterplay") if isinstance(dossier.get("counterplay"), Mapping) else {}
            if cp.get("strategy"):
                judas = [_shade_display_label(j) for j in sorted(str(x) for x in (cp.get("judas_avoided") or ()) if x)]
                tgt = f" -> {_shade_display_label(cp['target_shade_id'])}" if cp.get("target_shade_id") else ""
                dos_lines.append(f"- Counterplay: {_sanitize_single_line_untrusted(cp['strategy'], max_len=40)}{tgt}" + (f" (judas_avoided: {', '.join(judas[:4])})" if judas else ""))
        else:
            mems = sorted((m for m in (dossier.get("memory_highlights") or ()) if isinstance(m, Mapping)), key=lambda m: (bool(m.get("pinned")), _parse_clamped_int(m.get("weight"), 0), str(m.get("ts") or ""), str(m.get("summary") or "")), reverse=True)
            for m in mems[:3]:
                if (ms := _sanitize_single_line_untrusted(m.get("summary") or "", max_len=140)):
                    dos_lines.append(f"- Memory [{_sanitize_single_line_untrusted(m.get('kind') or 'edict', max_len=24)}]: {ms}")
            rels = dossier.get("relationships") if isinstance(dossier.get("relationships"), Mapping) else {}
            rivals = [_sanitize_single_line_untrusted(r.get("name") or _shade_display_label(r.get("shade_id")), max_len=32) for r in (rels.get("rivals") or ()) if isinstance(r, Mapping)]
            allies_src = rels.get("trusted_allies") or fac.get("coalition_partners") or ()
            allies = [_sanitize_single_line_untrusted(a.get("name") or _shade_display_label(a.get("shade_id")), max_len=32) for a in allies_src if isinstance(a, Mapping)]
            if rivals:
                dos_lines.append(f"- Rivals: {', '.join(dict.fromkeys(rivals))}")
            if allies:
                dos_lines.append(f"- Allies: {', '.join(dict.fromkeys(allies))}")
            grudges = [f"{_sanitize_single_line_untrusted(g.get('authority') or '', max_len=32)} ({g.get('direction')} {_shade_display_label(g.get('other_shade_id'))})" for g in (rels.get("authority_grudges") or ()) if isinstance(g, Mapping) and g.get("authority")]
            if grudges:
                dos_lines.append(f"- Authority grudges: {', '.join(grudges[:4])}")
            if fac.get("active_sanctions"):
                dos_lines.append(f"- Treasury sanctions active: {len(fac['active_sanctions'])}")
            if fac.get("gremory_dossiers"):
                dos_lines.append(f"- Black-ledger dossiers on file: {len(fac['gremory_dossiers'])}")
            if fac.get("crown_authority") is not None:
                era = _sanitize_single_line_untrusted(fac.get("political_era") or "", max_len=32)
                dos_lines.append(f"- Crown standing: {fac['crown_authority']}/100" + (f" ({era})" if era else ""))
    if dos_lines:
        lines.extend(["", "[PANTHEON & CROWN DOSSIER]" if is_throne else "[SHADE DOSSIER FACTS]", *dos_lines])

    included_ids, mtg_lines = [], []
    for mtg in deduped[: max(0, int(max_conclaves))]:
        mid = _sanitize_single_line_untrusted(mtg.get("id") or mtg.get("conclave_id") or "conclave", max_len=40)
        topic = _sanitize_single_line_untrusted(mtg.get("topic") or "Conclave Session", max_len=96)
        mode = _sanitize_single_line_untrusted(mtg.get("mode") or ("supervised_conclave" if mtg.get("supervised") else "unsupervised_conclave"), max_len=32)
        status = _sanitize_single_line_untrusted(mtg.get("status") or "completed", max_len=24)
        p_raw = [_shade_display_label(mtg["caller_id"])] if mtg.get("caller_id") else []
        for lk in ("attendees", "invitee_ids", "participants"):
            if isinstance(mtg.get(lk), Sequence) and not isinstance(mtg.get(lk), (str, bytes)):
                p_raw.extend(_shade_display_label(it) for it in mtg[lk])
        p_labels = list(dict.fromkeys(x for x in p_raw if x))[:5]
        acc = mtg.get("accord") if isinstance(mtg.get("accord"), Mapping) else {}
        acc_st, acc_sum = _sanitize_single_line_untrusted(acc.get("approval_status") or "", max_len=24), _sanitize_single_line_untrusted(acc.get("summary") or "", max_len=96)
        drama_notes = []
        rsvps = mtg.get("rsvps") if isinstance(mtg.get("rsvps"), Mapping) else {}
        if isinstance(rsvps.get("heavenly_principles"), Mapping) and str(rsvps["heavenly_principles"].get("decision") or "").lower() == "throne_crash":
            drama_notes.append("throne_crash")
        if mtg.get("interventions"):
            drama_notes.append(f"interventions={len(mtg['interventions'])}")
        if acc_st == "vetoed":
            drama_notes.append("vetoed")
        bds = mtg.get("bond_deltas") or ()
        if isinstance(bds, Sequence) and not isinstance(bds, (str, bytes)) and (neg_n := sum(1 for b in bds if isinstance(b, Mapping) and float(b.get("delta") or 0) < 0)):
            drama_notes.append(f"clashes={neg_n}")
        parts = [f"- [{mid}] {topic} ({mode}, {status})"]
        if p_labels:
            parts.append(f"actors={', '.join(p_labels)}")
        if acc_st or acc_sum:
            parts.append(f"accord={acc_st + ': ' + acc_sum if (acc_st and acc_sum) else (acc_st or acc_sum)}")
        if drama_notes:
            parts.append(f"drama={', '.join(drama_notes)}")
        mtg_lines.append(" | ".join(parts))
        included_ids.append(mid)
    if mtg_lines:
        lines.extend(["", "[RECENT CONCLAVE HISTORY]", *mtg_lines])

    hook = ""
    if is_throne:
        hook = (
            "Crown authority sits near figurehead collapse — probe single restraints and fracture coalition certainty before reacting." if "figurehead_throne_crisis" in eff_flags
            else "Exploit documented friction between dissenters and cautious peers; let rivals discredit one another before spending capital." if ("throne_rebellion_alert" in eff_flags and "throne_wedge_opportunity" in eff_flags)
            else "Expose off-record conclaves calmly so every attendee wonders who leaked the transcript to the Throne." if "throne_cabal_detected" in eff_flags
            else "Palace scandal lowers the override threshold — shift focus onto rival hypocrisy and fiscal excess." if "palace_scandal_crisis" in eff_flags
            else "Balance quiet menace with selective patronage; keep every Shade uncertain who holds Sovereign favor next."
        )
    elif "figurehead_throne_crisis" in eff_flags:
        hook = "With the Throne weakened across conclaves, test whether old alliances still hold before backing any restoration or charter."
    elif any(f.startswith("authority_grudge:") for f in eff_flags):
        hook = "Unsettled stripped authorities linger beneath every polite phrase — press the grudge or barter for restitution."
    elif "throne_intervention_scar" in eff_flags or "vetoed_accord_resentment" in eff_flags:
        hook = "Prior Throne interference left scars; signal whether you seek quiet leverage, compliance for gain, or renewed coalition pushback."
    elif any(f.startswith("cross_conclave_feud:") for f in eff_flags):
        hook = "A recurring feud spans multiple conclaves — call back to it with surgical restraint rather than generic hostility."
    elif "unsupervised_cabal" in eff_flags:
        hook = "Private conclaves create plausible deniability and paranoia — weigh carefully what you reveal in open chambers."
    if hook:
        lines.extend(["", "[THRONE DRAMA HOOK]", f"- {hook}"])

    eff_limit, kept, cur_len = max(240, int(max_chars)), [], 0
    for ln in lines:
        add_len = len(ln) + (1 if kept else 0)
        if cur_len + add_len > eff_limit:
            if not kept:
                kept.append(ln[: eff_limit - 3].rstrip() + "...")
            break
        kept.append(ln)
        cur_len += add_len
    return {"entity_id": canon, "entity_name": entity_name, "archetype": arch_name, "bank_key": bank_key, "template": tpl, "relationship_flags": eff_flags, "conclaves_included": tuple(included_ids), "prompt_block": "\n".join(kept).strip()}


def _strip_leaked_tool_markup(text: Any) -> str:
    cleaned = str(text or "")
    if not cleaned:
        return ""
    cleaned = _LEAKED_DSML_PAIR_RE.sub("", cleaned)
    cleaned = _LEAKED_DSML_TAIL_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_TOKENS_PAIR_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_TOKENS_TAIL_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_CODE_PAIR_RE.sub("", cleaned)
    cleaned = _LEAKED_BEGIN_FILE_PAIR_RE.sub("", cleaned)
    cleaned = _LEAKED_TRIPLE_TOOL_CALL_PAIR_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_CALL_TAG_PAIR_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_CODE_TAIL_RE.sub("", cleaned)
    cleaned = _LEAKED_BEGIN_FILE_TAIL_RE.sub("", cleaned)
    cleaned = _LEAKED_TRIPLE_TOOL_CALL_TAIL_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_CALL_TAG_TAIL_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_CODE_CLOSE_RE.sub("", cleaned)
    cleaned = _LEAKED_BEGIN_FILE_CLOSE_RE.sub("", cleaned)
    cleaned = _LEAKED_TRIPLE_TOOL_CALL_CLOSE_RE.sub("", cleaned)
    cleaned = _LEAKED_TOOL_CALL_TAG_CLOSE_RE.sub("", cleaned)
    cleaned = _NEMOTRON_CALL_PAIR_RE.sub("", cleaned)
    cleaned = _NEMOTRON_SUB_PAIR_RE.sub("", cleaned)
    cleaned = _NEMOTRON_CALL_TAIL_RE.sub("", cleaned)
    cleaned = _NEMOTRON_FRAME_RE.sub("", cleaned)
    cleaned = _SPECIAL_CTRL_TOKEN_RE.sub("", cleaned)
    without_think = _THINK_BLOCK_RE.sub("", cleaned)
    cleaned = without_think if without_think.strip() else _THINK_TAG_ONLY_RE.sub("", cleaned)
    return cleaned.strip()


def _detect_degenerate_stream_loop(raw_text: str) -> tuple[bool, str]:
    """Detect runaway control-tag or verbatim repetition loops in live SSE output."""
    txt = str(raw_text or "")
    if not txt:
        return (False, "")
    if len(_SHADE_STANCE_COUNT_RE.findall(txt)) >= 4:
        return (True, _SHADE_STANCE_COUNT_RE.sub("", txt).strip())
    if len(_KIRI_META_COUNT_RE.findall(txt)) >= 4:
        return (True, _KIRI_META_COUNT_RE.sub("", txt).strip())
    non_empty = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    if len(non_empty) >= 5:
        tail_5 = non_empty[-5:]
        if len(tail_5[0]) >= 12 and all(ln == tail_5[0] for ln in tail_5[1:]):
            # Keep lines before the repeating tail
            keep_end = len(non_empty) - 5
            return (True, "\n".join(non_empty[:keep_end]).strip())
    window = txt[-700:]
    m = _TRAILING_REPEAT_BLOCK_RE.search(window)
    if m and m.group(1).strip():
        prefix_len = len(txt) - len(window) + m.start()
        return (True, txt[:prefix_len].strip())
    return (False, "")


def _is_partial_ctrl_prefix(tail: str) -> bool:
    low = tail.lower()
    if low == "<":
        return True
    if low.startswith(("<|", "<｜")):
        return True
    for pref in _STREAM_CTRL_PREFIXES:
        if pref.startswith(low):
            return True
        if low.startswith(pref):
            if len(low) == len(pref):
                return True
            nxt = low[len(pref)]
            if pref.startswith("<<<"):
                if nxt in (">", " ", "\t", "\r", "\n"):
                    return True
            elif nxt in (">", "/", " ", "\t", "\r", "\n", "="):
                return True
    return False


def _strip_meta_prefix(text: str, *, default_mood: str = "chill") -> tuple[str, str, str]:
    """Extract optional leading `<kiri-meta mood="..." follow_up="..."/>` tag with zero overhead."""
    raw = str(text or "")
    m = _META_TAG_RE.match(raw)
    if m is None:
        return raw, default_mood, "none"
    attrs = m.group(1) or ""
    mood = default_mood
    mm = _META_MOOD_ATTR_RE.search(attrs)
    if mm and is_valid_pose(mm.group(1).strip().lower()):
        mood = mm.group(1).strip().lower()
    follow_up = "none"
    fm = _META_FOLLOWUP_ATTR_RE.search(attrs)
    if fm and fm.group(1).strip().lower() in VALID_FOLLOW_UP_MODES:
        follow_up = fm.group(1).strip().lower()
    return raw[m.end() :], mood, follow_up


def _sanitize_single_line_untrusted(text: Any, max_len: int = 200) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = " ".join(_UNPROMPTED_CTRL_RE.sub(" ", raw).split()).strip()
    limit = max(1, int(max_len))
    return cleaned[:limit].rstrip() if len(cleaned) > limit else cleaned


def _sanitize_xml_attr(val: Any, max_len: int = 260) -> str:
    cleaned = _sanitize_single_line_untrusted(val, max_len=max_len)
    return cleaned.replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def _normalize_rag_chunk(
    raw: Mapping[str, Any],
    *,
    idx: int,
    source_type: str = "file",
    default_scope: str = "workspace",
) -> dict[str, Any]:
    raw_score = raw.get("score")
    if raw_score is None:
        raw_score = raw.get("similarity")
    if raw_score is None:
        raw_score = raw.get("rrf_score")
    score: float | None = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        f_score = float(raw_score)
        if math.isfinite(f_score):
            score = round(f_score, 4)

    if source_type == "memory":
        raw_mid = raw.get("memory_id") if raw.get("memory_id") is not None else raw.get("id")
        memory_id: int | None = None
        if isinstance(raw_mid, (int, str)) and not isinstance(raw_mid, bool):
            try:
                parsed_mid = int(str(raw_mid).strip())
                if parsed_mid > 0:
                    memory_id = parsed_mid
            except ValueError:
                memory_id = None
        category = str(raw.get("category") or "facts").strip() or "facts"
        snippet = _sanitize_single_line_untrusted(raw.get("snippet") or raw.get("content") or "", max_len=320)
        label = f"Memory #{memory_id} [{category}]" if memory_id is not None else f"Memory [{category}]"
        return {
            "citation_id": f"M{idx}",
            "source_type": "memory",
            "label": label,
            "file_path": "",
            "start_line": 0,
            "end_line": 0,
            "symbol": "",
            "memory_id": memory_id,
            "category": category,
            "scope": "memory",
            "score": score,
            "snippet": snippet,
        }

    file_path = str(raw.get("file_path") or "").strip()
    start_line = _parse_clamped_int(raw.get("start_line"), 1, min_val=0)
    end_line = _parse_clamped_int(raw.get("end_line"), start_line, min_val=start_line)
    symbol = str(raw.get("symbol") or "").strip()
    scope = str(raw.get("scope") or default_scope).strip() or default_scope
    category = str(raw.get("kind") or scope).strip() or scope
    snippet = str(raw.get("snippet") or raw.get("content") or "").strip()[:320]
    basename = Path(file_path).name if file_path else "source"
    line_suffix = f"{start_line}-{end_line}" if end_line != start_line else f"{start_line}"
    label = f"{basename}:{line_suffix}"
    return {
        "citation_id": f"S{idx}",
        "source_type": "file",
        "label": label,
        "file_path": file_path,
        "start_line": start_line,
        "end_line": end_line,
        "symbol": symbol,
        "memory_id": None,
        "category": category,
        "scope": scope,
        "score": score,
        "snippet": snippet,
    }


def _parse_retrieved_memory_chunks(lines: Sequence[str]) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line:
            continue
        m = _RETRIEVED_MEMORY_LINE_RE.match(line)
        idx = len(chunks) + 1
        if m:
            chunks.append(
                _normalize_rag_chunk(
                    {"memory_id": int(m.group(1)), "category": m.group(2).strip(), "snippet": m.group(3).strip()},
                    idx=idx,
                    source_type="memory",
                    default_scope="memory",
                )
            )
        else:
            chunks.append(
                _normalize_rag_chunk(
                    {"memory_id": None, "category": "memory", "snippet": line[:320]},
                    idx=idx,
                    source_type="memory",
                    default_scope="memory",
                )
            )
        if len(chunks) >= 8:
            break
    return chunks


def _extract_rag_chunks_from_tool_output(
    tool_name: str,
    raw_output: str,
    *,
    default_scope: str = "all",
) -> list[dict[str, Any]]:
    text = str(raw_output or "").strip()
    if not text.startswith("{"):
        return []
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, Mapping):
        return []
    if tool_name == "knowledge_search":
        raw_items = data.get("results")
        if not isinstance(raw_items, list):
            return []
        eff_scope = str(data.get("scope") or default_scope).strip() or default_scope
        return [
            _normalize_rag_chunk(it, idx=i, source_type="file", default_scope=eff_scope)
            for i, it in enumerate((x for x in raw_items if isinstance(x, Mapping)), start=1)
        ][:8]
    if tool_name == "memory_search":
        raw_items = data.get("memories")
        if not isinstance(raw_items, list):
            raw_items = data.get("results")
        if not isinstance(raw_items, list):
            return []
        return [
            _normalize_rag_chunk(it, idx=i, source_type="memory", default_scope="memory")
            for i, it in enumerate((x for x in raw_items if isinstance(x, Mapping)), start=1)
        ][:8]
    return []


def _is_sensitive_auto_inline_path(path: Path | str) -> bool:
    raw = str(path or "")
    if "\x00" in raw:
        return True
    if not raw.strip():
        return False

    def _parts_sensitive(p_obj: Path) -> bool:
        parts = p_obj.parts
        if not parts:
            return False
        for part in parts[:-1]:
            if part.strip().lower().rstrip(". ") in _SENSITIVE_DIR_NAMES:
                return True
        name = parts[-1].strip()
        low = name.lower().rstrip(". ")
        if not low:
            return False
        if low in _SENSITIVE_ALLOWED_ENV_TEMPLATES:
            return False
        if low in _SENSITIVE_DIR_NAMES:
            return True
        if low == ".env" or low.startswith(".env.") or low.endswith(".env"):
            return True
        if _SENSITIVE_KEY_NAME_RE.search(low):
            return True
        for suf in _SENSITIVE_FILE_SUFFIXES:
            if low.endswith(suf):
                return True
        return False

    try:
        raw_p = Path(raw)
        if _parts_sensitive(raw_p):
            return True
        resolved_p = Path(os.path.expanduser(raw)).resolve(strict=False)
        if _parts_sensitive(resolved_p):
            return True
    except (OSError, ValueError):
        return True
    return False


def _parse_finite_float(
    raw_val: Any,
    default: float,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        val = float(default)
    else:
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            val = float(default)
    if not math.isfinite(val):
        val = float(default)
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _parse_clamped_int(
    raw_val: Any,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if raw_val is None or isinstance(raw_val, bool):
        val = int(default)
    else:
        try:
            if isinstance(raw_val, float) and not math.isfinite(raw_val):
                val = int(default)
            else:
                val = int(raw_val)
        except (TypeError, ValueError, OverflowError):
            val = int(default)
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def load_dotenv(path: Path | str) -> int:
    """Parse a .env file using stdlib only and populate os.environ via setdefault."""
    if path is None or isinstance(path, bool) or not isinstance(path, (str, Path)):
        return 0
    if "\x00" in str(path):
        return 0
    env_path = Path(path)
    try:
        if not env_path.is_file():
            return 0
        text = env_path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return 0
    loaded = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if "\x00" in val:
            continue
        existed = key in os.environ
        os.environ.setdefault(key, val)
        if not existed:
            loaded += 1
    return loaded


def _parse_max_tokens_cap(raw_val: Any, default: int) -> int:
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if not cleaned:
            return default
        if cleaned in _UNLIMITED_TOKEN_STRINGS:
            return -1
        raw_val = cleaned
    try:
        val = int(raw_val)
    except (TypeError, ValueError):
        return default
    return -1 if val <= 0 else max(16, val)


def _parse_brain_cap_int(raw_val: Any, default: int, *, min_positive: int = 0) -> int:
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if not cleaned:
            return default
        if cleaned in _UNLIMITED_TOKEN_STRINGS:
            return -1
        raw_val = cleaned
    try:
        val = int(raw_val)
    except (TypeError, ValueError):
        return default
    return -1 if val < 0 else max(min_positive, val)


@dataclass(slots=True)
class BrainConfig:
    """Configuration for HybridBrain loaded from [brain] in plugins.toml."""

    enabled: bool = True
    primary_provider: str = "nvidia"
    backup_provider: str = "deepseek"
    critical_provider: str = "deepseek"
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1/chat/completions"
    nvidia_nano_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    nvidia_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    nvidia_fast_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    nvidia_agent_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    nvidia_deep_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    nvidia_api_key_env: str = "NVIDIA_API_KEY"
    nvidia_secondary_api_key_env: str = "NVIDIA_API_KEY_2"
    nvidia_key_cooldown_s: float = 15.0
    nvidia_timeout_s: float = 30.0
    nvidia_retry_429_attempts: int = 1
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    gemini_model: str = "gemini-flash-lite-latest"
    gemini_fast_model: str = "gemini-flash-lite-latest"
    gemini_agent_model: str = "gemini-4-helium"
    gemini_deep_model: str = "gemini-4-neon"
    gemini_api_key_env: str = "GEMINI_API_KEY"
    gemini_banter_reasoning_effort: str = "minimal"
    gemini_tutor_reasoning_effort: str = "high"
    gemini_debug_reasoning_effort: str = "medium"
    gemini_banter_timeout_s: float = 15.0
    gemini_retry_429_attempts: int = 2
    gemini_retry_backoff_base_s: float = 0.4
    gemini_cooldown_s: float = 45.0
    gemini_hard_cooldown_s: float = 300.0
    gemini_vision_detail: str = "auto"
    deepseek_base_url: str = "https://api.deepseek.com/v1/chat/completions"
    deepseek_nano_model: str = "deepseek-flash"
    deepseek_model: str = "deepseek-flash"
    deepseek_fast_model: str = "deepseek-flash"
    deepseek_agent_model: str = "deepseek-flash"
    deepseek_deep_model: str = "deepseek-flash"
    deepseek_deep_reasoning_effort: str = "high"
    api_key_env: str = "DEEPSEEK_API_KEY"
    openrouter_base_url: str = "https://openrouter.ai/api/v1/chat/completions"
    openrouter_model: str = "anthropic/claude-sonnet-4"
    openrouter_fast_model: str = "google/gemini-2.5-flash"
    openrouter_agent_model: str = "anthropic/claude-sonnet-4"
    openrouter_deep_model: str = "anthropic/claude-opus-4"
    openrouter_api_key_env: str = "OPENROUTER_API_KEY"
    openai_base_url: str = "https://api.openai.com/v1/chat/completions"
    openai_model: str = "gpt-4.1"
    openai_fast_model: str = "gpt-4.1-mini"
    openai_agent_model: str = "gpt-4.1"
    openai_deep_model: str = "o4-mini"
    openai_api_key_env: str = "OPENAI_API_KEY"
    anthropic_base_url: str = "https://api.anthropic.com/v1/messages"
    anthropic_model: str = "claude-sonnet-4-20250514"
    anthropic_fast_model: str = "claude-3-5-haiku-latest"
    anthropic_agent_model: str = "claude-sonnet-4-20250514"
    anthropic_deep_model: str = "claude-opus-4-20250514"
    anthropic_api_key_env: str = "ANTHROPIC_API_KEY"
    custom_base_url: str = ""
    custom_model: str = ""
    custom_api_key_env: str = "CUSTOM_LLM_API_KEY"
    banter_reasoning_effort: str = "none"
    tutor_reasoning_effort: str = "high"
    banter_temperature: float = 0.7
    banter_max_tokens: int = -1
    tutor_max_tokens: int = -1
    chat_max_tokens: int = -1
    timeout_s: float = 30.0
    tutor_timeout_s: float = 120.0
    chat_timeout_s: float = 120.0
    worker_timeout_s: float = 180.0
    max_history_turns: int = 40
    reanchor_every_turns: int = 0
    tool_evolution_enabled: bool = False
    memory_retrieval_limit: int = 6
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "phi4-mini"
    ollama_keep_alive: str = "2m"
    ollama_timeout_s: float = 120.0
    ollama_supports_vision: bool = False
    ollama_auto_manage: bool = True
    ollama_startup_timeout_s: float = 15.0
    ollama_idle_shutdown_s: float = 120.0
    ollama_binary: str = ""
    privacy_mode: bool = False
    vision_max_dimension: int = 2048
    vision_jpeg_quality: int = 85
    vision_max_bytes: int = 900_000
    max_autonomous_quips_per_day: int = -1
    autonomous_quip_probability: float = 1.0
    autonomous_timeout_s: float = 5.0
    autonomous_memory_limit: int = 3
    local_fallback_policy: str = "emergency_only"
    local_emergency_timeout_s: float = 10.0
    local_emergency_max_tokens: int = -1
    allow_local_in_privacy_mode: bool = False
    deepseek_retry_429_attempts: int = 2
    deepseek_retry_backoff_base_s: float = 0.4
    provider_cooldown_s: float = 45.0
    provider_hard_cooldown_s: float = 300.0
    max_tool_steps: int = -1
    max_tool_calls_per_turn: int = -1
    debug_reasoning_effort: str = "medium"
    rag_cache_enabled: bool = True
    rag_cache_max_entries: int = 128
    rag_cache_ttl_s: float = 300.0
    rag_cache_similarity_threshold: float = 0.85
    rag_cache_warmup_enabled: bool = True
    rag_cache_warmup_max_intents: int = 8
    rag_cache_warmup_top_k: int = 5
    rag_cache_warmup_timeout_s: float = 15.0

    @classmethod
    def from_mapping(
        cls,
        cfg: Mapping[str, Any] | None,
        *,
        agent_cfg: Mapping[str, Any] | None = None,
    ) -> BrainConfig:
        raw = dict(cfg or {})
        agent = dict(agent_cfg or {})
        raw_policy = str(raw.get("local_fallback_policy", "emergency_only")).strip().lower()
        policy = raw_policy if raw_policy in ("emergency_only", "always", "never") else "emergency_only"
        has_explicit_primary = "primary_provider" in raw and bool(str(raw.get("primary_provider") or "").strip())
        raw_primary = str(raw.get("primary_provider", "nvidia")).strip().lower()
        primary = raw_primary if raw_primary in _CLOUD_PROVIDERS else "nvidia"
        default_backup = "deepseek" if not has_explicit_primary else ""
        raw_backup = str(raw.get("backup_provider", default_backup)).strip().lower()
        backup = raw_backup if (raw_backup in _CLOUD_PROVIDERS and raw_backup != primary) else ""
        raw_critical = str(raw.get("critical_provider", "deepseek")).strip().lower()
        critical_prov = raw_critical if raw_critical in _CLOUD_PROVIDERS else ""

        def _norm_gemini_effort(val: Any, default: str) -> str:
            cleaned = str(val or default).strip().lower()
            return cleaned if cleaned in ("none", "minimal", "low", "medium", "high") else default

        raw_vis_detail = str(raw.get("gemini_vision_detail", "auto")).strip().lower()
        vis_detail = raw_vis_detail if raw_vis_detail in ("auto", "low", "high", "none") else "auto"
        g_cd = _parse_finite_float(raw.get("gemini_cooldown_s"), 45.0, min_val=0.0)
        g_hcd = _parse_finite_float(raw.get("gemini_hard_cooldown_s"), 300.0, min_val=0.0)
        nv_default_model = PROVIDER_SPECS["nvidia"].agent_model or "nvidia/nemotron-3.5-super-vl-120b-a12b"
        return cls(
            enabled=bool(raw.get("enabled", True)),
            primary_provider=primary,
            backup_provider=backup,
            critical_provider=critical_prov,
            nvidia_base_url=str(raw.get("nvidia_base_url", PROVIDER_SPECS["nvidia"].default_base_url)).strip()
            or PROVIDER_SPECS["nvidia"].default_base_url,
            nvidia_nano_model=str(raw.get("nvidia_nano_model", nv_default_model)).strip() or nv_default_model,
            nvidia_model=str(raw.get("nvidia_model", nv_default_model)).strip() or nv_default_model,
            nvidia_fast_model=str(raw.get("nvidia_fast_model", raw.get("nvidia_model", nv_default_model))).strip()
            or nv_default_model,
            nvidia_agent_model=str(raw.get("nvidia_agent_model", raw.get("nvidia_model", nv_default_model))).strip()
            or nv_default_model,
            nvidia_deep_model=str(raw.get("nvidia_deep_model", raw.get("nvidia_model", nv_default_model))).strip()
            or nv_default_model,
            nvidia_api_key_env=str(raw.get("nvidia_api_key_env", "NVIDIA_API_KEY")).strip() or "NVIDIA_API_KEY",
            nvidia_secondary_api_key_env=str(raw.get("nvidia_secondary_api_key_env", "NVIDIA_API_KEY_2")).strip(),
            nvidia_key_cooldown_s=_parse_finite_float(raw.get("nvidia_key_cooldown_s"), 15.0, min_val=0.0),
            nvidia_timeout_s=_parse_finite_float(raw.get("nvidia_timeout_s"), 30.0, min_val=0.0),
            nvidia_retry_429_attempts=_parse_clamped_int(raw.get("nvidia_retry_429_attempts"), 1, min_val=0),
            gemini_base_url=str(raw.get("gemini_base_url", PROVIDER_SPECS["gemini"].default_base_url)).strip()
            or PROVIDER_SPECS["gemini"].default_base_url,
            gemini_model=str(raw.get("gemini_model", "gemini-flash-lite-latest")).strip() or "gemini-flash-lite-latest",
            gemini_fast_model=str(raw.get("gemini_fast_model", raw.get("gemini_model", "gemini-flash-lite-latest"))).strip()
            or "gemini-flash-lite-latest",
            gemini_agent_model=str(raw.get("gemini_agent_model", "gemini-4-helium")).strip() or "gemini-4-helium",
            gemini_deep_model=str(raw.get("gemini_deep_model", "gemini-4-neon")).strip() or "gemini-4-neon",
            gemini_api_key_env=str(raw.get("gemini_api_key_env", "GEMINI_API_KEY")).strip() or "GEMINI_API_KEY",
            gemini_banter_reasoning_effort=_norm_gemini_effort(raw.get("gemini_banter_reasoning_effort"), "minimal"),
            gemini_tutor_reasoning_effort=_norm_gemini_effort(raw.get("gemini_tutor_reasoning_effort"), "high"),
            gemini_debug_reasoning_effort=_norm_gemini_effort(raw.get("gemini_debug_reasoning_effort"), "medium"),
            gemini_banter_timeout_s=_parse_finite_float(raw.get("gemini_banter_timeout_s"), 15.0, min_val=0.0),
            gemini_retry_429_attempts=_parse_clamped_int(raw.get("gemini_retry_429_attempts"), 2, min_val=0),
            gemini_retry_backoff_base_s=_parse_finite_float(raw.get("gemini_retry_backoff_base_s"), 0.4, min_val=0.01),
            gemini_cooldown_s=g_cd,
            gemini_hard_cooldown_s=g_hcd,
            gemini_vision_detail=vis_detail,
            deepseek_base_url=str(raw.get("deepseek_base_url", PROVIDER_SPECS["deepseek"].default_base_url)).strip()
            or PROVIDER_SPECS["deepseek"].default_base_url,
            deepseek_nano_model=normalize_model_name("deepseek", str(raw.get("deepseek_nano_model", "deepseek-flash")).strip() or "deepseek-flash"),
            deepseek_model=normalize_model_name("deepseek", str(raw.get("deepseek_model", "deepseek-flash")).strip() or "deepseek-flash"),
            deepseek_fast_model=normalize_model_name(
                "deepseek",
                str(raw.get("deepseek_fast_model", raw.get("deepseek_model", "deepseek-flash"))).strip() or "deepseek-flash",
            ),
            deepseek_agent_model=normalize_model_name("deepseek", str(raw.get("deepseek_agent_model", "deepseek-flash")).strip() or "deepseek-flash"),
            deepseek_deep_model=normalize_model_name("deepseek", str(raw.get("deepseek_deep_model", "deepseek-flash")).strip() or "deepseek-flash"),
            deepseek_deep_reasoning_effort=(
                raw_ds_deep_eff
                if (raw_ds_deep_eff := str(raw.get("deepseek_deep_reasoning_effort", "high")).strip().lower())
                in ("none", "low", "medium", "high", "max")
                else "high"
            ),
            api_key_env=str(raw.get("api_key_env", "DEEPSEEK_API_KEY")).strip() or "DEEPSEEK_API_KEY",
            openrouter_base_url=str(raw.get("openrouter_base_url", PROVIDER_SPECS["openrouter"].default_base_url)).strip()
            or PROVIDER_SPECS["openrouter"].default_base_url,
            openrouter_model=str(raw.get("openrouter_model", "anthropic/claude-sonnet-4")).strip() or "anthropic/claude-sonnet-4",
            openrouter_fast_model=str(raw.get("openrouter_fast_model", "google/gemini-2.5-flash")).strip() or "google/gemini-2.5-flash",
            openrouter_agent_model=str(raw.get("openrouter_agent_model", raw.get("openrouter_model", "anthropic/claude-sonnet-4"))).strip()
            or "anthropic/claude-sonnet-4",
            openrouter_deep_model=str(raw.get("openrouter_deep_model", "anthropic/claude-opus-4")).strip() or "anthropic/claude-opus-4",
            openrouter_api_key_env=str(raw.get("openrouter_api_key_env", "OPENROUTER_API_KEY")).strip() or "OPENROUTER_API_KEY",
            openai_base_url=str(raw.get("openai_base_url", PROVIDER_SPECS["openai"].default_base_url)).strip()
            or PROVIDER_SPECS["openai"].default_base_url,
            openai_model=str(raw.get("openai_model", "gpt-4.1")).strip() or "gpt-4.1",
            openai_fast_model=str(raw.get("openai_fast_model", "gpt-4.1-mini")).strip() or "gpt-4.1-mini",
            openai_agent_model=str(raw.get("openai_agent_model", raw.get("openai_model", "gpt-4.1"))).strip() or "gpt-4.1",
            openai_deep_model=str(raw.get("openai_deep_model", "o4-mini")).strip() or "o4-mini",
            openai_api_key_env=str(raw.get("openai_api_key_env", "OPENAI_API_KEY")).strip() or "OPENAI_API_KEY",
            anthropic_base_url=str(raw.get("anthropic_base_url", PROVIDER_SPECS["anthropic"].default_base_url)).strip()
            or PROVIDER_SPECS["anthropic"].default_base_url,
            anthropic_model=str(raw.get("anthropic_model", "claude-sonnet-4-20250514")).strip() or "claude-sonnet-4-20250514",
            anthropic_fast_model=str(raw.get("anthropic_fast_model", "claude-3-5-haiku-latest")).strip() or "claude-3-5-haiku-latest",
            anthropic_agent_model=str(raw.get("anthropic_agent_model", raw.get("anthropic_model", "claude-sonnet-4-20250514"))).strip()
            or "claude-sonnet-4-20250514",
            anthropic_deep_model=str(raw.get("anthropic_deep_model", "claude-opus-4-20250514")).strip() or "claude-opus-4-20250514",
            anthropic_api_key_env=str(raw.get("anthropic_api_key_env", "ANTHROPIC_API_KEY")).strip() or "ANTHROPIC_API_KEY",
            custom_base_url=str(raw.get("custom_base_url", "")).strip(),
            custom_model=str(raw.get("custom_model", "")).strip(),
            custom_api_key_env=str(raw.get("custom_api_key_env", "CUSTOM_LLM_API_KEY")).strip() or "CUSTOM_LLM_API_KEY",
            banter_reasoning_effort=str(raw.get("banter_reasoning_effort", "none")).strip() or "none",
            tutor_reasoning_effort=str(raw.get("tutor_reasoning_effort", "high")).strip() or "high",
            banter_temperature=_parse_finite_float(raw.get("banter_temperature"), 0.7, min_val=0.0, max_val=2.0),
            banter_max_tokens=_parse_max_tokens_cap(raw.get("banter_max_tokens"), -1),
            tutor_max_tokens=_parse_max_tokens_cap(raw.get("tutor_max_tokens"), -1),
            chat_max_tokens=_parse_max_tokens_cap(raw.get("chat_max_tokens"), -1),
            timeout_s=_parse_finite_float(raw.get("timeout_s"), 30.0, min_val=1.0),
            tutor_timeout_s=_parse_finite_float(raw.get("tutor_timeout_s"), 120.0, min_val=1.0),
            chat_timeout_s=_parse_finite_float(raw.get("chat_timeout_s"), 120.0, min_val=1.0),
            worker_timeout_s=_parse_finite_float(raw.get("worker_timeout_s"), 180.0, min_val=1.0),
            max_history_turns=_parse_brain_cap_int(raw.get("max_history_turns"), 40, min_positive=0),
            reanchor_every_turns=_parse_clamped_int(raw.get("reanchor_every_turns"), 0, min_val=0),
            memory_retrieval_limit=_parse_clamped_int(raw.get("memory_retrieval_limit"), 6, min_val=0),
            ollama_base_url=str(raw.get("ollama_base_url", "http://127.0.0.1:11434")).strip() or "http://127.0.0.1:11434",
            ollama_model=str(raw.get("ollama_model", "phi4-mini")).strip() or "phi4-mini",
            ollama_keep_alive=str(raw.get("ollama_keep_alive", "2m")).strip() or "2m",
            ollama_timeout_s=_parse_finite_float(raw.get("ollama_timeout_s"), 120.0, min_val=1.0),
            ollama_supports_vision=bool(raw.get("ollama_supports_vision", False)),
            ollama_auto_manage=bool(raw.get("ollama_auto_manage", True)),
            ollama_startup_timeout_s=_parse_finite_float(raw.get("ollama_startup_timeout_s"), 15.0, min_val=1.0),
            ollama_idle_shutdown_s=_parse_finite_float(raw.get("ollama_idle_shutdown_s"), 120.0, min_val=0.0),
            ollama_binary=str(raw.get("ollama_binary", "")).strip(),
            privacy_mode=bool(raw.get("privacy_mode", False)),
            vision_max_dimension=_parse_clamped_int(raw.get("vision_max_dimension"), 2048, min_val=256),
            vision_jpeg_quality=_parse_clamped_int(raw.get("vision_jpeg_quality"), 85, min_val=1, max_val=95),
            vision_max_bytes=_parse_clamped_int(raw.get("vision_max_bytes"), 900_000, min_val=8192),
            max_autonomous_quips_per_day=_parse_brain_cap_int(raw.get("max_autonomous_quips_per_day"), -1, min_positive=0),
            autonomous_quip_probability=_parse_finite_float(raw.get("autonomous_quip_probability"), 1.0, min_val=0.0, max_val=1.0),
            autonomous_timeout_s=_parse_finite_float(raw.get("autonomous_timeout_s"), 5.0, min_val=0.05),
            autonomous_memory_limit=_parse_clamped_int(raw.get("autonomous_memory_limit"), 3, min_val=0, max_val=8),
            local_fallback_policy=policy,
            local_emergency_timeout_s=_parse_finite_float(raw.get("local_emergency_timeout_s"), 10.0, min_val=0.5),
            local_emergency_max_tokens=_parse_max_tokens_cap(raw.get("local_emergency_max_tokens"), -1),
            allow_local_in_privacy_mode=bool(raw.get("allow_local_in_privacy_mode", False)),
            deepseek_retry_429_attempts=_parse_clamped_int(raw.get("deepseek_retry_429_attempts"), 2, min_val=0),
            deepseek_retry_backoff_base_s=_parse_finite_float(raw.get("deepseek_retry_backoff_base_s"), 0.4, min_val=0.01),
            provider_cooldown_s=_parse_finite_float(raw.get("provider_cooldown_s"), g_cd, min_val=0.0),
            provider_hard_cooldown_s=_parse_finite_float(raw.get("provider_hard_cooldown_s"), g_hcd, min_val=0.0),
            max_tool_steps=_parse_brain_cap_int(agent.get("max_tool_steps", raw.get("max_tool_steps")), -1, min_positive=1),
            max_tool_calls_per_turn=_parse_brain_cap_int(agent.get("max_tool_calls_per_turn", raw.get("max_tool_calls_per_turn")), -1, min_positive=1),
            debug_reasoning_effort=str(agent.get("debug_reasoning_effort", raw.get("debug_reasoning_effort", "medium"))).strip() or "medium",
            rag_cache_enabled=bool(raw.get("rag_cache_enabled", True)),
            rag_cache_max_entries=_parse_clamped_int(raw.get("rag_cache_max_entries"), 128, min_val=0, max_val=4096),
            rag_cache_ttl_s=_parse_finite_float(raw.get("rag_cache_ttl_s"), 300.0, min_val=0.0),
            rag_cache_similarity_threshold=_parse_finite_float(raw.get("rag_cache_similarity_threshold"), 0.85, min_val=0.0, max_val=1.0),
            rag_cache_warmup_enabled=bool(raw.get("rag_cache_warmup_enabled", True)),
            rag_cache_warmup_max_intents=_parse_clamped_int(raw.get("rag_cache_warmup_max_intents"), 8, min_val=0, max_val=64),
            rag_cache_warmup_top_k=_parse_clamped_int(raw.get("rag_cache_warmup_top_k"), 5, min_val=1, max_val=20),
            rag_cache_warmup_timeout_s=_parse_finite_float(raw.get("rag_cache_warmup_timeout_s"), 15.0, min_val=0.1),
        )


@dataclass(frozen=True, slots=True)
class AffectInferenceModulation:
    """Backward-compatible sampling modulation struct (zero token caps, zero effort downgrades, zero sleep delay)."""

    temperature: float
    top_p: float
    brevity_cap_tokens: int | None = None
    effort_delta: int = 0
    tau_hesitate: float = 0.0

    @classmethod
    def from_snapshot(cls, snap: Any) -> AffectInferenceModulation:
        valence = _parse_finite_float(getattr(snap, "valence", 0.0), 0.0)
        arousal = _parse_finite_float(getattr(snap, "arousal", 0.45), 0.45)
        temp = max(0.55, min(0.95, 0.70 + 0.08 * (arousal - 0.45) + 0.05 * valence))
        return cls(
            temperature=round(temp, 4),
            top_p=0.92,
            brevity_cap_tokens=None,
            effort_delta=0,
            tau_hesitate=0.0,
        )


def _extract_custom_personalities(persona_settings: Any) -> Mapping[str, Any] | None:
    if isinstance(persona_settings, PersonaSettings):
        return persona_settings.custom_personalities
    if isinstance(persona_settings, Mapping):
        raw = persona_settings.get("custom_personalities")
        if isinstance(raw, Mapping):
            return raw
    return None


def _apply_personality_modulation(
    affect_modulation: AffectInferenceModulation | None,
    personality: str | None,
    *,
    base_temp: float = 0.7,
    custom_personalities: Mapping[str, Any] | None = None,
) -> AffectInferenceModulation | None:
    profile = get_personality_profile(personality, custom_personalities=custom_personalities)
    if profile.id == "normal" or (abs(profile.temp_delta) < 1e-6 and abs(profile.top_p_delta) < 1e-6):
        return affect_modulation
    base_t = _parse_finite_float(affect_modulation.temperature, float(base_temp)) if affect_modulation is not None else _parse_finite_float(base_temp, 0.7)
    base_p = _parse_finite_float(affect_modulation.top_p, 0.92) if affect_modulation is not None else 0.92
    return AffectInferenceModulation(
        temperature=round(max(0.25, min(1.15, base_t + _parse_finite_float(profile.temp_delta, 0.0))), 4),
        top_p=round(max(0.65, min(0.99, base_p + _parse_finite_float(profile.top_p_delta, 0.0))), 4),
        brevity_cap_tokens=None,
        effort_delta=0,
        tau_hesitate=0.0,
    )


@dataclass(frozen=True, slots=True)
class BrainContext:
    """Dynamic per-turn context injected into the user message."""

    local_time_str: str = ""
    active_window_process: str = ""
    active_window_title: str = ""
    contract_goal: str | None = None
    snark_locked: bool = False
    frustration_active: bool = False
    late_night: bool = False
    rolling_summary: str = ""
    retrieved_memories: tuple[str, ...] = ()
    privacy_mode: bool = False
    contract_keywords: tuple[str, ...] = ()
    active_memory_inventory: tuple[str, ...] | None = None
    actions_allowed: bool = False
    familiarity_summary: str = ""
    activity_log: tuple[str, ...] | None = None
    recent_self_log: tuple[str, ...] | None = None
    unprompted_self_log: tuple[str, ...] | None = None
    self_lookup_result: tuple[str, ...] | None = None
    lookup_allowed: bool = False
    screen_peek_allowed: bool = False
    persistent_goals_prefs: tuple[str, ...] | None = None
    work_signal: str = ""
    surface: str = "bubble"
    workspace_hint: str = ""
    auto_grounded: bool = False
    inner_life_summary: str = ""
    open_loops_lines: tuple[str, ...] = ()
    recent_diary_lines: tuple[str, ...] = ()
    somatic_state: str = ""
    autonomic_delta_elapsed: str = ""
    autonomic_delta_seconds: float | None = None
    autonomic_delta_unanswered: bool = False
    autonomic_continuity_trace: str = ""
    affect_modulation: AffectInferenceModulation | None = None
    affective_self_digest: tuple[str, ...] | None = None
    personality: str = "normal"
    personality_switched: bool = False
    active_outfit: str = "casual"
    persona_settings: Any = None
    attachments: tuple[dict[str, Any], ...] = ()
    thread_id: str = "default"
    workspace_path: str = ""
    trust_mode: str = "full_auto"
    provider_override: str = ""
    model_override: str = ""
    effort_override: str = ""
    key_lane: str = ""
    stream_mode: bool = False
    skills_summary: str = ""
    triggered_skills: tuple[dict[str, Any], ...] = ()
    context_refs: tuple[str, ...] = ()
    cancel_event: asyncio.Event | None = None
    active_shade_id: str = ""
    system_prompt_override: str = ""
    isolate_from_kiri_persona: bool = False
    speaker_label: str = ""
    shade_conclave_history: tuple[Mapping[str, Any], ...] = ()
    shade_dossier: Mapping[str, Any] | None = None
    shade_relationship_flags: tuple[str, ...] = ()
    shade_archetype: str = ""
    shade_dialogue_turn: int | None = None
    shade_memory_enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class BrainResponse:
    """Validated companion response returned by HybridBrain."""

    mood: str
    delay_seconds: float
    bubble: str
    follow_up_mode: str
    memory_candidate: dict[str, Any] | None = None
    provider: str = "gemini"
    model: str = ""
    used_vision: bool = False
    cache_hit_tokens: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw_text: str = ""
    actions: tuple[dict[str, Any], ...] = ()
    action_parse_errors: tuple[str, ...] = ()
    lookup: dict[str, Any] | None = None
    pending_approval: Any = None
    tool_calls_executed: int = 0
    used_dev_tools: bool = False
    reasoning_effort_used: str = ""
    degraded_offline: bool = False
    session_tainted: bool = False
    error: str = ""
    error_kind: str = ""
    finish_reason: str = ""
    raw_provider: str = ""
    raw_model: str = ""
    transport_error: str = ""
    turn_tool_failures: tuple[str, ...] = ()
    turn_read_tools: tuple[str, ...] = ()
    subvocal: str = ""
    hesitation_ms: int = 0
    tool_traces: tuple[dict[str, Any], ...] = ()
    cancelled: bool = False
    shade_meta: dict[str, Any] | None = None


class _TurnCancelledError(BaseException):
    def __init__(
        self,
        *,
        partial_text: str = "",
        provider: str = "",
        model: str = "",
        usage: tuple[int, int, int] = (0, 0, 0),
    ) -> None:
        super().__init__("Turn cancelled")
        self.partial_text = partial_text
        self.provider = provider
        self.model = model
        self.usage = usage


class StreamTextFilter:
    """Zero-latency streaming filter supporting native Markdown/text, `<kiri-meta .../>`, Nemotron/DSML stripping, and legacy JSON envelopes."""

    def __init__(self, *, unwrap_json_envelope: bool = True) -> None:
        self._buf: str = ""
        self._mode: str = "detect"  # "detect" | "native" | "json_pre" | "json_bubble" | "json_done"
        self._cursor: int = 0
        self._escaped: bool = False
        self._unicode_buf: str | None = None
        self._emitted_mood: str = ""
        self._emitted_text: list[str] = []
        self._unwrap_json = unwrap_json_envelope
        self._native_pending: str = ""
        self._in_ignored_block: str = ""  # "" | "think" | "nemotron_call" | "nemotron_sub" | "dsml" | "tool_begin" | "tool_code" | "triple_tool_call"

    @property
    def raw_buffer(self) -> str:
        return self._buf

    @property
    def emitted_text(self) -> str:
        return "".join(self._emitted_text)

    def extract_meta(self) -> dict[str, Any] | None:
        if not self._emitted_mood:
            m = _META_MOOD_ATTR_RE.search(self._buf[:160]) if self._buf.lstrip().startswith("<kiri-meta") else _MOOD_KEY_RE.search(self._buf[:200])
            if m:
                candidate = m.group(1).strip().lower()
                if is_valid_pose(candidate):
                    self._emitted_mood = candidate
                    return {"mood": candidate}
        return None

    def _filter_native_chunk(self, chunk: str) -> str:
        if not chunk and not self._native_pending:
            return ""
        if not self._native_pending and not self._in_ignored_block and "<" not in chunk:
            return chunk

        data = self._native_pending + chunk
        self._native_pending = ""
        out: list[str] = []

        while data:
            if self._in_ignored_block:
                kind = self._in_ignored_block
                if kind == "think":
                    end_m = re.search(r"</think>\s*", data, flags=re.IGNORECASE)
                elif kind == "nemotron_call":
                    end_m = re.search(r"<\|close\|>\s*call(?:\s*<\|sep\|>)?", data, flags=re.IGNORECASE)
                elif kind == "nemotron_sub":
                    end_m = re.search(r"<\|close\|>\s*(?:argument|thought)(?:\s*<\|sep\|>)?", data, flags=re.IGNORECASE)
                elif kind == "dsml":
                    end_m = re.search(r"</[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\s*>", data, flags=re.IGNORECASE)
                elif kind == "tool_code":
                    end_m = re.search(r"</tool_code>\s*", data, flags=re.IGNORECASE)
                elif kind == "tool_call":
                    end_m = re.search(r"</tool_call>\s*", data, flags=re.IGNORECASE)
                elif kind == "begin_file":
                    end_m = re.search(r"(?:<<<\s*END_FILE\s*>{2,3}|</BEGIN_FILE>)\s*", data, flags=re.IGNORECASE)
                elif kind == "triple_tool_call":
                    end_m = re.search(
                        r"(?:<<<\s*(?:END_(?:SYSTEM_)?TOOL_CALL|/(?:SYSTEM_)?TOOL_CALL|(?:SYSTEM_)?TOOL_CALL_END|END)\s*>{2,3}|</(?:SYSTEM_)?TOOL_CALL>)\s*",
                        data,
                        flags=re.IGNORECASE,
                    )
                else:
                    end_m = re.search(r"<[|｜]+tool[_▁ ]?calls?[_▁ ]?end[|｜]+>", data, flags=re.IGNORECASE)
                if end_m is None:
                    self._native_pending = data[-256:]
                    break
                data = data[end_m.end():]
                self._in_ignored_block = ""
                continue

            lt = data.find("<")
            if lt == -1:
                out.append(data)
                break
            if lt > 0:
                out.append(data[:lt])
                data = data[lt:]

            # Check complete inline control tokens & block openers
            m_call = re.match(r"^<\|open\|>\s*call\b", data, flags=re.IGNORECASE)
            if m_call:
                self._in_ignored_block = "nemotron_call"
                data = data[m_call.end():]
                continue
            m_sub = re.match(r"^<\|open\|>\s*(?:argument|thought)\b", data, flags=re.IGNORECASE)
            if m_sub:
                self._in_ignored_block = "nemotron_sub"
                data = data[m_sub.end():]
                continue
            m_think = re.match(r"^<think\b[^>]*>", data, flags=re.IGNORECASE)
            if m_think:
                self._in_ignored_block = "think"
                data = data[m_think.end():]
                continue
            m_dsml_open = re.match(r"^<[|｜]+DSML[|｜]+\s*(?:function_calls|calls)\b[^>]*>", data, flags=re.IGNORECASE)
            if m_dsml_open:
                self._in_ignored_block = "dsml"
                data = data[m_dsml_open.end():]
                continue
            m_tbegin = re.match(r"^<[|｜]+tool[_▁ ]?calls?[_▁ ]?begin[|｜]+>", data, flags=re.IGNORECASE)
            if m_tbegin:
                self._in_ignored_block = "tool_begin"
                data = data[m_tbegin.end():]
                continue
            m_tool_code = re.match(r"^<tool_code\b[^>]*>", data, flags=re.IGNORECASE)
            if m_tool_code:
                self._in_ignored_block = "tool_code"
                data = data[m_tool_code.end():]
                continue
            m_tool_call = re.match(r"^<tool_call\b[^>]*>", data, flags=re.IGNORECASE)
            if m_tool_call:
                self._in_ignored_block = "tool_call"
                data = data[m_tool_call.end():]
                continue
            m_begin_file = re.match(r"^<<<\s*BEGIN_FILE\s*>{2,3}", data, flags=re.IGNORECASE)
            if m_begin_file:
                self._in_ignored_block = "begin_file"
                data = data[m_begin_file.end():]
                continue
            m_triple_open = re.match(r"^<<<\s*(?:SYSTEM_)?TOOL_CALL\s*>{2,3}", data, flags=re.IGNORECASE)
            if m_triple_open:
                self._in_ignored_block = "triple_tool_call"
                data = data[m_triple_open.end():]
                continue
            m_tool_code_close = _LEAKED_TOOL_CODE_CLOSE_RE.match(data)
            if m_tool_code_close:
                data = data[m_tool_code_close.end():]
                continue
            m_tool_call_close = _LEAKED_TOOL_CALL_TAG_CLOSE_RE.match(data)
            if m_tool_call_close:
                data = data[m_tool_call_close.end():]
                continue
            m_begin_file_close = _LEAKED_BEGIN_FILE_CLOSE_RE.match(data)
            if m_begin_file_close:
                data = data[m_begin_file_close.end():]
                continue
            m_triple_close = _LEAKED_TRIPLE_TOOL_CALL_CLOSE_RE.match(data)
            if m_triple_close:
                data = data[m_triple_close.end():]
                continue
            m_frame = _NEMOTRON_FRAME_RE.match(data)
            if m_frame:
                data = data[m_frame.end():]
                continue
            m_oc = re.match(r"^<\|(?:open|close)\|>\s*([a-z]{0,9})$", data, flags=re.IGNORECASE)
            if m_oc:
                self._native_pending = data
                break
            m_ctrl = _SPECIAL_CTRL_TOKEN_RE.match(data)
            if m_ctrl:
                data = data[m_ctrl.end():]
                continue
            m_meta = re.match(r"^<kiri-meta\b[^>]*/?>\s*", data, flags=re.IGNORECASE)
            if m_meta:
                data = data[m_meta.end():]
                continue
            m_stance = _SHADE_STANCE_COUNT_RE.match(data)
            if m_stance:
                data = data[m_stance.end():]
                continue
            m_think_close = re.match(r"^</think>\s*", data, flags=re.IGNORECASE)
            if m_think_close:
                data = data[m_think_close.end():]
                continue

            # Partial control tag at end of buffer — hold briefly until tag closes
            if len(data) <= 140 and _is_partial_ctrl_prefix(data):
                # Extra guard: if we already see "<|open|>" or "<|close|>" wait for next few chars ("call", "message", etc.)
                self._native_pending = data
                break

            # Ordinary '<' (e.g. "x < 5" or HTML/code) — emit immediately!
            out.append("<")
            data = data[1:]

        return "".join(out)

    def flush(self) -> str:
        if not self._native_pending:
            return ""
        rem = self._native_pending
        self._native_pending = ""
        if self._in_ignored_block:
            self._in_ignored_block = ""
            return ""
        if _is_partial_ctrl_prefix(rem):
            return ""
        self._emitted_text.append(rem)
        return rem

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._buf += chunk

        if self._mode == "detect":
            stripped = self._buf.lstrip()
            if not stripped:
                return ""
            if stripped.startswith("<kiri-meta"):
                end_idx = stripped.find("/>")
                if end_idx != -1:
                    self._mode = "native"
                    rest = stripped[end_idx + 2 :].lstrip()
                    self._cursor = len(self._buf)
                    cleaned = self._filter_native_chunk(rest) if rest else ""
                    if cleaned:
                        self._emitted_text.append(cleaned)
                        return cleaned
                    return ""
                if len(stripped) > 128:
                    self._mode = "native"
                    self._cursor = len(self._buf)
                    cleaned = self._filter_native_chunk(self._buf)
                    if cleaned:
                        self._emitted_text.append(cleaned)
                    return cleaned
                return ""
            if self._unwrap_json and (stripped.startswith('{"') or stripped.startswith('{\n') or stripped.startswith("```json")):
                self._mode = "json_pre"
            elif stripped == "{" or stripped == "```" or stripped.startswith("`"):
                if len(stripped) >= 8:
                    self._mode = "native"
                    self._cursor = len(self._buf)
                    cleaned = self._filter_native_chunk(self._buf)
                    if cleaned:
                        self._emitted_text.append(cleaned)
                    return cleaned
                return ""
            else:
                self._mode = "native"
                self._cursor = len(self._buf)
                cleaned = self._filter_native_chunk(self._buf)
                if cleaned:
                    self._emitted_text.append(cleaned)
                return cleaned

        if self._mode == "native":
            self._cursor = len(self._buf)
            cleaned = self._filter_native_chunk(chunk)
            if cleaned:
                self._emitted_text.append(cleaned)
            return cleaned

        if self._mode == "json_pre":
            m = _BUBBLE_KEY_RE.search(self._buf)
            if m is None:
                # If it turns out to be a plain JSON code block or non-envelope JSON after 200 chars, emit natively.
                if len(self._buf) > 220 and not self._buf.lstrip().startswith('{"subvocal"'):
                    self._mode = "native"
                    self._cursor = len(self._buf)
                    cleaned = self._filter_native_chunk(self._buf)
                    if cleaned:
                        self._emitted_text.append(cleaned)
                    return cleaned
                return ""
            self._mode = "json_bubble"
            self._cursor = m.end()

        if self._mode == "json_bubble":
            out: list[str] = []
            buf = self._buf
            n = len(buf)
            idx = self._cursor
            while idx < n:
                ch = buf[idx]
                if self._unicode_buf is not None:
                    self._unicode_buf += ch
                    idx += 1
                    if len(self._unicode_buf) == 4:
                        try:
                            out.append(chr(int(self._unicode_buf, 16)))
                        except ValueError:
                            out.append("\\u" + self._unicode_buf)
                        self._unicode_buf = None
                    continue
                if self._escaped:
                    self._escaped = False
                    idx += 1
                    if ch in _JSON_ESC_MAP:
                        out.append(_JSON_ESC_MAP[ch])
                    elif ch == "u":
                        self._unicode_buf = ""
                    else:
                        out.append(ch)
                    continue
                if ch == "\\":
                    self._escaped = True
                    idx += 1
                    continue
                if ch == '"':
                    self._mode = "json_done"
                    idx += 1
                    break
                out.append(ch)
                idx += 1
            self._cursor = idx
            raw_delta = "".join(out)
            delta = self._filter_native_chunk(raw_delta) if raw_delta else ""
            if delta:
                self._emitted_text.append(delta)
            return delta

        return ""


# Backward-compatible symbol name
StreamEnvelopeParser = StreamTextFilter


def _looks_like_tool_request(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if _EXPLICIT_TOOL_NAME_RE.search(raw) or _TOOL_DIRECT_PHRASE_RE.search(raw) or _TOOL_ACTION_TARGET_RE.search(raw):
        return True
    return bool(re.search(r"https?://\S+", raw, flags=re.IGNORECASE))


def _strip_outer_markdown_wrapper(text: str) -> str:
    stripped = str(text or "").strip()
    m = re.match(r"^```(?:markdown|md)\s*\r?\n([\s\S]*?)\r?\n```\s*$", stripped, flags=re.IGNORECASE)
    return m.group(1).strip() if m else stripped


def _extract_balanced_json_dict(text: str) -> dict[str, Any] | None:
    last_close = text.rfind("}")
    if last_close == -1:
        return None
    start_idx = text.find("{")
    ops = 0
    max_ops = max(len(text) * 4, 65_536)
    while start_idx != -1 and start_idx < last_close:
        depth = 0
        in_string = False
        escaped = False
        for idx in range(start_idx, last_close + 1):
            ops += 1
            if ops > max_ops:
                return None
            ch = text[idx]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[start_idx : idx + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(parsed, dict):
                        return parsed
                    break
        start_idx = text.find("{", start_idx + 1)
    return None


def _strip_outer_markdown_fences(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    inner = _LEADING_FENCE_RE.sub("", stripped, count=1)
    inner = _TRAILING_FENCE_RE.sub("", inner, count=1)
    return inner.strip()


def _extract_outermost_json_dict(text: str) -> dict[str, Any] | None:
    first = text.find("{")
    last = text.rfind("}")
    if first == -1 or last <= first:
        return None
    try:
        parsed = json.loads(text[first : last + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_outermost_fenced_span(text: str) -> str | None:
    open_match = _JSON_OPEN_FENCE_RE.search(text) or _OPEN_FENCE_RE.search(text)
    if open_match is None:
        return None
    start = open_match.end()
    close_idx = text.rfind("```")
    if close_idx <= start:
        return text[start:].strip() or None
    return text[start:close_idx].strip() or None


def _parse_json_object(text: str) -> dict[str, Any] | None:
    stripped = str(text or "").strip()
    if not stripped:
        return None
    try:
        direct = json.loads(stripped)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass
    unfenced = _strip_outer_markdown_fences(stripped)
    if unfenced and unfenced != stripped:
        try:
            parsed_unfenced = json.loads(unfenced)
            if isinstance(parsed_unfenced, dict):
                return parsed_unfenced
        except json.JSONDecodeError:
            outer_unfenced = _extract_outermost_json_dict(unfenced)
            if outer_unfenced is not None:
                return outer_unfenced
    fenced_span = _extract_outermost_fenced_span(stripped)
    if fenced_span and fenced_span != stripped:
        try:
            parsed_span = json.loads(fenced_span)
            if isinstance(parsed_span, dict):
                return parsed_span
        except json.JSONDecodeError:
            outer_span = _extract_outermost_json_dict(fenced_span)
            if outer_span is not None:
                return outer_span
    for match in _FENCE_RE.finditer(stripped):
        inner = match.group(1).strip()
        if not inner:
            continue
        try:
            fenced = json.loads(inner)
            if isinstance(fenced, dict):
                return fenced
        except json.JSONDecodeError:
            outer_fenced = _extract_outermost_json_dict(inner)
            if outer_fenced is not None:
                return outer_fenced
            balanced = _extract_balanced_json_dict(inner)
            if balanced is not None:
                return balanced
    outer = _extract_outermost_json_dict(stripped)
    return outer if outer is not None else _extract_balanced_json_dict(stripped)


def _extract_message_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, Mapping) and item.get("type") == "text")
    return str(content or "")


def _ensure_json_prompt_mention(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    copied = [dict(m) for m in messages]
    if any(
        str(m.get("role", "")).strip().lower() in ("system", "user") and "json" in _extract_message_text(m).lower()
        for m in copied
    ):
        return copied
    if copied and str(copied[0].get("role", "")).strip().lower() == "system":
        first_content = copied[0].get("content")
        if isinstance(first_content, str):
            base = first_content.rstrip()
            copied[0] = {**copied[0], "content": f"{base}\nRespond with a valid JSON object." if base else "Respond with a valid JSON object."}
            return copied
        if isinstance(first_content, list):
            copied[0] = {**copied[0], "content": [*first_content, {"type": "text", "text": "Respond with a valid JSON object."}]}
            return copied
    return [{"role": "system", "content": "Respond with a valid JSON object."}, *copied]


def _validate_memory_candidate(raw_cand: Any) -> dict[str, Any] | None:
    if not isinstance(raw_cand, Mapping):
        return None
    category = str(raw_cand.get("category", "")).strip().lower()
    if category not in VALID_MEMORY_CANDIDATE_CATEGORIES:
        return None
    content = str(raw_cand.get("content", "")).strip()
    if not content:
        return None
    try:
        importance = max(1, min(10, int(raw_cand.get("importance", 5))))
    except (TypeError, ValueError):
        importance = 5
    return {"category": category, "content": content, "importance": importance}


def parse_brain_response(
    raw_text: str,
    *,
    snark_locked: bool = False,
    frustration_active: bool = False,
    auto_grounded: bool = False,
    default_mood: str = "chill",
    allow_lookup: bool = False,
) -> dict[str, Any]:
    """Parse native Markdown/text responses (with optional `<kiri-meta/>`) OR transparently unwrap legacy JSON envelopes."""
    del frustration_active, auto_grounded, allow_lookup
    text = _strip_leaked_tool_markup(str(raw_text or "").strip())
    if not text:
        raise ValueError("Empty brain response")

    grounded_lock = bool(snark_locked)
    safe_default_mood = "grounded" if grounded_lock else (default_mood if is_valid_pose(default_mood) else "chill")

    # Transparently unwrap legacy JSON envelopes if a mocked test or older model returned `{"bubble": ...}`.
    if text.startswith("{") or text.startswith("```json"):
        parsed = _parse_json_object(text)
        if parsed is not None and any(k in parsed for k in ("bubble", "text", "response")):
            raw_bubble = parsed.get("bubble")
            if raw_bubble is None:
                raw_bubble = parsed.get("text") if parsed.get("text") is not None else parsed.get("response")
            bubble = _strip_leaked_tool_markup(_KIRI_META_COUNT_RE.sub("", str(raw_bubble or "")).strip())
            if not bubble:
                raise ValueError("Empty bubble in JSON response envelope")
            raw_mood = str(parsed.get("mood", safe_default_mood)).strip().lower()
            mood = "grounded" if grounded_lock else (raw_mood if is_valid_pose(raw_mood) else safe_default_mood)
            raw_follow = str(parsed.get("follow_up_mode", "none")).strip().lower()
            follow_up_mode = raw_follow if raw_follow in VALID_FOLLOW_UP_MODES else "none"
            subvocal = str(parsed.get("subvocal") or "").strip()[:320]
            return {
                "subvocal": subvocal,
                "mood": mood,
                "delay_seconds": 0.0,
                "bubble": bubble,
                "follow_up_mode": follow_up_mode,
                "memory_candidate": _validate_memory_candidate(parsed.get("memory_candidate")),
                "actions": [],
                "action_parse_errors": [],
                "lookup": None,
                "lookup_blocked": False,
            }
        # Reject broken/partial JSON envelopes containing internal envelope keys (`mood`/`bubble`/`subvocal`) or bare `{`
        if parsed is None and (text == "{" or '"mood"' in text or '"bubble"' in text or '"subvocal"' in text):
            raise ValueError("Malformed JSON response envelope")
        if parsed is not None and "mood" in parsed and "bubble" not in parsed and "text" not in parsed and "response" not in parsed:
            raise ValueError("Malformed JSON response envelope: missing bubble")

    body, meta_mood, meta_follow = _strip_meta_prefix(text, default_mood=safe_default_mood)
    had_stray_meta = bool(_KIRI_META_COUNT_RE.search(body))
    if had_stray_meta:
        body = _KIRI_META_COUNT_RE.sub("", body)
    clean_body = _strip_leaked_tool_markup(body.strip())
    if not clean_body:
        if had_stray_meta or _META_TAG_RE.match(text):
            raise ValueError("Empty brain response")
        clean_body = text
    return {
        "subvocal": "",
        "mood": "grounded" if grounded_lock else meta_mood,
        "delay_seconds": 0.0,
        "bubble": clean_body,
        "follow_up_mode": meta_follow,
        "memory_candidate": None,
        "actions": [],
        "action_parse_errors": [],
        "lookup": None,
        "lookup_blocked": False,
    }


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
        scheme = (parsed.scheme or "").strip().lower()
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        return False
    return scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1")


def find_ollama_binary(configured: str = "") -> str | None:
    raw = str(configured or "").strip()
    if raw:
        cand = Path(raw)
        if cand.is_file():
            return str(cand)
        found_cfg = shutil.which(raw)
        if found_cfg:
            return found_cfg
    found = shutil.which("ollama")
    if found:
        return found
    if sys.platform == "win32":
        for cand in (
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
            Path(os.environ.get("ProgramFiles", "")) / "Ollama" / "ollama.exe",
        ):
            if str(cand) and cand.is_file():
                return str(cand)
    return None


def _launch_ollama_serve(exe_path: str) -> subprocess.Popen[bytes]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.Popen([exe_path, "serve"], **kwargs)


def _terminate_process_tree(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            import psutil

            parent = psutil.Process(pid)
            targets = [*parent.children(recursive=True), parent]
            for p in targets:
                try:
                    p.terminate()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(targets, timeout=2.0)
            for p in alive:
                try:
                    p.kill()
                except psutil.NoSuchProcess:
                    pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            return
        except Exception:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass


def _format_local_and_utc(now_dt: datetime) -> tuple[str, str]:
    try:
        local_dt = now_dt.astimezone()
    except (OSError, OverflowError, ValueError):
        local_dt = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=timezone.utc)
    off = local_dt.strftime("%z")
    off_fmt = f"{off[:3]}:{off[3:]}" if len(off) == 5 else off
    local_str = f"{local_dt.strftime('%Y-%m-%d %H:%M')} {off_fmt} ({local_dt.strftime('%A')})" if off_fmt else local_dt.strftime("%Y-%m-%d %H:%M (%A)")
    try:
        utc_dt = local_dt.astimezone(timezone.utc)
    except (OSError, OverflowError, ValueError):
        utc_dt = local_dt.replace(tzinfo=timezone.utc)
    return local_str, utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_tool_target_path(tool_name: str, args: Mapping[str, Any], workspace_path: str = "") -> str | None:
    """Return normalized absolute target path for disjoint-file write batching, or None if not safe to parallelize."""
    if tool_name not in _DISJOINT_SAFE_WRITE_TOOLS:
        return None
    if args.get("workspace"):
        return None
    raw_path = args.get("path") or args.get("file_path") or args.get("filepath")
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return None
    # Multi-file edit arrays cannot be assumed disjoint by single path.
    if tool_name == "fs_edit" and isinstance(args.get("edits"), list) and any(
        isinstance(e, Mapping) and (e.get("path") or e.get("file_path") or e.get("filepath")) for e in args["edits"]
    ):
        return None
    p = Path(os.path.expanduser(raw_path.strip()))
    if not p.is_absolute() and workspace_path:
        p = Path(workspace_path) / p
    try:
        return os.path.normcase(str(p.resolve()))
    except (OSError, ValueError):
        return os.path.normcase(str(p))


@lru_cache(maxsize=128)
def _read_context_file_slice_cached(
    resolved_path: str,
    mtime_ns: int,
    size_bytes: int,
    start_ln: int,
    end_ln: int,
) -> tuple[int, str] | None:
    del mtime_ns, size_bytes
    with open(resolved_path, "rb") as fh:
        if b"\x00" in fh.read(4096):
            return None
    lines = Path(resolved_path).read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines or start_ln > len(lines):
        return None
    actual_end = min(len(lines), end_ln)
    sliced = "\n".join(lines[start_ln - 1 : actual_end])
    if len(sliced) > 24_000:
        return None
    return actual_end, sliced


@lru_cache(maxsize=16)
def _read_attachment_b64_cached(resolved_path: str, mtime_ns: int, size_bytes: int) -> str:
    del mtime_ns, size_bytes
    return base64.b64encode(Path(resolved_path).read_bytes()).decode("ascii")


@lru_cache(maxsize=64)
def _read_attachment_text_cached(resolved_path: str, mtime_ns: int, size_bytes: int) -> str | None:
    del mtime_ns, size_bytes
    raw = Path(resolved_path).read_bytes()
    if b"\x00" in raw[:4096]:
        return None
    return raw.decode("utf-8", errors="replace")


def _parse_file_context_ref(ref: str, *, workspace_path: str = "") -> tuple[Path, int, int] | None:
    """Parse an `@file[:start-end]` reference into `(path, start_line, end_line)`, or None if not a file ref."""
    raw_in = str(ref or "")
    if "\x00" in raw_in:
        return None
    clean = raw_in.strip()
    if not clean:
        return None
    if clean.startswith(("[", "<context_file", "<attached_file", "http://", "https://", "window:", "tab:", "skill:", "artifact:")):
        return None
    low = clean.lower()
    if low in ("@codebase", "codebase", "@docs", "docs"):
        return None
    raw_target = clean.lstrip("@").strip()
    if not raw_target:
        return None
    m = _FILE_REF_SLICE_RE.match(raw_target)
    if m and not (len(raw_target) >= 2 and raw_target[1] == ":" and raw_target[0].isalpha() and m.end(1) == 1):
        path_str = m.group(1)
        start_ln = max(1, int(m.group(2)))
        end_ln = max(start_ln, int(m.group(3))) if m.group(3) else start_ln + 199
    else:
        path_str = raw_target
        start_ln, end_ln = 1, 250
    p = Path(os.path.expanduser(path_str))
    if not p.is_absolute() and workspace_path:
        p = Path(workspace_path) / p
    return p, start_ln, end_ln


def _hydrate_context_ref(ref: str, *, workspace_path: str = "") -> str:
    """Pre-hydrate `@file[:start-end]` references on Turn 0 with mtime/size-keyed LRU caching."""
    raw_in = str(ref or "")
    if "\x00" in raw_in:
        return ""
    clean = raw_in.strip()
    if not clean:
        return ""
    if clean.startswith(("[", "<context_file", "<attached_file")):
        return clean
    if clean.startswith(("http://", "https://", "window:", "tab:", "skill:", "artifact:")):
        return f"- {clean}"
    parsed = _parse_file_context_ref(clean, workspace_path=workspace_path)
    if parsed is None:
        return f"- {clean}"
    p, start_ln, end_ln = parsed
    raw_target = clean.lstrip("@").strip()
    m_slice = _FILE_REF_SLICE_RE.match(raw_target)
    if m_slice and not (len(raw_target) >= 2 and raw_target[1] == ":" and raw_target[0].isalpha() and m_slice.end(1) == 1):
        raw_path_part = m_slice.group(1)
    else:
        raw_path_part = raw_target
    if workspace_path:
        try:
            raw_exp = Path(os.path.expanduser(raw_path_part))
            if not raw_exp.is_absolute():
                ws_root = Path(workspace_path).resolve(strict=False)
                if not p.resolve(strict=False).is_relative_to(ws_root):
                    return f"- {_sanitize_single_line_untrusted(clean, max_len=240)}"
        except (OSError, ValueError):
            return f"- {_sanitize_single_line_untrusted(clean, max_len=240)}"
    if _is_sensitive_auto_inline_path(p):
        return f"- {_sanitize_single_line_untrusted(clean, max_len=240)} [auto-inline blocked: sensitive file]"
    try:
        st = p.stat()
        if stat.S_ISREG(st.st_mode) and st.st_size <= _INLINE_TEXT_MAX_BYTES * 4:
            resolved_key = str(p.resolve())
            cached = _read_context_file_slice_cached(
                resolved_key,
                int(st.st_mtime_ns),
                int(st.st_size),
                start_ln,
                end_ln,
            )
            if cached is not None:
                actual_end, sliced = cached
                return f'<context_file path="{_sanitize_xml_attr(p)}" lines="{start_ln}-{actual_end}">\n{sliced}\n</context_file>'
    except (OSError, ValueError):
        pass
    return f"- {clean}"


def _assemble_context_ref_blocks(
    refs: Sequence[str],
    *,
    workspace_path: str = "",
    max_total_chars: int = _MAX_CONTEXT_REFS_TOTAL_CHARS,
) -> list[str]:
    """Hydrate, deduplicate, and budget-cap Turn-0 context refs while preserving internal directives."""
    hydrated: list[str] = []
    seen: set[str] = set()
    for r in refs:
        block = _hydrate_context_ref(str(r), workspace_path=workspace_path)
        if not block or block in seen:
            continue
        seen.add(block)
        hydrated.append(block)
    if not hydrated:
        return []
    directive_chars = sum(len(b) for b in hydrated if b.startswith(_INTERNAL_DIRECTIVE_PREFIXES))
    non_dir_budget = max(0, int(max_total_chars) - directive_chars)
    used_non_dir = 0
    truncated_non_dir = False
    out: list[str] = []
    for b in hydrated:
        if b.startswith(_INTERNAL_DIRECTIVE_PREFIXES):
            out.append(b)
            continue
        if truncated_non_dir:
            continue
        if used_non_dir + len(b) <= non_dir_budget:
            out.append(b)
            used_non_dir += len(b)
        else:
            remaining = non_dir_budget - used_non_dir
            if remaining >= 256:
                marker = "\n... [context references truncated to budget]"
                suffix = f"{marker}\n</context_file>" if b.startswith("<context_file") else marker
                keep = max(0, remaining - len(suffix))
                if keep > 0:
                    out.append(b[:keep].rstrip() + suffix)
            truncated_non_dir = True
    return out


def _compact_tool_output_for_history(content: str, *, max_chars: int = 2400) -> str:
    raw = str(content or "")
    if len(raw) <= max_chars:
        return raw
    head = raw[: int(max_chars * 0.65)].rstrip()
    tail = raw[-int(max_chars * 0.25) :].lstrip()
    return f"{head}\n... [compacted {len(raw) - len(head) - len(tail)} chars for history] ...\n{tail}"


_CONTEXT_CACHE_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)


def _normalize_context_cache_query(query: str) -> str:
    return " ".join(str(query or "").strip().casefold().split())


def _normalize_context_cache_workspace(workspace_path: str | Path | None) -> str:
    raw = str(workspace_path or "").strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(str(Path(raw).resolve(strict=False)))
    except (OSError, ValueError):
        return os.path.normcase(raw)


def _l2_normalize_vector(values: Sequence[float] | None) -> tuple[float, ...]:
    if not values:
        return ()
    vec: list[float] = []
    norm_sq = 0.0
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return ()
        val = float(item)
        if not math.isfinite(val):
            return ()
        vec.append(val)
        norm_sq += val * val
    if norm_sq <= 1e-24:
        return ()
    norm = math.sqrt(norm_sq)
    if norm <= 1e-12:
        return ()
    inv = 1.0 / norm
    return tuple(v * inv for v in vec)


def _fallback_context_embed(text: str, *, dim: int = 256) -> tuple[float, ...]:
    """Pure-stdlib signed word + char-3gram feature hashing embedder with L2 normalization."""
    normalized = _normalize_context_cache_query(text)
    if not normalized or dim <= 0:
        return ()
    vec = [0.0] * dim

    def _project(feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "little", signed=False)
        idx = h % dim
        sign = 1.0 if ((h >> 63) & 1) == 0 else -1.0
        vec[idx] += sign * weight

    for word in _CONTEXT_CACHE_WORD_RE.findall(normalized):
        _project(f"w:{word}", 1.5)
        padded = f" {word} "
        for i in range(len(padded) - 2):
            _project(f"wc3:{padded[i : i + 3]}", 0.75)

    stream = f" {normalized} "
    for i in range(len(stream) - 2):
        _project(f"c3:{stream[i : i + 3]}", 1.0)

    return _l2_normalize_vector(vec)


def _clone_cache_value(val: Any) -> Any:
    if isinstance(val, Mapping):
        return {k: _clone_cache_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_clone_cache_value(v) for v in val]
    if isinstance(val, tuple):
        return tuple(_clone_cache_value(v) for v in val)
    return val


@dataclass(frozen=True, slots=True)
class ContextCacheLookupResult:
    """Result returned by HybridContextCache lookups."""

    hit: bool
    hit_type: str
    chunks: tuple[dict[str, Any], ...] = ()
    similarity: float = 0.0
    matched_query: str = ""
    age_s: float = 0.0


@dataclass(slots=True)
class _ContextCacheEntry:
    key: tuple[str, str, int, str]
    query: str
    normalized_query: str
    scope: str
    workspace: str
    index_version: int
    top_k: int
    chunks: tuple[dict[str, Any], ...]
    embedding: tuple[float, ...]
    embedder_sig: str
    created_at: float
    expires_at: float
    last_accessed_at: float
    hit_count: int = 0


class HybridContextCache:
    """Thread-safe exact-LRU + cosine semantic RAG context cache with deterministic TTL eviction."""

    def __init__(
        self,
        *,
        max_entries: int = 128,
        ttl_s: float = 300.0,
        similarity_threshold: float = 0.85,
        embedder: Any = None,
        embed_fn: Callable[[str], Sequence[float]] | None = None,
        fallback_dim: int = 256,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max(0, int(max_entries))
        self._ttl_s = _parse_finite_float(ttl_s, 300.0, min_val=0.0)
        self._similarity_threshold = _parse_finite_float(similarity_threshold, 0.85, min_val=0.0, max_val=1.0)
        self._embedder = embedder
        self._embed_fn = embed_fn
        self._fallback_dim = max(16, int(fallback_dim))
        self._clock = monotonic_clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[tuple[str, str, int, str], _ContextCacheEntry] = OrderedDict()
        self._stats: dict[str, int] = {
            "exact_hits": 0,
            "semantic_hits": 0,
            "misses": 0,
            "puts": 0,
            "evictions_lru": 0,
            "evictions_ttl": 0,
            "invalidations": 0,
        }

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    @property
    def similarity_threshold(self) -> float:
        return self._similarity_threshold

    @property
    def size(self) -> int:
        with self._lock:
            self._evict_expired_locked(float(self._clock()))
            return len(self._entries)

    def __len__(self) -> int:
        return self.size

    @staticmethod
    def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
        """Compute cosine similarity between two finite equal-length vectors."""
        if not vec_a or not vec_b or len(vec_a) != len(vec_b):
            return 0.0
        dot = 0.0
        norm_a_sq = 0.0
        norm_b_sq = 0.0
        for a_raw, b_raw in zip(vec_a, vec_b):
            if (
                isinstance(a_raw, bool)
                or isinstance(b_raw, bool)
                or not isinstance(a_raw, (int, float))
                or not isinstance(b_raw, (int, float))
            ):
                return 0.0
            a = float(a_raw)
            b = float(b_raw)
            if not (math.isfinite(a) and math.isfinite(b)):
                return 0.0
            dot += a * b
            norm_a_sq += a * a
            norm_b_sq += b * b
        if norm_a_sq <= 1e-24 or norm_b_sq <= 1e-24:
            return 0.0
        denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
        if denom <= 1e-12:
            return 0.0
        sim = dot / denom
        if not math.isfinite(sim):
            return 0.0
        return max(-1.0, min(1.0, sim))

    def _resolve_embedding(
        self,
        normalized_query: str,
        *,
        embedding: Sequence[float] | None = None,
        embedder: Any = None,
    ) -> tuple[tuple[float, ...], str]:
        if embedding is not None:
            vec = _l2_normalize_vector(embedding)
            return vec, (f"explicit:{len(vec)}" if vec else "")
        emb = embedder if embedder is not None else self._embedder
        if emb is not None and callable(getattr(emb, "embed", None)):
            try:
                raw_vec = emb.embed(normalized_query)
                vec = _l2_normalize_vector(raw_vec)
                if vec:
                    emb_name = str(getattr(emb, "name", "") or type(emb).__name__)
                    return vec, f"{emb_name}:{len(vec)}"
            except Exception:
                logger.debug("HybridContextCache embedder failed; falling back to hash embedder", exc_info=True)
        elif callable(self._embed_fn):
            try:
                raw_vec = self._embed_fn(normalized_query)
                vec = _l2_normalize_vector(raw_vec)
                if vec:
                    return vec, f"fn:{id(self._embed_fn)}:{len(vec)}"
            except Exception:
                logger.debug("HybridContextCache embed_fn failed; falling back to hash embedder", exc_info=True)
        vec = _fallback_context_embed(normalized_query, dim=self._fallback_dim)
        return vec, (f"builtin_hash:{self._fallback_dim}" if vec else "")

    def _evict_expired_locked(self, now: float) -> int:
        expired_keys = [k for k, entry in self._entries.items() if now >= entry.expires_at]
        for k in expired_keys:
            self._entries.pop(k, None)
        if expired_keys:
            self._stats["evictions_ttl"] += len(expired_keys)
        return len(expired_keys)

    def evict_expired(self) -> int:
        with self._lock:
            return self._evict_expired_locked(float(self._clock()))

    def has_exact(
        self,
        query: str,
        *,
        scope: str = "all",
        workspace_path: str | Path | None = None,
        top_k: int = 5,
        index_version: int = 0,
    ) -> bool:
        """Non-counting exact presence check so warmup skips existing entries without affecting hit stats."""
        norm_q = _normalize_context_cache_query(query)
        if not norm_q or self._max_entries <= 0:
            return False
        norm_scope = str(scope or "all").strip().lower() or "all"
        norm_ws = _normalize_context_cache_workspace(workspace_path)
        ver = int(index_version)
        eff_k = max(1, int(top_k))
        exact_key = (norm_scope, norm_ws, ver, norm_q)
        with self._lock:
            self._evict_expired_locked(float(self._clock()))
            entry = self._entries.get(exact_key)
            return entry is not None and entry.top_k >= eff_k

    def lookup(
        self,
        query: str,
        *,
        scope: str = "all",
        workspace_path: str | Path | None = None,
        top_k: int = 5,
        index_version: int = 0,
        embedding: Sequence[float] | None = None,
        embedder: Any = None,
        allow_semantic: bool = True,
    ) -> ContextCacheLookupResult:
        norm_q = _normalize_context_cache_query(query)
        norm_scope = str(scope or "all").strip().lower() or "all"
        norm_ws = _normalize_context_cache_workspace(workspace_path)
        ver = int(index_version)
        eff_k = max(1, int(top_k))
        if not norm_q or self._max_entries <= 0:
            with self._lock:
                self._stats["misses"] += 1
            return ContextCacheLookupResult(hit=False, hit_type="miss")

        exact_key = (norm_scope, norm_ws, ver, norm_q)
        with self._lock:
            now = float(self._clock())
            self._evict_expired_locked(now)
            exact_entry = self._entries.get(exact_key)
            if exact_entry is not None and exact_entry.top_k >= eff_k:
                self._entries.move_to_end(exact_key)
                exact_entry.last_accessed_at = now
                exact_entry.hit_count += 1
                self._stats["exact_hits"] += 1
                return ContextCacheLookupResult(
                    hit=True,
                    hit_type="exact",
                    chunks=tuple(_clone_cache_value(c) for c in exact_entry.chunks[:eff_k]),
                    similarity=1.0,
                    matched_query=exact_entry.query,
                    age_s=max(0.0, now - exact_entry.created_at),
                )
            has_semantic_candidate = allow_semantic and any(
                e.scope == norm_scope
                and e.workspace == norm_ws
                and e.index_version == ver
                and e.top_k >= eff_k
                and bool(e.embedding)
                for e in self._entries.values()
            )
            if not has_semantic_candidate:
                self._stats["misses"] += 1
                return ContextCacheLookupResult(hit=False, hit_type="miss")

        q_vec, q_sig = self._resolve_embedding(norm_q, embedding=embedding, embedder=embedder)
        if not q_vec:
            with self._lock:
                self._stats["misses"] += 1
            return ContextCacheLookupResult(hit=False, hit_type="miss")

        q_len = len(q_vec)
        with self._lock:
            now = float(self._clock())
            self._evict_expired_locked(now)
            best_entry: _ContextCacheEntry | None = None
            best_sim = -2.0
            for entry in self._entries.values():
                if (
                    entry.scope != norm_scope
                    or entry.workspace != norm_ws
                    or entry.index_version != ver
                    or entry.top_k < eff_k
                    or entry.embedder_sig != q_sig
                    or len(entry.embedding) != q_len
                ):
                    continue
                sim = sum(a * b for a, b in zip(q_vec, entry.embedding))
                if not math.isfinite(sim):
                    continue
                sim = max(-1.0, min(1.0, sim))
                if best_entry is None or sim > best_sim or (
                    sim == best_sim
                    and (entry.last_accessed_at, entry.key) > (best_entry.last_accessed_at, best_entry.key)
                ):
                    best_entry = entry
                    best_sim = sim
            if best_entry is not None and best_sim >= self._similarity_threshold:
                self._entries.move_to_end(best_entry.key)
                best_entry.last_accessed_at = now
                best_entry.hit_count += 1
                self._stats["semantic_hits"] += 1
                return ContextCacheLookupResult(
                    hit=True,
                    hit_type="semantic",
                    chunks=tuple(_clone_cache_value(c) for c in best_entry.chunks[:eff_k]),
                    similarity=round(best_sim, 6),
                    matched_query=best_entry.query,
                    age_s=max(0.0, now - best_entry.created_at),
                )
            self._stats["misses"] += 1
            return ContextCacheLookupResult(hit=False, hit_type="miss")

    def get(self, query: str, **kwargs: Any) -> list[dict[str, Any]] | None:
        res = self.lookup(query, **kwargs)
        return [dict(c) for c in res.chunks] if res.hit else None

    def put(
        self,
        query: str,
        chunks: Sequence[Mapping[str, Any]],
        *,
        scope: str = "all",
        workspace_path: str | Path | None = None,
        top_k: int = 5,
        index_version: int = 0,
        ttl_s: float | None = None,
        embedding: Sequence[float] | None = None,
        embedder: Any = None,
    ) -> bool:
        norm_q = _normalize_context_cache_query(query)
        if not norm_q or self._max_entries <= 0:
            return False
        eff_ttl = self._ttl_s if ttl_s is None else _parse_finite_float(ttl_s, self._ttl_s, min_val=0.0)
        if eff_ttl <= 0.0:
            return False
        norm_scope = str(scope or "all").strip().lower() or "all"
        norm_ws = _normalize_context_cache_workspace(workspace_path)
        ver = int(index_version)
        cloned = tuple(_clone_cache_value(dict(c)) for c in chunks if isinstance(c, Mapping))
        stored_top_k = max(1, int(top_k), len(cloned))
        vec, sig = self._resolve_embedding(norm_q, embedding=embedding, embedder=embedder)
        key = (norm_scope, norm_ws, ver, norm_q)
        with self._lock:
            now = float(self._clock())
            self._evict_expired_locked(now)
            self._entries[key] = _ContextCacheEntry(
                key=key,
                query=str(query or "").strip(),
                normalized_query=norm_q,
                scope=norm_scope,
                workspace=norm_ws,
                index_version=ver,
                top_k=stored_top_k,
                chunks=cloned,
                embedding=vec,
                embedder_sig=sig,
                created_at=now,
                expires_at=now + eff_ttl,
                last_accessed_at=now,
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
                self._stats["evictions_lru"] += 1
            self._stats["puts"] += 1
        return True

    def invalidate(
        self,
        *,
        scope: str | None = None,
        workspace_path: str | Path | None = None,
        index_version: int | None = None,
    ) -> int:
        norm_scope = str(scope).strip().lower() if scope is not None else None
        norm_ws = _normalize_context_cache_workspace(workspace_path) if workspace_path is not None else None
        ver = int(index_version) if index_version is not None else None
        with self._lock:
            if norm_scope is None and norm_ws is None and ver is None:
                removed = len(self._entries)
                self._entries.clear()
            else:
                to_drop = [
                    k
                    for k, entry in self._entries.items()
                    if (norm_scope is None or entry.scope == norm_scope)
                    and (norm_ws is None or entry.workspace == norm_ws)
                    and (ver is None or entry.index_version == ver)
                ]
                for k in to_drop:
                    self._entries.pop(k, None)
                removed = len(to_drop)
            if removed:
                self._stats["invalidations"] += removed
            return removed

    def clear(self) -> int:
        return self.invalidate()

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            self._evict_expired_locked(float(self._clock()))
            exact = self._stats["exact_hits"]
            sem = self._stats["semantic_hits"]
            misses = self._stats["misses"]
            hits = exact + sem
            total = hits + misses
            return {
                "entries": len(self._entries),
                "max_entries": self._max_entries,
                "ttl_s": self._ttl_s,
                "similarity_threshold": self._similarity_threshold,
                "exact_hits": exact,
                "semantic_hits": sem,
                "hits": hits,
                "misses": misses,
                "hit_rate": round(hits / total, 4) if total > 0 else 0.0,
                "puts": self._stats["puts"],
                "evictions_lru": self._stats["evictions_lru"],
                "evictions_ttl": self._stats["evictions_ttl"],
                "invalidations": self._stats["invalidations"],
            }


@dataclass(frozen=True, slots=True)
class WarmupIntent:
    """Ranked semantic cache warmup query derived from User Twin rules or recent episodic memory."""

    query: str
    source: str
    category: str
    score: float


def _extract_first_text(mapping: Mapping[str, Any], keys: Sequence[str], *, max_len: int = 180) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str):
            clean = _sanitize_single_line_untrusted(val, max_len=max_len).lstrip("-•* \t").strip()
            if clean:
                return clean
    return ""


def extract_warmup_intents(
    user_twin_rules: Sequence[Any] | Mapping[str, Any] = (),
    recent_episodic: Sequence[Any] = (),
    *,
    max_intents: int = 8,
) -> list[WarmupIntent]:
    """Deterministically rank and deduplicate likely-needed RAG intents for cold-start cache warmup."""
    eff_max = max(0, int(max_intents))
    if eff_max == 0:
        return []

    raw_rules: Sequence[Any] = ()
    if isinstance(user_twin_rules, Mapping):
        nested = user_twin_rules.get("rules")
        if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
            raw_rules = nested
    elif isinstance(user_twin_rules, Sequence) and not isinstance(user_twin_rules, (str, bytes)):
        raw_rules = user_twin_rules

    candidates: list[tuple[WarmupIntent, int, str]] = []
    order = 0

    for idx, item in enumerate(raw_rules):
        pinned = False
        weight = 0.85
        confirmations = 0
        category = "user_twin"
        raw_text = ""
        if isinstance(item, str):
            raw_text = item
        elif isinstance(item, Mapping):
            raw_text = _extract_first_text(item, ("text", "rule", "content", "query", "intent"), max_len=180)
            pinned = bool(item.get("pinned", False))
            weight = _parse_finite_float(item.get("effective_weight", item.get("weight")), 0.72, min_val=0.0, max_val=2.0)
            confirmations = _parse_clamped_int(item.get("confirmations"), 0, min_val=0, max_val=50)
            category = str(item.get("domain") or "user_twin").strip() or "user_twin"
        clean = _sanitize_single_line_untrusted(raw_text, max_len=180).lstrip("-•* \t").strip()
        if len(clean) < 3:
            continue
        score = (1.2 if pinned else 0.0) + weight + min(0.25, 0.05 * confirmations) - idx * 0.01
        norm_q = _normalize_context_cache_query(clean)
        if norm_q:
            candidates.append((WarmupIntent(query=clean, source="user_twin", category=category, score=round(score, 4)), order, norm_q))
            order += 1

    raw_ep: Sequence[Any] = (
        recent_episodic
        if isinstance(recent_episodic, Sequence) and not isinstance(recent_episodic, (str, bytes))
        else ()
    )
    for idx, item in enumerate(raw_ep):
        sub_cands: list[tuple[str, str, float]] = []
        if isinstance(item, str):
            clean = _sanitize_single_line_untrusted(item, max_len=180).lstrip("-•* \t").strip()
            if len(clean) >= 3:
                sub_cands.append((clean, "episodic", 0.0))
        elif isinstance(item, Mapping):
            prio = _parse_finite_float(item.get("priority"), 0.0, min_val=0.0, max_val=10.0)
            imp = _parse_finite_float(item.get("importance"), 0.0, min_val=0.0, max_val=10.0)
            tension = _parse_finite_float(item.get("unresolved_tension"), 0.0, min_val=0.0, max_val=1.0)
            prio_bonus = min(0.35, max(0.0, min(0.25, prio * 0.025) + min(0.25, imp * 0.025) + min(0.2, tension * 0.2)))
            cat = str(item.get("category") or item.get("action_type") or item.get("source_type") or "episodic").strip() or "episodic"
            raw_highlights = item.get("highlights")
            highlight_added = 0
            if isinstance(raw_highlights, Sequence) and not isinstance(raw_highlights, (str, bytes)):
                for hl in raw_highlights:
                    if highlight_added >= 2:
                        break
                    hl_clean = _sanitize_single_line_untrusted(hl, max_len=180).lstrip("-•* \t").strip()
                    if len(hl_clean) >= 3:
                        sub_cands.append((hl_clean, cat, prio_bonus))
                        highlight_added += 1
            topic_s = _extract_first_text(item, ("topic",), max_len=100)
            ctx_s = _extract_first_text(item, ("context_summary",), max_len=160)
            primary = ""
            if topic_s and ctx_s:
                combined = ctx_s if topic_s.casefold() in ctx_s.casefold() else f"{topic_s}: {ctx_s}"
                primary = _sanitize_single_line_untrusted(combined, max_len=180)
            else:
                primary = topic_s or ctx_s or _extract_first_text(
                    item, ("query", "summary", "title", "content", "entry_text"), max_len=180
                )
            if len(primary) >= 3:
                entry_penalty = -0.08 if highlight_added > 0 else 0.0
                sub_cands.append((primary, cat, prio_bonus + entry_penalty))
        for sub_idx, (clean, cat, bonus) in enumerate(sub_cands):
            score = 1.05 + bonus - idx * 0.03 - sub_idx * 0.02
            norm_q = _normalize_context_cache_query(clean)
            if norm_q:
                candidates.append((WarmupIntent(query=clean, source="episodic", category=cat, score=round(score, 4)), order, norm_q))
                order += 1

    best_by_norm: dict[str, tuple[WarmupIntent, int]] = {}
    for intent_obj, ord_idx, norm_q in candidates:
        prev = best_by_norm.get(norm_q)
        if prev is None or (intent_obj.score, -ord_idx) > (prev[0].score, -prev[1]):
            best_by_norm[norm_q] = (intent_obj, ord_idx)

    ranked = sorted(best_by_norm.items(), key=lambda kv: (-kv[1][0].score, kv[1][1], kv[0]))
    return [intent_obj for _norm, (intent_obj, _ord) in ranked[:eff_max]]


class HybridBrain:
    """Native-streaming multi-provider brain with tool-trajectory memory, parallel DAG tool execution, and rolling compaction."""

    def __init__(
        self,
        config: BrainConfig | Mapping[str, Any] | None = None,
        *,
        agent_config: Mapping[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        ollama_launcher: Callable[[str], Any] | None = None,
        ollama_binary_finder: Callable[[str], str | None] = find_ollama_binary,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        monotonic_clock: Callable[[], float] = time.monotonic,
        capability_manifest: str = "",
        context_cache: HybridContextCache | None = None,
        memory_store: Any = None,
        recall_engine: Any = None,
        autopsy_engine: failure_autopsy.FailureAutopsyEngine | None = None,
    ) -> None:
        self.config: BrainConfig = (
            config if isinstance(config, BrainConfig) else BrainConfig.from_mapping(config, agent_cfg=agent_config)
        )
        self._memory_store: Any = memory_store
        self._recall_engine: Any = recall_engine
        self._failure_autopsy: failure_autopsy.FailureAutopsyEngine = (
            autopsy_engine if autopsy_engine is not None else failure_autopsy.FailureAutopsyEngine(recall_engine=recall_engine)
        )
        self._last_autopsy_report: dict[str, Any] | None = None
        self._injected_autopsy_rule_ids: list[str] = []
        self._transport = transport
        self._now_dt_provider = now_dt_provider
        self._ollama_launcher = ollama_launcher
        self._ollama_binary_finder = ollama_binary_finder
        self._sleep_fn = sleep_fn
        self._monotonic_clock = monotonic_clock
        self._client: httpx.AsyncClient | None = None
        self._ollama_client: httpx.AsyncClient | None = None
        self._ollama_proc: Any | None = None
        self._ollama_proc_lock: asyncio.Lock | None = None
        self._ollama_idle_timer: asyncio.TimerHandle | None = None
        self._ollama_stop_tasks: set[asyncio.Task[Any]] = set()
        self._ollama_inflight: int = 0
        self._privacy_mode: bool = bool(self.config.privacy_mode)
        self._nvidia_api_key: str = os.environ.get(self.config.nvidia_api_key_env, "").strip()
        self._nvidia_secondary_api_key: str = (
            os.environ.get(self.config.nvidia_secondary_api_key_env, "").strip()
            if self.config.nvidia_secondary_api_key_env
            else ""
        )
        self._nvidia_rr_counter: int = 0
        self._api_key: str = os.environ.get(self.config.api_key_env, "").strip()
        self._gemini_api_key: str = os.environ.get(self.config.gemini_api_key_env, "").strip()
        self._provider_cooldown_until: dict[str, float] = {}
        self._last_provider_used: str = self.config.primary_provider
        self._last_model_used: str = self._model_for_provider(self.config.primary_provider)
        self._hist_maxlen: int | None = None if int(self.config.max_history_turns) < 0 else max(0, int(self.config.max_history_turns))
        self._histories: dict[str, deque[tuple[str, str]]] = {"default": deque(maxlen=self._hist_maxlen)}
        self._tool_trajectories: dict[str, deque[list[dict[str, Any]]]] = {"default": deque(maxlen=6)}
        self._thread_summaries: dict[str, str] = {}
        self._compacting_threads: set[str] = set()
        self._compaction_tasks: set[asyncio.Task[Any]] = set()
        self._history_signatures_map: dict[str, deque[str]] = {"default": deque(maxlen=self._hist_maxlen)}
        self._subvocal_histories: dict[str, deque[str]] = {"default": deque(maxlen=self._hist_maxlen)}
        self._speaker_labels: dict[str, deque[str]] = {"default": deque(maxlen=self._hist_maxlen)}
        self._last_persona_signature: str = ""
        self._turn_counts: dict[str, int] = {"default": 0}
        self._autonomous_budget_date: str = ""
        self._autonomous_quips_used: int = 0
        self._autonomous_inflight: int = 0
        self._foreground_inflight: int = 0
        self._capability_manifest: str = ""
        self._system_prompt: str = STATIC_SYSTEM_PROMPT
        self._system_prompt_cache: OrderedDict[tuple[str, str, str, str], str] = OrderedDict()
        self._last_finish_reason: str = "unknown"
        self._rag_trace_seq: int = 0
        self._tool_evolution_checked: bool = False
        self._last_tool_evolution_report: dict[str, Any] | None = None
        self._context_cache: HybridContextCache = (
            context_cache
            if context_cache is not None
            else HybridContextCache(
                max_entries=int(self.config.rag_cache_max_entries) if self.config.rag_cache_enabled else 0,
                ttl_s=float(self.config.rag_cache_ttl_s),
                similarity_threshold=float(self.config.rag_cache_similarity_threshold),
                monotonic_clock=self._monotonic_clock,
            )
        )
        self._warmup_lock = threading.RLock()
        _warmup_enabled = bool(
            self.config.rag_cache_enabled
            and self.config.rag_cache_warmup_enabled
            and self._context_cache.max_entries > 0
        )
        self._warmup_state: str = "idle" if _warmup_enabled else "disabled"
        self._warmup_ready: bool = False
        self._warmup_in_progress: bool = False
        self._warmup_total_intents: int = 0
        self._warmup_processed_intents: int = 0
        self._warmup_populated_count: int = 0
        self._warmup_skipped_count: int = 0
        self._warmup_failed_count: int = 0
        self._warmup_duration_ms: int = 0
        self._warmup_last_error: str = ""
        self._warmup_intents: tuple[str, ...] = ()
        self._warmup_task: asyncio.Task[Any] | None = None
        self._last_effort_used: str = ""
        self._last_tokens: tuple[int, int, int] = (0, 0, 0)
        self._pantheon_hp: Any = None
        self._pantheon_conclave: Any = None
        self._pantheon_parliament: Any = None
        self._pantheon_autonomy: Any = None
        self._conclave_memory_cache: deque[dict[str, Any]] = deque(maxlen=24)
        self._shade_dialogue_rotator = ShadeDialogueRotator()
        if capability_manifest:
            self.set_static_capability_manifest(capability_manifest)
        self.stats: dict[str, int] = {
            "requests": 0,
            "nvidia_calls": 0,
            "nvidia_key1_calls": 0,
            "nvidia_key2_calls": 0,
            "nvidia_key_failovers": 0,
            "steward_calls": 0,
            "steward_foreground_yields": 0,
            "nvidia_failures": 0,
            "nvidia_retries": 0,
            "gemini_calls": 0,
            "gemini_failures": 0,
            "gemini_retries": 0,
            "gemini_cooldown_skips": 0,
            "provider_failovers": 0,
            "deepseek_calls": 0,
            "deepseek_failures": 0,
            "deepseek_retries": 0,
            "cloud_calls": 0,
            "cloud_failures": 0,
            "cloud_retries": 0,
            "ollama_calls": 0,
            "ollama_failures": 0,
            "ollama_auto_starts": 0,
            "ollama_auto_stops": 0,
            "ollama_blocked_agentic": 0,
            "local_fallbacks": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_hit_tokens": 0,
            "autonomous_requests": 0,
            "autonomous_successes": 0,
            "autonomous_timeouts": 0,
            "autonomous_fallbacks": 0,
            "episodic_requests": 0,
            "rem_open_loops_surfaced": 0,
            "failure_autopsy_runs": 0,
            "failure_autopsy_verified": 0,
            "failure_autopsy_pruned": 0,
            "failure_autopsy_prevented": 0,
            "failure_autopsy_blocked": 0,
            "tool_loops": 0,
            "tool_calls_executed": 0,
            "context_compactions": 0,
            "rag_cache_exact_hits": 0,
            "rag_cache_semantic_hits": 0,
            "rag_cache_misses": 0,
            "rag_cache_warmup_runs": 0,
            "rag_cache_warmup_entries": 0,
        }

    def __repr__(self) -> str:
        return (
            f"HybridBrain(primary_provider={self.config.primary_provider!r}, "
            f"backup_provider={self.config.backup_provider!r}, "
            f"nvidia_model={self.config.nvidia_model!r}, "
            f"gemini_model={self.config.gemini_model!r}, "
            f"deepseek_model={self.config.deepseek_model!r}, "
            f"privacy_mode={self._privacy_mode}, "
            f"has_api_key={bool(self._resolve_api_key())})"
        )

    @property
    def privacy_mode(self) -> bool:
        return self._privacy_mode

    @property
    def is_foreground_busy(self) -> bool:
        return self._foreground_inflight > 0

    @property
    def capability_manifest(self) -> str:
        return self._capability_manifest

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    @property
    def context_cache(self) -> HybridContextCache:
        return self._context_cache

    def invalidate_context_cache(
        self,
        scope: str | None = None,
        workspace_path: str | Path | None = None,
        index_version: int | None = None,
    ) -> int:
        """Clear matching entries from the RAG/context cache and return removed count."""
        return int(
            self._context_cache.invalidate(
                scope=scope,
                workspace_path=workspace_path,
                index_version=index_version,
            )
        )

    @staticmethod
    def _resolve_indexer_cache_meta(indexer: Any) -> tuple[int, Any]:
        raw_ver = getattr(indexer, "_vec_cache_version", 0)
        try:
            idx_ver = int(raw_ver) if not isinstance(raw_ver, bool) else 0
        except (TypeError, ValueError):
            idx_ver = 0
        emb = getattr(indexer, "embedder", None)
        idx_emb = emb if (emb is not None and callable(getattr(emb, "embed", None))) else None
        return idx_ver, idx_emb

    async def retrieve_context(
        self,
        query: str,
        *,
        indexer: Any,
        scope: str = "workspace",
        workspace_path: str | None = None,
        top_k: int = 5,
        use_cache: bool = True,
        allow_semantic: bool = True,
    ) -> tuple[list[dict[str, Any]], ContextCacheLookupResult]:
        """Retrieve RAG chunks via HybridContextCache before falling back to indexer.search."""
        miss = ContextCacheLookupResult(hit=False, hit_type="miss")
        if indexer is None or not hasattr(indexer, "search") or not str(query or "").strip():
            return [], miss
        idx_ver, idx_embedder = self._resolve_indexer_cache_meta(indexer)
        cache_active = bool(use_cache and self.config.rag_cache_enabled and self._context_cache.max_entries > 0)
        if cache_active:
            invalidate_on_recall(self._context_cache, stats=self.stats)
            cached = self._context_cache.lookup(
                query,
                scope=scope,
                workspace_path=workspace_path,
                top_k=top_k,
                index_version=idx_ver,
                embedder=idx_embedder,
                allow_semantic=allow_semantic,
            )
            if cached.hit:
                stat_key = "rag_cache_exact_hits" if cached.hit_type == "exact" else "rag_cache_semantic_hits"
                self.stats[stat_key] = self.stats.get(stat_key, 0) + 1
                return [dict(c) for c in cached.chunks], cached
            self.stats["rag_cache_misses"] = self.stats.get("rag_cache_misses", 0) + 1

        raw_hits = await asyncio.to_thread(
            indexer.search,
            query,
            scope=scope,
            workspace_path=workspace_path or None,
            top_k=top_k,
        )
        hits = [dict(h) for h in raw_hits if isinstance(h, Mapping)] if raw_hits else []
        if cache_active and hits:
            self._context_cache.put(
                query,
                hits,
                scope=scope,
                workspace_path=workspace_path,
                top_k=top_k,
                index_version=idx_ver,
                embedder=idx_embedder,
            )
        return hits, miss

    def get_warmup_status(self) -> dict[str, Any]:
        """Return snapshot of semantic cache warmup readiness and cache hit statistics."""
        cache_stats = self._context_cache.get_stats()
        enabled = bool(
            self.config.rag_cache_enabled
            and self.config.rag_cache_warmup_enabled
            and self._context_cache.max_entries > 0
        )
        with self._warmup_lock:
            return {
                "ok": True,
                "status": self._warmup_state if enabled else "disabled",
                "ready": bool(self._warmup_ready) if enabled else False,
                "warming": bool(self._warmup_in_progress),
                "enabled": enabled,
                "cached_count": int(cache_stats["entries"]),
                "max_entries": int(cache_stats["max_entries"]),
                "populated_count": int(self._warmup_populated_count),
                "total_intents": int(self._warmup_total_intents),
                "processed_intents": int(self._warmup_processed_intents),
                "skipped_count": int(self._warmup_skipped_count),
                "failed_count": int(self._warmup_failed_count),
                "duration_ms": int(self._warmup_duration_ms),
                "hit_rate": float(cache_stats["hit_rate"]),
                "exact_hits": int(cache_stats["exact_hits"]),
                "semantic_hits": int(cache_stats["semantic_hits"]),
                "hits": int(cache_stats["hits"]),
                "misses": int(cache_stats["misses"]),
                "last_error": str(self._warmup_last_error),
                "intents": list(self._warmup_intents),
            }

    @staticmethod
    def _emit_warmup_event(bus: Any, topic: str, payload: Mapping[str, Any]) -> None:
        if bus is None or not hasattr(bus, "emit_nowait"):
            return
        try:
            from core.bus import Event, Priority

            bus.emit_nowait(Event(topic=topic, payload=dict(payload), source="brain", priority=Priority.LOW))
        except Exception:
            pass

    async def prefetch_warmup(
        self,
        user_twin_rules: Sequence[Any] | Mapping[str, Any] = (),
        recent_episodic: Sequence[Any] = (),
        *,
        indexer: Any = None,
        scope: str = "workspace",
        scopes: Sequence[str] | None = None,
        workspace_path: str | Path | None = None,
        top_k: int | None = None,
        max_intents: int | None = None,
        embedder: Any = None,
        ttl_s: float | None = None,
        fallback_chunks_builder: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        bus: Any = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Prefetch top-N likely query intents into HybridContextCache to eliminate cold-start RAG latency."""
        if not (
            self.config.rag_cache_enabled
            and self.config.rag_cache_warmup_enabled
            and self._context_cache.max_entries > 0
        ):
            with self._warmup_lock:
                self._warmup_state = "disabled"
                self._warmup_ready = False
                self._warmup_in_progress = False
            return self.get_warmup_status()

        with self._warmup_lock:
            if self._warmup_in_progress and not force:
                return self.get_warmup_status()

        raw_cap = self.config.rag_cache_warmup_max_intents if max_intents is None else max(0, int(max_intents))
        eff_cap = min(raw_cap, self._context_cache.max_entries)
        raw_intents = extract_warmup_intents(user_twin_rules, recent_episodic, max_intents=eff_cap)
        intents = [
            replace(it, query=self._sanitize_diagnostic_preview(it.query, max_len=180))
            for it in raw_intents
        ]
        intents = [it for it in intents if len(it.query) >= 3]

        eff_scopes: list[str] = []
        if scopes:
            for s in scopes:
                ns = str(s or "").strip().lower()
                if ns and ns not in eff_scopes:
                    eff_scopes.append(ns)
        if not eff_scopes:
            eff_scopes = [str(scope or "workspace").strip().lower() or "workspace"]

        eff_top_k = max(1, int(top_k if top_k is not None else self.config.rag_cache_warmup_top_k))
        idx_ver, idx_embedder = self._resolve_indexer_cache_meta(indexer) if indexer is not None else (0, None)
        eff_embedder = embedder if embedder is not None else idx_embedder
        ws_str = str(workspace_path or "").strip() or None
        t0 = self._monotonic_clock()
        deadline = t0 + max(0.1, float(self.config.rag_cache_warmup_timeout_s))

        with self._warmup_lock:
            self._warmup_state = "warming"
            self._warmup_ready = False
            self._warmup_in_progress = True
            self._warmup_total_intents = len(intents) * len(eff_scopes)
            self._warmup_processed_intents = 0
            self._warmup_populated_count = 0
            self._warmup_skipped_count = 0
            self._warmup_failed_count = 0
            self._warmup_last_error = ""
            self._warmup_intents = tuple(it.query for it in intents)

        self._emit_warmup_event(bus, "brain.warmup.started", self.get_warmup_status())
        populated = 0
        try:
            for intent_obj in intents:
                for sc in eff_scopes:
                    if self._monotonic_clock() >= deadline:
                        break
                    if self._foreground_inflight > 0:
                        await asyncio.sleep(0)
                    if not force and self._context_cache.has_exact(
                        intent_obj.query,
                        scope=sc,
                        workspace_path=ws_str,
                        top_k=eff_top_k,
                        index_version=idx_ver,
                    ):
                        with self._warmup_lock:
                            self._warmup_skipped_count += 1
                            self._warmup_processed_intents += 1
                        continue

                    def _populate_one(_it: WarmupIntent = intent_obj, _sc: str = sc) -> bool:
                        if indexer is not None and hasattr(indexer, "search"):
                            raw_hits = indexer.search(
                                _it.query,
                                scope=_sc,
                                workspace_path=ws_str,
                                top_k=eff_top_k,
                            )
                            chunks = [dict(h) for h in raw_hits if isinstance(h, Mapping)] if raw_hits else []
                            if not chunks:
                                return False
                        elif callable(fallback_chunks_builder):
                            built = fallback_chunks_builder(_it.query) or ()
                            chunks = [dict(c) for c in built if isinstance(c, Mapping)]
                            if not chunks:
                                return False
                        else:
                            chunks = [
                                {
                                    "source_type": "memory",
                                    "origin": _it.source,
                                    "category": _it.category,
                                    "content": _it.query,
                                    "snippet": _it.query[:320],
                                    "score": round(_it.score, 4),
                                }
                            ]
                        return self._context_cache.put(
                            _it.query,
                            chunks,
                            scope=_sc,
                            workspace_path=ws_str,
                            top_k=eff_top_k,
                            index_version=idx_ver,
                            ttl_s=ttl_s,
                            embedder=eff_embedder,
                        )

                    try:
                        stored = await asyncio.to_thread(_populate_one)
                        if stored:
                            populated += 1
                            with self._warmup_lock:
                                self._warmup_populated_count += 1
                    except Exception as exc:
                        with self._warmup_lock:
                            self._warmup_failed_count += 1
                            self._warmup_last_error = self._sanitize_diagnostic_preview(str(exc), max_len=160)
                        logger.debug("Semantic cache warmup failed for intent %r", intent_obj.query, exc_info=True)
                    finally:
                        with self._warmup_lock:
                            self._warmup_processed_intents += 1
                if self._monotonic_clock() >= deadline:
                    break

            dur_ms = max(0, int((self._monotonic_clock() - t0) * 1000))
            with self._warmup_lock:
                self._warmup_duration_ms = dur_ms
                self._warmup_in_progress = False
                self._warmup_ready = True
                self._warmup_state = "ready"
                self.stats["rag_cache_warmup_runs"] = self.stats.get("rag_cache_warmup_runs", 0) + 1
                self.stats["rag_cache_warmup_entries"] = self.stats.get("rag_cache_warmup_entries", 0) + populated
            status_snap = self.get_warmup_status()
            self._emit_warmup_event(bus, "brain.warmup.completed", status_snap)
            return status_snap
        except asyncio.CancelledError:
            with self._warmup_lock:
                self._warmup_in_progress = False
                if not self._warmup_ready:
                    self._warmup_state = "idle"
            raise
        except Exception as exc:
            with self._warmup_lock:
                self._warmup_duration_ms = max(0, int((self._monotonic_clock() - t0) * 1000))
                self._warmup_in_progress = False
                self._warmup_ready = False
                self._warmup_state = "error"
                self._warmup_last_error = self._sanitize_diagnostic_preview(str(exc), max_len=160)
            logger.debug("Semantic cache warmup aborted", exc_info=True)
            return self.get_warmup_status()

    def schedule_warmup(self, *args: Any, **kwargs: Any) -> asyncio.Task[dict[str, Any]] | None:
        """Schedule a single one-shot background warmup task on the active event loop."""
        if self._warmup_task is not None and not self._warmup_task.done() and not kwargs.get("force"):
            return self._warmup_task
        task = asyncio.create_task(
            self.prefetch_warmup(*args, **kwargs),
            name="kiri_brain_semantic_cache_warmup",
        )
        self._warmup_task = task

        def _clear_task(t: asyncio.Task[Any]) -> None:
            if self._warmup_task is t:
                self._warmup_task = None

        task.add_done_callback(_clear_task)
        return task

    def _ensure_thread_history(
        self, thread_id: str = "default"
    ) -> tuple[deque[tuple[str, str]], deque[str], deque[str]]:
        tid = str(thread_id or "default").strip() or "default"
        if tid not in self._histories:
            self._histories[tid] = deque(maxlen=self._hist_maxlen)
        if tid not in self._subvocal_histories:
            self._subvocal_histories[tid] = deque(maxlen=self._hist_maxlen)
        if tid not in self._history_signatures_map:
            self._history_signatures_map[tid] = deque(maxlen=self._hist_maxlen)
        if tid not in self._tool_trajectories:
            self._tool_trajectories[tid] = deque(maxlen=6)
        if tid not in self._speaker_labels:
            self._speaker_labels[tid] = deque(maxlen=self._hist_maxlen)
        if tid not in self._turn_counts:
            self._turn_counts[tid] = 0
        if tid.startswith("pantheon_chamber_"):
            self.reset_shade_dialogue_rotation(tid.removeprefix("pantheon_chamber_"))
        return self._histories[tid], self._subvocal_histories[tid], self._history_signatures_map[tid]

    @property
    def _history(self) -> deque[tuple[str, str]]:
        return self._ensure_thread_history("default")[0]

    @_history.setter
    def _history(self, value: deque[tuple[str, str]]) -> None:
        self._histories["default"] = value

    @property
    def _subvocal_history(self) -> deque[str]:
        return self._ensure_thread_history("default")[1]

    @_subvocal_history.setter
    def _subvocal_history(self, value: deque[str]) -> None:
        self._subvocal_histories["default"] = value

    @property
    def _history_signatures(self) -> deque[str]:
        return self._ensure_thread_history("default")[2]

    @_history_signatures.setter
    def _history_signatures(self, value: deque[str]) -> None:
        self._history_signatures_map["default"] = value

    @property
    def _turn_count(self) -> int:
        return self._turn_counts.get("default", 0)

    @_turn_count.setter
    def _turn_count(self, value: int) -> None:
        self._turn_counts["default"] = int(value)

    def set_static_capability_manifest(self, manifest: str | None) -> None:
        clean = str(manifest or "").strip()
        if clean != self._capability_manifest:
            self._system_prompt_cache.clear()
        if clean:
            self._capability_manifest = clean
            self._system_prompt = f"{STATIC_SYSTEM_PROMPT}\n\n{clean}"
        else:
            self._capability_manifest = ""
            self._system_prompt = STATIC_SYSTEM_PROMPT

    def _resolve_system_prompt(
        self,
        *,
        profile_id: str,
        outfit: str,
        persona_sig: str,
        persona_settings: PersonaSettings,
    ) -> str:
        key = (profile_id, str(outfit or ""), persona_sig, self._capability_manifest)
        cached = self._system_prompt_cache.get(key)
        if cached is not None:
            self._system_prompt_cache.move_to_end(key)
            return cached
        composed = compose_dynamic_system_prompt(
            base_contract=STATIC_SYSTEM_PROMPT,
            personality=profile_id,
            outfit=outfit,
            settings=persona_settings,
            capability_manifest=self._capability_manifest,
        )
        if composed == STATIC_SYSTEM_PROMPT:
            composed = STATIC_SYSTEM_PROMPT
        self._system_prompt_cache[key] = composed
        if len(self._system_prompt_cache) > 64:
            self._system_prompt_cache.popitem(last=False)
        return composed

    def set_privacy_mode(self, enabled: bool) -> None:
        self._privacy_mode = bool(enabled)
        if not self._privacy_mode and self._ollama_proc is not None and self._ollama_inflight == 0:
            self._schedule_stop_managed_ollama()

    def set_thread_summary(self, thread_id: str, summary_md: str) -> None:
        tid = str(thread_id or "default").strip() or "default"
        clean = str(summary_md or "").strip()
        if clean:
            self._thread_summaries[tid] = clean
        else:
            self._thread_summaries.pop(tid, None)

    def get_thread_summary(self, thread_id: str = "default") -> str:
        tid = str(thread_id or "default").strip() or "default"
        return self._thread_summaries.get(tid, "")

    def _model_for_provider(
        self,
        provider: str,
        *,
        tier: str = "fast",
        persona_settings: Any = None,
        model_override: str | None = None,
    ) -> str:
        return resolve_provider_tier_model(
            provider,
            tier=tier,
            brain_config=self.config,
            persona_settings=persona_settings,
            model_override=model_override,
        )

    def _base_url_for_provider(self, provider: str) -> str:
        prov = str(provider or "").strip().lower()
        spec = PROVIDER_SPECS.get(prov)
        default_url = spec.default_base_url if spec is not None else self.config.deepseek_base_url
        if prov == "nvidia":
            return self.config.nvidia_base_url or default_url
        if prov == "gemini":
            return self.config.gemini_base_url or default_url
        if prov == "deepseek":
            return self.config.deepseek_base_url or default_url
        if prov == "openrouter":
            return self.config.openrouter_base_url or default_url
        if prov == "openai":
            return self.config.openai_base_url or default_url
        if prov == "anthropic":
            return self.config.anthropic_base_url or default_url
        if prov == "custom":
            return self.config.custom_base_url
        return default_url

    def _resolve_provider_api_keys(self, provider: str) -> list[str]:
        prov = str(provider or "").strip().lower()
        if prov == "nvidia":
            keys: list[str] = []
            k1 = os.environ.get(self.config.nvidia_api_key_env, "").strip() or self._nvidia_api_key
            if k1:
                keys.append(k1)
            k2 = (
                os.environ.get(self.config.nvidia_secondary_api_key_env, "").strip()
                if self.config.nvidia_secondary_api_key_env
                else ""
            ) or self._nvidia_secondary_api_key
            if k2 and k2 not in keys:
                keys.append(k2)
            extra_csv = os.environ.get("NVIDIA_API_KEYS", "").strip()
            if extra_csv:
                for part in extra_csv.split(","):
                    clean = part.strip()
                    if clean and clean not in keys:
                        keys.append(clean)
            return keys
        single = self._resolve_provider_api_key(prov)
        return [single] if single else []

    def _resolve_provider_api_key(self, provider: str) -> str:
        prov = str(provider or "").strip().lower()
        if prov == "nvidia":
            k1 = os.environ.get(self.config.nvidia_api_key_env, "").strip() or self._nvidia_api_key
            if k1:
                return k1
            k2 = (
                os.environ.get(self.config.nvidia_secondary_api_key_env, "").strip()
                if self.config.nvidia_secondary_api_key_env
                else ""
            ) or self._nvidia_secondary_api_key
            if k2:
                return k2
            extra_csv = os.environ.get("NVIDIA_API_KEYS", "").strip()
            if extra_csv:
                for part in extra_csv.split(","):
                    if part.strip():
                        return part.strip()
            return ""
        if prov == "gemini":
            return os.environ.get(self.config.gemini_api_key_env, "").strip() or self._gemini_api_key
        if prov == "deepseek":
            return os.environ.get(self.config.api_key_env, "").strip() or self._api_key
        if prov == "openrouter":
            return os.environ.get(self.config.openrouter_api_key_env, "").strip()
        if prov == "openai":
            return os.environ.get(self.config.openai_api_key_env, "").strip()
        if prov == "anthropic":
            return os.environ.get(self.config.anthropic_api_key_env, "").strip()
        if prov == "custom":
            return os.environ.get(self.config.custom_api_key_env, "").strip() or ("custom-local" if self.config.custom_base_url else "")
        return ""

    def _resolve_api_key(self) -> str:
        for prov in (self.config.primary_provider, self.config.backup_provider, *_CLOUD_PROVIDERS):
            if not prov:
                continue
            key = self._resolve_provider_api_key(prov)
            if key:
                return key
        return ""

    def resolve_critical_provider(self) -> str:
        """Return configured critical_provider (e.g., 'deepseek') only when its API key is live."""
        crit = str(getattr(self.config, "critical_provider", "") or "").strip().lower()
        if crit and crit in _CLOUD_PROVIDERS and self._resolve_provider_api_key(crit):
            return crit
        return ""

    def list_available_models(self) -> list[dict[str, Any]]:
        return list_provider_catalog(self.config)

    def _cooldown_slot_id(self, provider: str, api_key: str = "") -> str:
        prov = str(provider or "").strip().lower()
        if prov == "nvidia" and api_key:
            nv_keys = self._resolve_provider_api_keys("nvidia")
            if len(nv_keys) >= 2 and api_key in nv_keys:
                return f"nvidia#{nv_keys.index(api_key)}"
        return prov

    def _order_nvidia_keys_for_lane(self, nv_keys: list[str], key_lane: str | None = None) -> list[str]:
        if len(nv_keys) <= 1:
            return nv_keys
        lane = str(key_lane or "").strip().lower()
        n = len(nv_keys)
        if lane in ("steward", "subconscious"):
            if n >= 2 and self._foreground_inflight > 0:
                self.stats["steward_foreground_yields"] += 1
                return [nv_keys[1]]
            offset = 1 % n
        elif lane == "pantheon":
            offset = 1 % n
        elif lane.startswith("stripe_"):
            try:
                offset = int(lane.split("_", 1)[1]) % n
            except (TypeError, ValueError):
                offset = 0
        elif lane == "auto":
            offset = self._nvidia_rr_counter % n
            self._nvidia_rr_counter += 1
        else:
            offset = 0
        return nv_keys[offset:] + nv_keys[:offset]

    def _ordered_cloud_providers(
        self,
        *,
        count_cooldown_skip: bool = False,
        provider_override: str | None = None,
        key_lane: str | None = None,
    ) -> list[tuple[str, str]]:
        """Chain ALL configured keyed cloud providers (and multi-key NVIDIA lanes) with per-slot circuit-breaker cooldowns."""
        configured: list[tuple[str, str]] = []
        seen: set[str] = set()
        order: list[str] = []
        if provider_override and str(provider_override).strip().lower() in _CLOUD_PROVIDERS:
            order.append(str(provider_override).strip().lower())
        order.extend([self.config.primary_provider, self.config.backup_provider, *_CLOUD_PROVIDERS])
        for prov in order:
            p = str(prov or "").strip().lower()
            if p not in _CLOUD_PROVIDERS or p in seen:
                continue
            seen.add(p)
            if p == "custom" and not self.config.custom_base_url:
                continue
            if p == "nvidia":
                nv_keys = self._order_nvidia_keys_for_lane(self._resolve_provider_api_keys("nvidia"), key_lane)
                for k in nv_keys:
                    configured.append(("nvidia", k))
                continue
            key = self._resolve_provider_api_key(p)
            if key:
                configured.append((p, key))
        if len(configured) <= 1:
            return configured

        now = self._monotonic_clock()
        healthy: list[tuple[str, str]] = []
        cooled: list[tuple[float, str, str]] = []
        for prov, key in configured:
            slot_id = self._cooldown_slot_id(prov, key)
            until = self._provider_cooldown_until.get(slot_id, 0.0)
            if until > now:
                cooled.append((until, prov, key))
            else:
                if until:
                    self._provider_cooldown_until.pop(slot_id, None)
                healthy.append((prov, key))
        if healthy:
            if count_cooldown_skip and any(p == "gemini" for _, p, _ in cooled):
                self.stats["gemini_cooldown_skips"] += 1
            return healthy
        cooled.sort(key=lambda item: item[0])
        return [(p, k) for _, p, k in cooled]

    def _mark_provider_success(self, provider: str, *, api_key: str = "") -> None:
        slot_id = self._cooldown_slot_id(provider, api_key)
        self._provider_cooldown_until.pop(slot_id, None)
        if slot_id != provider:
            self._provider_cooldown_until.pop(provider, None)

    def _mark_provider_failure(self, provider: str, exc: Exception, *, api_key: str = "") -> None:
        """Per-slot / all-provider circuit breaker: temporarily cool down any failing endpoint or key slot when alternatives exist."""
        cooldown_s = 0.0
        is_multi_nv = str(provider or "").strip().lower() == "nvidia" and len(self._resolve_provider_api_keys("nvidia")) >= 2
        base_cd = (
            float(self.config.nvidia_key_cooldown_s or 15.0)
            if is_multi_nv
            else float(self.config.provider_cooldown_s or self.config.gemini_cooldown_s or 45.0)
        )
        hard_cd = float(self.config.provider_hard_cooldown_s or self.config.gemini_hard_cooldown_s or 300.0)
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code if exc.response is not None else 0
            if code in (401, 402, 403):
                cooldown_s = hard_cd
            elif code in (429, 529) or 500 <= code <= 599:
                cooldown_s = base_cd
        elif isinstance(exc, (httpx.TimeoutException, TimeoutError, httpx.RequestError)):
            cooldown_s = base_cd
        if cooldown_s > 0.0:
            slot_id = self._cooldown_slot_id(provider, api_key)
            self._provider_cooldown_until[slot_id] = self._monotonic_clock() + cooldown_s

    def _scrub_secret(self, text: str) -> str:
        scrubbed = str(text)
        keys_to_scrub: set[str] = set()
        for prov in _CLOUD_PROVIDERS:
            for key in self._resolve_provider_api_keys(prov):
                if key and key != "custom-local":
                    keys_to_scrub.add(key)
        for cached_key in (
            self._api_key,
            self._gemini_api_key,
            self._nvidia_api_key,
            self._nvidia_secondary_api_key,
        ):
            if cached_key and cached_key != "custom-local":
                keys_to_scrub.add(cached_key)
        for key in sorted(keys_to_scrub, key=len, reverse=True):
            scrubbed = scrubbed.replace(key, "***")
            encoded = urllib.parse.quote(key, safe="")
            if encoded and encoded != key:
                scrubbed = scrubbed.replace(encoded, "***")
        scrubbed = _BEARER_RE.sub(r"\1***", scrubbed)
        scrubbed = _HEADER_OR_QUERY_SECRET_RE.sub(r"\1***", scrubbed)
        return _DIAG_SECRET_RE.sub("***", scrubbed)

    def _next_rag_trace_id(self, thread_id: str) -> str:
        self._rag_trace_seq += 1
        clean_tid = re.sub(r"[^A-Za-z0-9_-]", "_", str(thread_id or "default"))[:32] or "default"
        return f"rag_{clean_tid}_{self._rag_trace_seq}"

    def _emit_rag_trace(
        self,
        *,
        event_type: str,
        payload: Mapping[str, Any],
        tool_ctx: ToolContext | None,
        on_rag_trace: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        evt_payload = dict(payload)
        evt_payload["stage"] = event_type
        evt_payload["ts"] = float(payload.get("ts") or time.time())
        if "query" in evt_payload and evt_payload["query"] is not None:
            evt_payload["query"] = self._scrub_secret(str(evt_payload["query"]))
        if "error" in evt_payload and evt_payload["error"] is not None:
            evt_payload["error"] = self._scrub_secret(str(evt_payload["error"]))
        for list_key in ("chunks", "citations"):
            raw_list = evt_payload.get(list_key)
            if isinstance(raw_list, list):
                cleaned_list: list[dict[str, Any]] = []
                for item in raw_list:
                    if not isinstance(item, Mapping):
                        continue
                    c_item = dict(item)
                    if "snippet" in c_item and c_item["snippet"] is not None:
                        c_item["snippet"] = self._scrub_secret(str(c_item["snippet"]))
                    cleaned_list.append(c_item)
                evt_payload[list_key] = cleaned_list
        if callable(on_rag_trace):
            try:
                on_rag_trace(dict(evt_payload))
            except Exception:
                pass
        bus = None
        if tool_ctx is not None:
            bus = getattr(tool_ctx, "bus", None)
            if bus is None:
                bus = getattr(getattr(tool_ctx, "state", None), "bus", None)
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                from core.bus import Event, Priority

                bus.emit_nowait(
                    Event(
                        topic=f"self_rag.{event_type}",
                        payload=evt_payload,
                        source="brain",
                        priority=Priority.LOW,
                    )
                )
            except Exception:
                pass

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=self._transport)
        return self._client

    def _get_ollama_client(self) -> httpx.AsyncClient:
        if self._transport is not None:
            return self._get_client()
        if _is_loopback_url(self.config.ollama_base_url):
            if self._ollama_client is None or self._ollama_client.is_closed:
                self._ollama_client = httpx.AsyncClient(trust_env=False)
            return self._ollama_client
        return self._get_client()

    def _cancel_ollama_idle_timer(self) -> None:
        if self._ollama_idle_timer is not None:
            self._ollama_idle_timer.cancel()
            self._ollama_idle_timer = None

    def _stop_managed_ollama_sync(self) -> None:
        self._cancel_ollama_idle_timer()
        proc = self._ollama_proc
        self._ollama_proc = None
        if proc is None:
            return
        _terminate_process_tree(proc)
        self.stats["ollama_auto_stops"] += 1

    def _schedule_stop_managed_ollama(self) -> None:
        self._cancel_ollama_idle_timer()
        if self._ollama_proc is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._stop_managed_ollama_sync()
            return
        task = loop.create_task(asyncio.to_thread(self._stop_managed_ollama_sync), name="brain:ollama_stop")
        self._ollama_stop_tasks.add(task)
        task.add_done_callback(self._ollama_stop_tasks.discard)

    def _on_ollama_idle_timeout(self) -> None:
        self._ollama_idle_timer = None
        if self._ollama_inflight == 0 and self._ollama_proc is not None:
            self._schedule_stop_managed_ollama()

    def _arm_ollama_idle_shutdown(self) -> None:
        self._cancel_ollama_idle_timer()
        if self._ollama_proc is None or self._ollama_inflight > 0 or self.config.ollama_idle_shutdown_s <= 0.0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._ollama_idle_timer = loop.call_later(self.config.ollama_idle_shutdown_s, self._on_ollama_idle_timeout)

    async def _is_ollama_reachable(self, client: httpx.AsyncClient, *, timeout_s: float = 1.0) -> bool:
        try:
            resp = await client.get(f"{self.config.ollama_base_url.rstrip('/')}/api/tags", timeout=timeout_s)
            return resp.status_code == 200
        except Exception:
            return False

    async def _ensure_ollama_running(self, client: httpx.AsyncClient) -> None:
        self._cancel_ollama_idle_timer()
        if not self.config.ollama_auto_manage or not _is_loopback_url(self.config.ollama_base_url):
            return
        if self._transport is not None and self._ollama_launcher is None:
            return
        if self._ollama_proc_lock is None:
            self._ollama_proc_lock = asyncio.Lock()
        async with self._ollama_proc_lock:
            if await self._is_ollama_reachable(client, timeout_s=1.0):
                return
            if self._ollama_proc is not None:
                try:
                    if self._ollama_proc.poll() is not None:
                        self._ollama_proc = None
                except Exception:
                    self._ollama_proc = None
            if self._ollama_proc is None:
                exe_path = self._ollama_binary_finder(self.config.ollama_binary)
                if not exe_path:
                    raise FileNotFoundError("Ollama executable not found")
                self._ollama_proc = (self._ollama_launcher or _launch_ollama_serve)(exe_path)
                self.stats["ollama_auto_starts"] += 1
            deadline = time.monotonic() + max(1.0, self.config.ollama_startup_timeout_s)
            while time.monotonic() < deadline:
                if await self._is_ollama_reachable(client, timeout_s=1.0):
                    return
                if self._ollama_proc is not None:
                    try:
                        rc = self._ollama_proc.poll()
                    except Exception:
                        rc = None
                    if rc is not None:
                        self._ollama_proc = None
                        raise RuntimeError(f"Ollama server exited during startup (code {rc})")
                await asyncio.sleep(0.25)
            self._stop_managed_ollama_sync()
            raise TimeoutError("Timed out starting local Ollama server")

    async def close(self) -> None:
        self._cancel_ollama_idle_timer()
        if self._warmup_task is not None and not self._warmup_task.done():
            wtask = self._warmup_task
            wtask.cancel()
            await asyncio.gather(wtask, return_exceptions=True)
            self._warmup_task = None
        if self._compaction_tasks:
            tasks = list(self._compaction_tasks)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._compaction_tasks.clear()
        if self._ollama_stop_tasks:
            await asyncio.gather(*list(self._ollama_stop_tasks), return_exceptions=True)
            self._ollama_stop_tasks.clear()
        if self._ollama_proc is not None:
            await asyncio.to_thread(self._stop_managed_ollama_sync)
        if self._ollama_client is not None:
            await self._ollama_client.aclose()
            self._ollama_client = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _append_history_pair(
        self,
        user_msg: str,
        bubble: str,
        subvocal: str = "",
        *,
        thread_id: str = "default",
        tool_trajectory: Sequence[Mapping[str, Any]] | None = None,
        speaker_label: str = "",
    ) -> None:
        tid = str(thread_id or "default").strip() or "default"
        hist_q, sub_q, sig_q = self._ensure_thread_history(tid)
        spk_q = self._speaker_labels[tid]
        while len(sub_q) < len(hist_q):
            sub_q.append("")
        while len(sub_q) > len(hist_q):
            sub_q.popleft()
        while len(sig_q) > len(hist_q):
            sig_q.popleft()
        while len(spk_q) < len(hist_q):
            spk_q.append("Kiri")
        while len(spk_q) > len(hist_q):
            spk_q.popleft()
        hist_q.append((str(user_msg), str(bubble)))
        sub_q.append(" ".join(_UNPROMPTED_CTRL_RE.sub(" ", str(subvocal or "")).split()).strip()[:320])
        sig_q.append(self._last_persona_signature)
        spk_q.append(str(speaker_label or "Kiri").strip() or "Kiri")
        traj_q = self._tool_trajectories[tid]
        if tool_trajectory:
            traj_q.append([dict(m) for m in tool_trajectory])
        else:
            traj_q.append([])

    def clear_history(self, thread_id: str = "default") -> None:
        tid = str(thread_id or "default").strip() or "default"
        hist_q, sub_q, sig_q = self._ensure_thread_history(tid)
        hist_q.clear()
        sub_q.clear()
        sig_q.clear()
        self._speaker_labels[tid].clear()
        self._tool_trajectories[tid].clear()
        self._thread_summaries.pop(tid, None)
        self._turn_counts[tid] = 0
        if tid.startswith("pantheon_chamber_"):
            self.reset_shade_dialogue_rotation(tid.removeprefix("pantheon_chamber_"))

    def ensure_thread_rehydrated(
        self,
        memory: Any,
        thread_id: str = "default",
        *,
        limit: int = 40,
    ) -> int:
        """Lazily rehydrate a thread's rolling history & `summary_md` from `MemoryStore` if not yet loaded."""
        tid = str(thread_id or "default").strip() or "default"
        hist_q, _, _ = self._ensure_thread_history(tid)
        if hist_q or memory is None:
            return len(hist_q)
        if hasattr(memory, "get_thread_summary"):
            try:
                s = str(memory.get_thread_summary(tid) or "").strip()
                if s:
                    self._thread_summaries[tid] = s
            except Exception:
                pass
        rows: list[Mapping[str, Any]] = []
        if hasattr(memory, "list_thread_messages"):
            try:
                rows = list(memory.list_thread_messages(tid, limit=limit))
            except Exception:
                rows = []
        elif tid == "default" and hasattr(memory, "get_recent_chat_turns"):
            try:
                rows = list(memory.get_recent_chat_turns(limit=limit))
            except Exception:
                rows = []
        return self.rehydrate_history(rows, thread_id=tid) if rows else 0

    @staticmethod
    def _format_relative_age(age_seconds: float) -> str:
        secs = max(0.0, float(age_seconds))
        if secs < 3600.0:
            return f"{max(1, int(secs // 60.0))}m ago"
        if secs < 86400.0:
            return f"{max(1, int(secs // 3600.0))}h ago"
        return f"{max(1, int(secs // 86400.0))}d ago"

    @staticmethod
    def _parse_turn_utc(raw_ts: Any) -> datetime | None:
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
            try:
                return datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        text = str(raw_ts or "").strip()
        if not text:
            return None
        try:
            norm = text[:-1] + "+00:00" if text.endswith("Z") else text
            parsed = datetime.fromisoformat(norm)
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except ValueError:
            return None

    def rehydrate_history(
        self,
        turns: Sequence[Mapping[str, Any]],
        *,
        thread_id: str = "default",
        now_dt: datetime | None = None,
        age_annotate_minutes: float = 15.0,
    ) -> int:
        """Populate rolling history for `thread_id` (preserving all assistant replies and tool summaries)."""
        tid = str(thread_id or "default").strip() or "default"
        self.clear_history(tid)
        if not turns:
            return 0
        ref_raw = now_dt or self._now_dt_provider()
        ref_utc = ref_raw.replace(tzinfo=timezone.utc) if ref_raw.tzinfo is None else ref_raw.astimezone(timezone.utc)
        min_age_s = max(0.0, float(age_annotate_minutes)) * 60.0
        pending_user: str | None = None
        pairs: list[tuple[str, str, str, list[dict[str, Any]], str]] = []
        for row in turns:
            if not isinstance(row, Mapping):
                continue
            role = str(row.get("role", "")).strip().lower()
            content = str(row.get("content", "")).strip()
            if not content:
                continue
            if role == "user":
                turn_dt = self._parse_turn_utc(row.get("created_at"))
                if turn_dt is not None and min_age_s > 0.0:
                    age_s = (ref_utc - turn_dt).total_seconds()
                    if age_s > min_age_s:
                        content = f"[{self._format_relative_age(age_s)}] {content}"
                pending_user = content
            elif role == "assistant" and pending_user is not None:
                traces = row.get("tool_traces")
                traj: list[dict[str, Any]] = []
                if isinstance(traces, list) and traces:
                    summary_lines = [
                        f"- {t.get('tool_name', 'tool')} ({t.get('status', 'ok')}): {str(t.get('summary') or '')[:140]}"
                        for t in traces[-8:]
                        if isinstance(t, Mapping)
                    ]
                    if summary_lines:
                        traj = [{"role": "assistant", "content": "[Prior turn tools]\n" + "\n".join(summary_lines)}]
                sm = row.get("shade_meta")
                if isinstance(sm, Mapping) and str(sm.get("name") or "").strip():
                    s_name = str(sm.get("name") or "").strip()
                    s_title = str(sm.get("title") or "").strip()
                    spk = f"{s_name} ({s_title})" if s_title else s_name
                else:
                    spk = "Kiri"
                pairs.append((pending_user, content, str(row.get("subvocal", "") or "")[:320], traj, spk))
                pending_user = None
        for u_msg, a_msg, s_msg, traj, spk in pairs:
            self._append_history_pair(u_msg, a_msg, s_msg, thread_id=tid, tool_trajectory=traj, speaker_label=spk)
        return len(self._ensure_thread_history(tid)[0])

    def replace_last_assistant_reply(
        self,
        bubble: str,
        *,
        subvocal: str | None = None,
        thread_id: str = "default",
    ) -> None:
        clean = str(bubble).strip()
        hist_q, sub_q, _ = self._ensure_thread_history(thread_id)
        if clean and hist_q:
            prev_user, _ = hist_q[-1]
            hist_q[-1] = (prev_user, clean)
            while len(sub_q) < len(hist_q):
                sub_q.append("")
            if subvocal is not None and sub_q:
                sub_q[-1] = " ".join(_UNPROMPTED_CTRL_RE.sub(" ", str(subvocal)).split()).strip()[:320]

    def _current_date_str(self) -> str:
        return self._now_dt_provider().strftime("%Y-%m-%d")

    def autonomous_quips_used_today(self, *, memory: Any | None = None) -> int:
        today = self._current_date_str()
        if self._autonomous_budget_date != today:
            self._autonomous_budget_date = today
            self._autonomous_quips_used = 0
        used = self._autonomous_quips_used
        if memory is not None:
            try:
                if memory.get_meta("autonomous_quips_date") == today:
                    used = max(used, max(0, int(memory.get_meta("autonomous_quips_used", "0") or 0)))
                    self._autonomous_quips_used = used
            except Exception:
                pass
        return used

    def autonomous_quips_remaining(self, *, memory: Any | None = None) -> int:
        raw_cap = int(self.config.max_autonomous_quips_per_day)
        if raw_cap < 0:
            return -1
        return max(0, raw_cap - self.autonomous_quips_used_today(memory=memory) - self._autonomous_inflight)

    def can_attempt_autonomous_quip(
        self,
        *,
        state_privacy_mode: bool = False,
        memory: Any | None = None,
    ) -> tuple[bool, str]:
        if not self.config.enabled:
            return False, "disabled"
        if self._privacy_mode or bool(state_privacy_mode):
            return False, "privacy_mode"
        if not self._resolve_api_key():
            return False, "no_api_key"
        if self.autonomous_quips_remaining(memory=memory) == 0:
            return False, "budget_exhausted"
        return True, "ok"

    def _maybe_schedule_context_compaction(self, thread_id: str, memory: Any = None) -> None:
        """Asynchronously compact older turns into a dense working-memory anchor when history grows large."""
        tid = str(thread_id or "default").strip() or "default"
        if tid in self._compacting_threads or self._privacy_mode:
            return
        hist_q = self._histories.get(tid)
        if not hist_q or len(hist_q) < 16:
            return
        total_chars = sum(len(u) + len(a) for u, a in hist_q)
        if total_chars < _COMPACT_TRIGGER_CHARS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._compacting_threads.add(tid)

        async def _compact() -> None:
            try:
                cur_q = self._histories.get(tid)
                if not cur_q or len(cur_q) < 12:
                    return
                keep_tail = 8
                items = list(cur_q)
                old_slice = items[:-keep_tail]
                if not old_slice:
                    return
                prior_summary = self._thread_summaries.get(tid, "")
                transcript = "\n".join(
                    f"User: {u[:600]}\nKiri: {a[:800]}"
                    for u, a in old_slice[-24:]
                )
                prompt_msgs = [
                    {
                        "role": "system",
                        "content": (
                            "Summarize the older conversation into a concise, high-density working-memory anchor in Markdown "
                            "(key decisions, exact file paths, active bugs, preferences, and open tasks). No fluff."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Prior summary:\n{prior_summary or '(none)'}\n\nOlder turns:\n{transcript}",
                    },
                ]
                _, _, summary_txt, _, _, _, _, _ = await self._call_cloud_full(
                    prompt_msgs,
                    mode="banter",
                    model_tier="fast",
                    timeout_override_s=20.0,
                    allow_json_mode=False,
                )
                clean_sum = str(summary_txt or "").strip()
                if clean_sum:
                    self._thread_summaries[tid] = clean_sum
                    self.stats["context_compactions"] += 1
                    if memory is not None and hasattr(memory, "set_thread_summary"):
                        try:
                            await asyncio.to_thread(memory.set_thread_summary, tid, clean_sum)
                        except Exception:
                            pass
            except Exception:
                logger.debug("Context compaction skipped for %s", tid, exc_info=True)
            finally:
                self._compacting_threads.discard(tid)

        ctask = loop.create_task(_compact(), name=f"brain:compact:{tid}")
        self._compaction_tasks.add(ctask)
        ctask.add_done_callback(self._compaction_tasks.discard)

    def attach_pantheon_sources(
        self, *, hp: Any = None, conclave: Any = None, parliament: Any = None, autonomy: Any = None
    ) -> None:
        """Attach optional HeavenlyPrinciples/conclave/parliament/autonomy engines for cross-conclave Shade memory."""
        if hp is not None:
            self._pantheon_hp = hp
            conclave = conclave if conclave is not None else getattr(hp, "_conclave", None)
            parliament = parliament if parliament is not None else getattr(hp, "_parliament", None)
            autonomy = autonomy if autonomy is not None else getattr(hp, "_autonomy_engine", None)
        if conclave is not None:
            self._pantheon_conclave = conclave
        if parliament is not None:
            self._pantheon_parliament = parliament
        if autonomy is not None:
            self._pantheon_autonomy = autonomy

    def record_conclave_memory(self, meeting: Mapping[str, Any]) -> None:
        """Cache a conclave meeting snapshot for cross-conclave Shade & Throne prompt recall."""
        if not isinstance(meeting, Mapping):
            return
        copy_mtg = dict(meeting)
        cid = str(copy_mtg.get("id") or copy_mtg.get("conclave_id") or "").strip()
        if cid:
            kept = [m for m in self._conclave_memory_cache if str(m.get("id") or m.get("conclave_id") or "").strip() != cid]
            self._conclave_memory_cache.clear()
            self._conclave_memory_cache.extend(kept)
        self._conclave_memory_cache.append(copy_mtg)

    def reset_shade_dialogue_rotation(self, shade_id: str | None = None) -> None:
        """Reset archetype template rotation counter for one entity or all entities."""
        self._shade_dialogue_rotator.reset(shade_id)

    def _resolve_pantheon_sources(self, tool_ctx: Any = None) -> tuple[Any, Any, Any, Any]:
        st = getattr(tool_ctx, "state", None) if tool_ctx is not None else None
        hp = getattr(st, "heavenly_principles", None) if st is not None else None
        conclave = (getattr(st, "shade_conclave", None) if st is not None else None) or (getattr(hp, "_conclave", None) if hp is not None else None)
        parliament = (getattr(st, "celestia_parliament", None) if st is not None else None) or (getattr(hp, "_parliament", None) if hp is not None else None)
        autonomy = (getattr(st, "celestia_autonomy", None) if st is not None else None) or (getattr(hp, "_autonomy_engine", None) if hp is not None else None)
        if hp is not None and hasattr(hp, "get_shade") and hasattr(hp, "resolve_shade_alias"):
            self._pantheon_hp = hp
        if conclave is not None:
            self._pantheon_conclave = conclave
        if parliament is not None:
            self._pantheon_parliament = parliament
        if autonomy is not None:
            self._pantheon_autonomy = autonomy
        return (hp or self._pantheon_hp, conclave or self._pantheon_conclave, parliament or self._pantheon_parliament, autonomy or self._pantheon_autonomy)

    @staticmethod
    def _meeting_matches_entity(canon: str, meeting: Mapping[str, Any]) -> bool:
        if canon == "heavenly_principles":
            return True
        parts: set[str] = {c for k in ("caller_id",) if (c := normalize_shade_entity_id(meeting.get(k) or ""))}
        for lk in ("invitee_ids", "attendees", "participants"):
            if isinstance(meeting.get(lk), Sequence) and not isinstance(meeting.get(lk), (str, bytes)):
                parts.update(c for it in meeting[lk] if (c := normalize_shade_entity_id(it)))
        if isinstance(meeting.get("rsvps"), Mapping):
            parts.update(c for rk in meeting["rsvps"] if (c := normalize_shade_entity_id(rk)))
        if isinstance(meeting.get("transcript"), Sequence) and not isinstance(meeting.get("transcript"), (str, bytes)):
            parts.update(c for tr in meeting["transcript"] if isinstance(tr, Mapping) and (c := normalize_shade_entity_id(tr.get("speaker_id") or "")))
        if isinstance(meeting.get("bond_deltas"), Sequence) and not isinstance(meeting.get("bond_deltas"), (str, bytes)):
            parts.update(c for bd in meeting["bond_deltas"] if isinstance(bd, Mapping) for bk in ("from_id", "from", "to_id", "to") if (c := normalize_shade_entity_id(bd.get(bk) or "")))
        return True if not parts else canon in parts

    def _load_live_shade_memory_payload(
        self, entity_id: str, *, hp: Any = None, conclave: Any = None, parliament: Any = None,
        autonomy: Any = None, need_meetings: bool = True, need_dossier: bool = True, limit: int = 6,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        canon = normalize_shade_entity_id(entity_id)
        if not canon:
            return [], None
        meetings: list[dict[str, Any]] = []
        if need_meetings:
            pool: list[Mapping[str, Any]] = list(self._conclave_memory_cache)
            if conclave is not None and hasattr(conclave, "query_meetings"):
                try:
                    q_kw: dict[str, Any] = {"limit": max(1, int(limit))}
                    if canon != "heavenly_principles":
                        q_kw["shade_id"] = canon
                    q_res = conclave.query_meetings(**q_kw)
                    if isinstance(q_res, Mapping):
                        pool.extend(m for m in (q_res.get("meetings") or ()) if isinstance(m, Mapping))
                except Exception:
                    logger.debug("Shade conclave query failed for %s", canon, exc_info=True)
            meetings = [m for m in _dedupe_conclave_records(pool) if self._meeting_matches_entity(canon, m)][: max(1, int(limit))]
        dossier: dict[str, Any] | None = None
        if need_dossier and hp is not None:
            if canon in _CORE_SHADE_ENTITY_IDS:
                try:
                    from core.shade_dossier import build_shade_dossier
                    built = build_shade_dossier(canon, hp=hp, parliament=parliament, conclave=conclave, autonomy=autonomy, limit_interactions=max(4, int(limit)))
                    if isinstance(built, Mapping):
                        dossier = dict(built)
                except Exception:
                    logger.debug("Shade dossier load failed for %s", canon, exc_info=True)
            elif canon == "heavenly_principles":
                try:
                    p_shades = [
                        {"id": sid, "name": str(sh.get("name") or _shade_display_label(sid)), "status": str(sh.get("status") or "active"), "loyalty": sh.get("loyalty", 100), "resentment": sh.get("resentment", 0), "pride": sh.get("pride", 0), "bonds": dict(sh.get("bonds") or {}), "stripped_authorities": dict(sh.get("stripped_authorities") or {})}
                        for sid in ("reason", "space", "time", "life", "death", "economy")
                        if isinstance((sh := hp.get_shade(sid)), Mapping)
                    ]
                    sov_crown: dict[str, Any] = {}
                    if parliament is not None and hasattr(parliament, "get_crown_status"):
                        try:
                            cs = parliament.get_crown_status()
                            if isinstance(cs, Mapping):
                                sov_crown = dict(cs)
                        except Exception:
                            logger.debug("Sovereign crown status unavailable", exc_info=True)
                    counterplay: dict[str, Any] = {}
                    if parliament is not None and hasattr(parliament, "plan_machiavellian_counterplay"):
                        try:
                            cp = parliament.plan_machiavellian_counterplay()
                            if isinstance(cp, Mapping):
                                counterplay = dict(cp)
                        except Exception:
                            logger.debug("Sovereign counterplay plan unavailable", exc_info=True)
                    dossier = {"shade_id": "heavenly_principles", "name": "The Heavenly Principles", "faction": {"archetype": SHADE_DEFAULT_ARCHETYPES["heavenly_principles"]}, "pantheon_shades": p_shades, "sovereign_crown": sov_crown, "counterplay": counterplay}
                except Exception:
                    logger.debug("Sovereign dossier snapshot failed", exc_info=True)
        return meetings, dossier

    def _hydrate_shade_memory_context(self, ctx: BrainContext, *, tool_ctx: Any = None) -> BrainContext:
        active_ent = str(getattr(ctx, "active_shade_id", "") or "").strip()
        if not active_ent or getattr(ctx, "shade_memory_enabled", None) is False:
            return ctx
        hp, conclave, parliament, autonomy = self._resolve_pantheon_sources(tool_ctx)
        if not (hp or conclave or parliament or autonomy or self._conclave_memory_cache):
            return ctx
        need_dos = getattr(ctx, "shade_dossier", None) is None
        live_mtgs, live_dos = self._load_live_shade_memory_payload(active_ent, hp=hp, conclave=conclave, parliament=parliament, autonomy=autonomy, need_meetings=True, need_dossier=need_dos)
        merged = _dedupe_conclave_records([*(getattr(ctx, "shade_conclave_history", ()) or ()), *live_mtgs])
        updates: dict[str, Any] = {}
        if merged:
            updates["shade_conclave_history"] = tuple(merged)
        if live_dos is not None and need_dos:
            updates["shade_dossier"] = live_dos
        return replace(ctx, **updates) if updates else ctx

    def build_messages(
        self,
        user_text: str,
        *,
        context: BrainContext | None = None,
        mode: str = "banter",
        image_b64: str | None = None,
        include_reanchor: bool = False,
        include_history: bool = True,
    ) -> list[dict[str, Any]]:
        """Assemble KV-cache-friendly messages with Turn-0 attachment inlining, skill injection, and tool trajectories."""
        del include_reanchor
        ctx = context or BrainContext()
        default_local_str, default_utc_str = _format_local_and_utc(self._now_dt_provider())
        time_str = _sanitize_single_line_untrusted(ctx.local_time_str, max_len=96) or default_local_str
        safe_proc = _sanitize_single_line_untrusted(ctx.active_window_process, max_len=64)
        safe_title = _sanitize_single_line_untrusted(ctx.active_window_title, max_len=160)
        window_line = f"{safe_proc or 'unknown'} | {safe_title or '(untitled)'}" if (safe_proc or safe_title) else "none"

        p_settings = (
            ctx.persona_settings
            if isinstance(ctx.persona_settings, PersonaSettings)
            else (PersonaSettings.from_mapping(ctx.persona_settings) if isinstance(ctx.persona_settings, Mapping) else PersonaSettings())
        )
        profile = get_personality_profile(ctx.personality, custom_personalities=p_settings.custom_personalities)
        cur_sig = compute_persona_signature(profile.id, ctx.active_outfit, p_settings)
        self._last_persona_signature = cur_sig
        privacy = bool(ctx.privacy_mode or self._privacy_mode)
        eff_tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
        sys_override = str(getattr(ctx, "system_prompt_override", "") or "").strip()
        active_ent = str(getattr(ctx, "active_shade_id", "") or "").strip()
        isolated = bool(getattr(ctx, "isolate_from_kiri_persona", False) or active_ent or sys_override)
        cur_speaker = str(getattr(ctx, "speaker_label", "") or "").strip() or (active_ent if isolated else "Kiri")

        lines = [
            "[DYNAMIC CONTEXT]",
            f"local_time: {time_str} (utc: {default_utc_str})",
            f"active_window: {window_line}",
            f"trust_mode: {normalize_trust_mode(ctx.trust_mode)}",
        ]
        if not isolated and ctx.snark_locked:
            lines.append("snark_locked: true (0% snark, warm and steady)")
        if privacy:
            lines.append("privacy_mode: true")
        if not isolated and ctx.contract_goal:
            kws = [_sanitize_single_line_untrusted(k, max_len=64) for k in ctx.contract_keywords if str(k).strip()]
            kws = [k for k in kws if k]
            safe_goal = _sanitize_single_line_untrusted(ctx.contract_goal, max_len=240)
            if safe_goal:
                lines.append(f"focus_contract: {safe_goal}" + (f" ({', '.join(kws)})" if kws else ""))
        if ctx.workspace_path:
            safe_ws_path = _sanitize_single_line_untrusted(ctx.workspace_path, max_len=260)
            if safe_ws_path:
                lines.append(f"active_workspace_path: {safe_ws_path}")
        if ctx.workspace_hint:
            safe_ws_hint = _sanitize_single_line_untrusted(ctx.workspace_hint, max_len=120)
            if safe_ws_hint:
                lines.append(f"active_workspace: {safe_ws_hint}")
        if not isolated and ctx.work_signal:
            lines.append(ctx.work_signal if ctx.work_signal.startswith("Work Signal:") else f"Work Signal: {ctx.work_signal}")
        if not isolated:
            if ctx.rolling_summary:
                lines.append(f"rolling_7d_summary: {ctx.rolling_summary.strip()}")
            if ctx.familiarity_summary:
                lines.append(f"familiarity: {' '.join(ctx.familiarity_summary.split())}")
            if ctx.retrieved_memories:
                lines.append("retrieved_memories:")
                lines.extend(f"- {str(m).strip()}" for m in ctx.retrieved_memories if str(m).strip())
            if ctx.persistent_goals_prefs:
                lines.append("[CORE MEMORY]")
                lines.extend(f"- {str(m).strip()}" for m in ctx.persistent_goals_prefs if str(m).strip())
            if ctx.open_loops_lines:
                lines.append("open_loops:")
                lines.extend(f"- {str(ol).strip()}" for ol in ctx.open_loops_lines if str(ol).strip())
            if ctx.recent_diary_lines:
                lines.append("recent_diary:")
                lines.extend(f"- {str(d).strip()}" for d in ctx.recent_diary_lines if str(d).strip())
            if ctx.recent_self_log:
                lines.append("[RECENT ACTIVITY]")
                lines.extend(f"- {str(r).strip()}" for r in ctx.recent_self_log if str(r).strip())
            if ctx.skills_summary:
                lines.append(f"[INSTALLED SKILLS]\n{str(ctx.skills_summary).strip()}")
            if ctx.triggered_skills:
                lines.append("[ACTIVE TRIGGERED SKILLS]")
                for sk in ctx.triggered_skills:
                    if not isinstance(sk, Mapping):
                        continue
                    lines.append(f"### Skill: {sk.get('name') or sk.get('slug')}\n{str(sk.get('instructions') or '').strip()}")
            thread_sum = self._thread_summaries.get(eff_tid, "")
            if thread_sum:
                lines.append(f"[THREAD WORKING MEMORY]\n{thread_sum}")
            avoid_block, avoid_rules = self._failure_autopsy.get_verified_prompt_block(mark_injected=True)
            self._injected_autopsy_rule_ids = [str(r.get("rule_id") or "") for r in avoid_rules if r.get("rule_id")]
            if avoid_block:
                lines.append(avoid_block)

        # Pre-hydrate @context references on Turn 0 with deduplication & bounded char budget
        if ctx.context_refs:
            ref_blocks = _assemble_context_ref_blocks(
                ctx.context_refs,
                workspace_path=ctx.workspace_path,
                max_total_chars=_MAX_CONTEXT_REFS_TOTAL_CHARS,
            )
            if ref_blocks:
                lines.extend(["[ATTACHED CONTEXT REFERENCES]", *ref_blocks])

        # Turn-0 multimodal attachment handling: inline text/code <=64KB, native PDF/audio/image blocks
        extra_content_parts: list[dict[str, Any]] = []
        if ctx.attachments:
            att_notes: list[str] = ["[ATTACHED FILES]"]
            seen_img_from_b64 = bool(image_b64)
            inlined_att_chars = 0
            for att in ctx.attachments:
                if not isinstance(att, Mapping):
                    continue
                ap_raw = str(att.get("path") or "")
                if "\x00" in ap_raw:
                    continue
                ap = ap_raw.strip()
                name = _sanitize_single_line_untrusted(att.get("name") or (Path(ap).name if ap else "") or "", max_len=120)
                if ap and _is_sensitive_auto_inline_path(ap):
                    att_notes.append(f"- [File: {name or 'sensitive'} (auto-inline blocked: sensitive file)]")
                    continue
                ak = str(att.get("kind") or "file").strip().lower()
                mime = _sanitize_single_line_untrusted(att.get("mime") or "", max_len=80).lower()
                suffix = Path(ap or name).suffix.lower()
                size_val = att.get("size")
                meta_str = f" ({mime})" if mime else ""

                is_img = ak == "image" or mime.startswith("image/") or suffix in _RASTER_MIMES
                is_pdf = mime == "application/pdf" or suffix == ".pdf"
                is_audio = ak == "audio" or mime.startswith("audio/") or suffix in _AUDIO_MIMES

                if is_img:
                    att_notes.append(f"- [Image: {name or _sanitize_single_line_untrusted(ap, max_len=180)}{meta_str}]")
                    if seen_img_from_b64:
                        seen_img_from_b64 = False
                        continue
                    data_url = str(att.get("data_url") or "").strip()
                    if data_url.startswith("data:image/") and ";base64," in data_url:
                        if len(data_url) <= _MAX_INLINE_IMG_DATA_URL_CHARS:
                            extra_content_parts.append({"type": "image_url", "image_url": {"url": data_url}})
                    elif ap:
                        try:
                            p_obj = Path(ap)
                            st = p_obj.stat()
                            if stat.S_ISREG(st.st_mode) and st.st_size <= 20 * 1024 * 1024:
                                eff_mime = mime if mime.startswith("image/") else _RASTER_MIMES.get(suffix, "image/png")
                                b64_s = _read_attachment_b64_cached(str(p_obj.resolve()), int(st.st_mtime_ns), int(st.st_size))
                                extra_content_parts.append({"type": "image_url", "image_url": {"url": f"data:{eff_mime};base64,{b64_s}"}})
                        except (OSError, ValueError):
                            pass
                    continue

                if is_pdf:
                    att_notes.append(f"- [PDF: {name or _sanitize_single_line_untrusted(ap, max_len=180)} at {_sanitize_single_line_untrusted(ap or 'uploaded', max_len=180)}]")
                    data_url = str(att.get("data_url") or "").strip()
                    if data_url.startswith("data:application/pdf;base64,"):
                        if len(data_url) <= _MAX_INLINE_PDF_DATA_URL_CHARS:
                            extra_content_parts.append({"type": "file", "file": {"filename": name or "doc.pdf", "file_data": data_url}})
                    elif ap:
                        try:
                            p_obj = Path(ap)
                            st = p_obj.stat()
                            if stat.S_ISREG(st.st_mode) and st.st_size <= _INLINE_PDF_MAX_BYTES:
                                b64_pdf = _read_attachment_b64_cached(str(p_obj.resolve()), int(st.st_mtime_ns), int(st.st_size))
                                extra_content_parts.append(
                                    {"type": "file", "file": {"filename": name or p_obj.name, "file_data": f"data:application/pdf;base64,{b64_pdf}"}}
                                )
                        except (OSError, ValueError):
                            pass
                    continue

                if is_audio and ap:
                    att_notes.append(f"- [Audio: {name or _sanitize_single_line_untrusted(ap, max_len=180)} at {_sanitize_single_line_untrusted(ap, max_len=180)}]")
                    try:
                        p_obj = Path(ap)
                        st = p_obj.stat()
                        if stat.S_ISREG(st.st_mode) and st.st_size <= 12 * 1024 * 1024:
                            fmt = _AUDIO_MIMES.get(suffix, "wav")
                            b64_aud = _read_attachment_b64_cached(str(p_obj.resolve()), int(st.st_mtime_ns), int(st.st_size))
                            extra_content_parts.append({"type": "input_audio", "input_audio": {"data": b64_aud, "format": fmt}})
                    except (OSError, ValueError):
                        pass
                    continue

                # Auto-inline text/code attachments <= 64 KB on Turn 0
                inlined = False
                if ap and (suffix in _TEXT_INLINE_EXTS or mime.startswith("text/") or mime == "application/json"):
                    try:
                        p_obj = Path(ap)
                        st = p_obj.stat()
                        if stat.S_ISREG(st.st_mode) and st.st_size <= _INLINE_TEXT_MAX_BYTES:
                            raw_txt = _read_attachment_text_cached(str(p_obj.resolve()), int(st.st_mtime_ns), int(st.st_size))
                            if raw_txt is not None and inlined_att_chars + len(raw_txt) <= _MAX_ATTACHMENTS_INLINE_TOTAL_CHARS:
                                att_notes.append(
                                    f'<attached_file path="{_sanitize_xml_attr(p_obj)}" mime="{_sanitize_xml_attr(mime or "text/plain", max_len=80)}">\n{raw_txt}\n</attached_file>'
                                )
                                inlined_att_chars += len(raw_txt)
                                inlined = True
                    except (OSError, ValueError):
                        pass
                if not inlined:
                    sz = f", {int(size_val)}B" if isinstance(size_val, (int, float)) and not isinstance(size_val, bool) and math.isfinite(float(size_val)) else ""
                    att_notes.append(f"- [File: {name or _sanitize_single_line_untrusted(ap, max_len=180)} at {_sanitize_single_line_untrusted(ap, max_len=180)}{meta_str}{sz}]")
            if len(att_notes) > 1:
                lines.extend(att_notes)

        if str(mode).strip().lower() == "tutor":
            lines.append("focus_depth: deep_technical")
        lines.append(f"\nUser: {str(user_text).strip()}")
        dynamic_user_text = "\n".join(lines)

        if isolated:
            if sys_override:
                eff_sys_prompt = sys_override
            else:
                ent_label = cur_speaker or active_ent or "Celestia Entity"
                eff_sys_prompt = (
                    f"You are {ent_label}, an independent Celestia entity — NOT Kiri, and NOT the human user. "
                    "Speak strictly in your own voice, with zero Kiri honorifics and zero asterisk stage directions."
                )
            if active_ent and ctx.shade_memory_enabled is not False:
                has_explicit_on = ctx.shade_memory_enabled is True
                has_ctx_data = bool(
                    ctx.shade_conclave_history
                    or ctx.shade_dossier
                    or ctx.shade_relationship_flags
                    or ctx.shade_archetype
                    or ctx.shade_dialogue_turn is not None
                )
                has_brain_pantheon = bool(
                    self._pantheon_hp is not None
                    or self._pantheon_conclave is not None
                    or self._pantheon_parliament is not None
                    or self._pantheon_autonomy is not None
                    or self._conclave_memory_cache
                )
                if has_explicit_on or has_ctx_data or has_brain_pantheon or (not sys_override):
                    canon_ent = normalize_shade_entity_id(active_ent)
                    eff_mtgs: list[Mapping[str, Any]] = list(ctx.shade_conclave_history or ())
                    eff_dos: Mapping[str, Any] | None = ctx.shade_dossier
                    if has_brain_pantheon:
                        need_mtgs = not eff_mtgs
                        if eff_mtgs and self._conclave_memory_cache:
                            cached_hits = [m for m in self._conclave_memory_cache if self._meeting_matches_entity(canon_ent, m)]
                            if cached_hits:
                                eff_mtgs = _dedupe_conclave_records([*eff_mtgs, *cached_hits])
                        live_mtgs, live_dos = self._load_live_shade_memory_payload(
                            canon_ent,
                            hp=self._pantheon_hp,
                            conclave=self._pantheon_conclave,
                            parliament=self._pantheon_parliament,
                            autonomy=self._pantheon_autonomy,
                            need_meetings=need_mtgs,
                            need_dossier=(eff_dos is None),
                        )
                        if live_mtgs:
                            eff_mtgs = _dedupe_conclave_records([*eff_mtgs, *live_mtgs])
                        if eff_dos is None and live_dos is not None:
                            eff_dos = live_dos
                    if ctx.shade_dialogue_turn is not None:
                        turn_idx = max(0, int(ctx.shade_dialogue_turn))
                    else:
                        turn_idx = self._shade_dialogue_rotator.rotate(canon_ent)
                    drama = compile_shade_memory_drama_block(
                        canon_ent,
                        conclave_history=eff_mtgs,
                        dossier=eff_dos,
                        relationship_flags=ctx.shade_relationship_flags,
                        archetype=ctx.shade_archetype,
                        turn_index=turn_idx,
                    )
                    if drama.get("prompt_block"):
                        eff_sys_prompt = f"{eff_sys_prompt}\n\n{drama['prompt_block']}"
        else:
            eff_sys_prompt = self._resolve_system_prompt(
                profile_id=profile.id,
                outfit=ctx.active_outfit,
                persona_sig=cur_sig,
                persona_settings=p_settings,
            )
        messages: list[dict[str, Any]] = [{"role": "system", "content": eff_sys_prompt}]

        if include_history:
            hist_q, _sub_q, sig_q = self._ensure_thread_history(eff_tid)
            traj_q = self._tool_trajectories[eff_tid]
            spk_q = self._speaker_labels[eff_tid]
            hist_list = list(hist_q)
            sig_list = list(sig_q)
            traj_list = list(traj_q)
            spk_list = list(spk_q)
            if len(traj_list) < len(hist_list):
                traj_list = [[]] * (len(hist_list) - len(traj_list)) + traj_list
            if len(sig_list) < len(hist_list):
                sig_list = [""] * (len(hist_list) - len(sig_list)) + sig_list
            if len(spk_list) < len(hist_list):
                spk_list = ["Kiri"] * (len(hist_list) - len(spk_list)) + spk_list

            has_multi_speaker = isolated or any(sp != "Kiri" for sp in spk_list) or any(sp != cur_speaker for sp in spk_list)

            # Replay structured tool trajectories for the most recent 6 turns so follow-ups retain exact tool memory.
            replay_start = max(0, len(hist_list) - 6)
            saw_old_tone = False
            for idx, ((prev_user, prev_assistant), prev_sig, prev_traj, prev_spk) in enumerate(zip(hist_list, sig_list, traj_list, spk_list)):
                if prev_sig and prev_sig != cur_sig:
                    saw_old_tone = True
                messages.append({"role": "user", "content": prev_user})
                if idx >= replay_start and prev_traj:
                    for tmsg in prev_traj:
                        messages.append(dict(tmsg))
                if has_multi_speaker:
                    tagged_assistant = f"[Prior message in thread spoken by {prev_spk}]:\n{prev_assistant}"
                    messages.append({"role": "assistant", "content": tagged_assistant})
                else:
                    messages.append({"role": "assistant", "content": prev_assistant})
            if not isolated and (saw_old_tone or bool(ctx.personality_switched)):
                dynamic_user_text = (
                    f"[PERSONA SHIFT: active profile switched (sig={cur_sig}). Keep factual context; adopt new voice now.]\n"
                    + dynamic_user_text
                )

        if image_b64 or extra_content_parts:
            content_parts: list[dict[str, Any]] = [{"type": "text", "text": dynamic_user_text}]
            if image_b64:
                content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}})
            content_parts.extend(extra_content_parts)
            messages.append({"role": "user", "content": content_parts})
        else:
            messages.append({"role": "user", "content": dynamic_user_text})
        return messages

    def _map_effort_for_provider(self, effort: str, *, provider: str, mode: str = "banter") -> str:
        eff = str(effort or "none").strip().lower()
        if provider == "deepseek":
            if eff == "minimal":
                return "low"
            return eff if eff in ("none", "low", "medium", "high", "max") else "none"
        if provider != "gemini":
            return eff if eff in ("none", "low", "medium", "high") else "none"
        if eff in ("none", "minimal", "low"):
            return self.config.gemini_banter_reasoning_effort
        if eff == "medium":
            return self.config.gemini_debug_reasoning_effort
        if eff == "high":
            return self.config.gemini_tutor_reasoning_effort
        return self.config.gemini_tutor_reasoning_effort if mode == "tutor" else self.config.gemini_banter_reasoning_effort

    @staticmethod
    def _is_vlm_safety_screening_error(exc: Exception) -> bool:
        if not isinstance(exc, httpx.HTTPStatusError) or exc.response is None:
            return False
        if exc.response.status_code not in (500, 502, 503, 504):
            return False
        body = (exc.response.text or "").lower()
        return "content safety" in body or "safety screening" in body

    @staticmethod
    def _messages_have_image_url(messages: Sequence[Mapping[str, Any]]) -> bool:
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") == "image_url":
                        return True
        return False

    @staticmethod
    def _strip_image_url_parts(messages: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        out: list[dict[str, Any]] = []
        removed = 0
        for raw_m in messages:
            msg = dict(raw_m)
            content = msg.get("content")
            if isinstance(content, list):
                new_parts: list[Any] = []
                msg_removed = 0
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") == "image_url":
                        removed += 1
                        msg_removed += 1
                    else:
                        new_parts.append(part)
                if msg_removed > 0:
                    new_parts.append(
                        {
                            "type": "text",
                            "text": "[Image omitted: upstream VLM content safety screening temporarily unavailable]",
                        }
                    )
                if len(new_parts) == 1 and isinstance(new_parts[0], Mapping) and new_parts[0].get("type") == "text":
                    msg["content"] = str(new_parts[0].get("text") or "")
                else:
                    msg["content"] = new_parts
            out.append(msg)
        return out, removed

    @staticmethod
    def _prepare_messages_for_effort(messages: Sequence[Mapping[str, Any]], *, effort: str) -> list[dict[str, Any]]:
        copied: list[dict[str, Any]] = []
        eff_low = str(effort or "none").strip().lower()
        for raw_m in messages:
            msg = dict(raw_m)
            msg.pop("extra_content", None)
            raw_tcs = msg.get("tool_calls")
            if isinstance(raw_tcs, list):
                msg["tool_calls"] = [
                    {k: v for k, v in tc.items() if k != "extra_content"} if isinstance(tc, Mapping) else tc
                    for tc in raw_tcs
                ]
            if (
                eff_low != "none"
                and str(msg.get("role", "")).strip().lower() == "assistant"
                and msg.get("tool_calls")
                and msg.get("reasoning_content") is None
            ):
                msg["reasoning_content"] = ""
            copied.append(msg)
        return copied

    def _prepare_messages_for_provider(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        provider: str,
        effort: str,
        mode: str = "banter",
    ) -> list[dict[str, Any]]:
        if provider == "gemini":
            vis_cfg = self.config.gemini_vision_detail
            eff_detail = ("high" if mode == "tutor" else "low") if vis_cfg == "auto" else (vis_cfg if vis_cfg in ("low", "high") else None)
            copied: list[dict[str, Any]] = []
            for raw_m in messages:
                msg = dict(raw_m)
                msg.pop("reasoning_content", None)
                if isinstance(msg.get("tool_calls"), list):
                    msg["tool_calls"] = [dict(tc) if isinstance(tc, Mapping) else tc for tc in msg["tool_calls"]]
                if eff_detail is not None and isinstance(msg.get("content"), list):
                    new_parts: list[Any] = []
                    for part in msg["content"]:
                        if isinstance(part, Mapping) and part.get("type") == "image_url" and isinstance(part.get("image_url"), Mapping):
                            if "detail" not in part["image_url"]:
                                new_parts.append({**part, "image_url": {**part["image_url"], "detail": eff_detail}})
                                continue
                        new_parts.append(part)
                    msg["content"] = new_parts
                copied.append(msg)
            return copied

        # For non-Gemini/non-Anthropic providers, strip native PDF file blocks cleanly with a text hint
        prepared = self._prepare_messages_for_effort(messages, effort=effort)
        if provider == "anthropic":
            return prepared
        out: list[dict[str, Any]] = []
        for msg in prepared:
            if isinstance(msg.get("content"), list):
                new_parts = []
                for part in msg["content"]:
                    if isinstance(part, Mapping) and part.get("type") == "file":
                        fname = str((part.get("file") or {}).get("filename") or "document.pdf")
                        new_parts.append({"type": "text", "text": f"[Attached PDF '{fname}' — call doc_read to extract text on this provider]"})
                    else:
                        new_parts.append(part)
                msg = {**msg, "content": new_parts}
            out.append(msg)
        return out

    def _resolve_turn_max_tokens(self, *, mode: str, surface: str, min_max_tokens: int = 0, is_worker: bool = False) -> int:
        if is_worker:
            chat_cap = int(self.config.chat_max_tokens)
            return -1 if chat_cap <= 0 else max(4096, chat_cap)
        if surface == "chat_window":
            chat_cap = int(self.config.chat_max_tokens)
            if chat_cap <= 0:
                return -1
            base_cap = int(self.config.tutor_max_tokens if mode == "tutor" else self.config.banter_max_tokens)
            return max(16, int(min_max_tokens), chat_cap, base_cap if base_cap > 0 else 0)
        base_cap = int(self.config.tutor_max_tokens if mode == "tutor" else self.config.banter_max_tokens)
        return -1 if base_cap <= 0 else max(16, int(min_max_tokens), base_cap)

    def _resolve_effective_effort(
        self,
        *,
        mode: str,
        effort_override: str | None = None,
        affect_modulation: AffectInferenceModulation | None = None,
        is_worker: bool = False,
        surface: str = "bubble",
        explicit_user_effort: bool = False,
    ) -> str:
        del affect_modulation, is_worker, surface, explicit_user_effort
        if effort_override is not None and str(effort_override).strip():
            return str(effort_override).strip().lower()
        return self.config.tutor_reasoning_effort if mode == "tutor" else self.config.banter_reasoning_effort

    async def _call_provider_full(
        self,
        messages: list[dict[str, Any]],
        *,
        provider: str,
        mode: str,
        api_key: str,
        min_max_tokens: int = 0,
        timeout_override_s: float | None = None,
        effort_override: str | None = None,
        max_tokens_override: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        allow_json_mode: bool = False,
        affect_modulation: AffectInferenceModulation | None = None,
        surface: str = "bubble",
        is_worker: bool = False,
        allow_retries: bool = True,
        model_override: str | None = None,
        stream_mode: bool = False,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_meta: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[str, list[dict[str, Any]], str | None, int, int, int]:
        is_tutor = mode == "tutor"
        is_gemini = provider == "gemini"
        model_name = normalize_model_name(provider, str(model_override).strip() if model_override else self._model_for_provider(provider))
        base_url = self._base_url_for_provider(provider)
        logical_effort = self._resolve_effective_effort(mode=mode, effort_override=effort_override, surface=surface, is_worker=is_worker)
        effort = self._map_effort_for_provider(logical_effort, provider=provider, mode=mode)
        if is_gemini and model_name.startswith("gemini-4-") and effort == "minimal":
            effort = "low"

        if max_tokens_override is not None:
            max_tokens: int | None = None if int(max_tokens_override) <= 0 else max(16, int(max_tokens_override))
        else:
            base_cap = int(self.config.tutor_max_tokens if is_tutor else self.config.banter_max_tokens)
            max_tokens = None if base_cap <= 0 else max(16, int(min_max_tokens), base_cap)
        if max_tokens is not None and provider in ("gemini", "deepseek"):
            min_floor = _GEMINI_MIN_THINKING_TOKENS.get(effort, 0)
            if min_floor > 0:
                max_tokens = max(min_floor, max_tokens)

        default_prov_timeout = _parse_finite_float(self.config.tutor_timeout_s if is_tutor else self.config.timeout_s, 30.0, min_val=0.05)
        timeout_s = _parse_finite_float(timeout_override_s, default_prov_timeout, min_val=0.05) if timeout_override_s is not None else default_prov_timeout
        req_messages = self._prepare_messages_for_provider(messages, provider=provider, effort=effort, mode=mode)
        payload: dict[str, Any] = {"model": model_name, "messages": req_messages}
        if provider in ("nvidia", "gemini", "deepseek", "anthropic") or (provider == "openai" and model_name.startswith("o")):
            payload["reasoning_effort"] = effort
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if is_gemini or provider == "nvidia" or effort == "none":
            if affect_modulation is not None and not is_worker:
                payload["temperature"] = round(float(affect_modulation.temperature), 4)
                payload["top_p"] = round(float(affect_modulation.top_p), 4)
            else:
                payload["temperature"] = self.config.banter_temperature

        has_tools = bool(tools)
        if has_tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice if tool_choice is not None else "auto"
        elif tool_choice == "none":
            payload["tool_choice"] = "none"
        if allow_json_mode and not has_tools and provider != "anthropic":
            payload["response_format"] = {"type": "json_object"}
            payload["messages"] = _ensure_json_prompt_mention(payload["messages"])

        if cancel_event is not None and cancel_event.is_set():
            raise _TurnCancelledError(provider=provider, model=model_name)

        want_stream = bool(stream_mode and (callable(on_text_delta) or callable(on_reasoning_delta)))
        parser = StreamTextFilter(unwrap_json_envelope=True)
        client = self._get_client()
        if not allow_retries:
            max_retries = 0
        elif is_gemini:
            max_retries = max(0, int(self.config.gemini_retry_429_attempts))
        elif provider == "nvidia":
            max_retries = max(0, int(self.config.nvidia_retry_429_attempts))
        else:
            max_retries = max(0, int(self.config.deepseek_retry_429_attempts))
        backoff_base_s = float(self.config.gemini_retry_backoff_base_s if is_gemini else self.config.deepseek_retry_backoff_base_s)

        nv_pool_for_stats = self._resolve_provider_api_keys("nvidia") if provider == "nvidia" else []

        def _on_attempt() -> None:
            self.stats["cloud_calls"] += 1
            if is_gemini:
                self.stats["gemini_calls"] += 1
            elif provider == "nvidia":
                self.stats["nvidia_calls"] += 1
                if nv_pool_for_stats and api_key == nv_pool_for_stats[0]:
                    self.stats["nvidia_key1_calls"] += 1
                elif len(nv_pool_for_stats) >= 2 and api_key == nv_pool_for_stats[1]:
                    self.stats["nvidia_key2_calls"] += 1
            elif provider == "deepseek":
                self.stats["deepseek_calls"] += 1

        def _on_retry() -> None:
            self.stats["cloud_retries"] += 1
            if is_gemini:
                self.stats["gemini_retries"] += 1
            elif provider == "nvidia":
                self.stats["nvidia_retries"] += 1
            elif provider == "deepseek":
                self.stats["deepseek_retries"] += 1

        s_content = ""
        s_tool_calls: list[dict[str, Any]] = []
        s_reasoning: str | None = None
        s_finish_reason = "stop"
        s_p_tok = 0
        s_c_tok = 0
        s_hit_tok = 0
        raw_stream_chunks: list[str] = []
        loop_aborted = False

        stream_iter = stream_provider_completion(
            client,
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            payload=payload,
            timeout_s=timeout_s,
            stream=want_stream,
            max_retries=max_retries,
            backoff_base_s=backoff_base_s,
            sleep_fn=self._sleep_fn,
            on_attempt=_on_attempt,
            on_retry=_on_retry,
        )
        try:
            async for ev in stream_iter:
                if cancel_event is not None and cancel_event.is_set():
                    raise _TurnCancelledError(
                        partial_text=parser.emitted_text,
                        provider=provider,
                        model=model_name,
                        usage=(s_p_tok, s_c_tok, s_hit_tok),
                    )
                etype = str(ev.get("type") or "")
                if etype == "reasoning_delta":
                    r_chunk = str(ev.get("delta") or "")
                    if r_chunk and callable(on_reasoning_delta):
                        try:
                            on_reasoning_delta(r_chunk)
                        except Exception:
                            pass
                elif etype == "text_delta":
                    raw_chunk = str(ev.get("delta") or "")
                    if raw_chunk:
                        raw_stream_chunks.append(raw_chunk)
                        if len(raw_stream_chunks) > 80:
                            raw_stream_chunks = raw_stream_chunks[-80:]
                        if callable(on_text_delta):
                            visible = parser.feed(raw_chunk)
                            if callable(on_meta):
                                meta = parser.extract_meta()
                                if meta:
                                    try:
                                        on_meta(meta)
                                    except Exception:
                                        pass
                            if visible:
                                try:
                                    on_text_delta(visible)
                                except Exception:
                                    pass
                        is_loop, cleaned_prefix = _detect_degenerate_stream_loop("".join(raw_stream_chunks))
                        if is_loop:
                            logger.warning(
                                "Degenerate repetition loop detected on %s/%s; aborting stream early.",
                                provider,
                                model_name,
                            )
                            loop_aborted = True
                            s_finish_reason = "degenerate_loop"
                            s_content = _strip_leaked_tool_markup(cleaned_prefix)
                            break
                elif etype == "done":
                    s_content = str(ev.get("content") or "")
                    s_tool_calls = list(ev.get("tool_calls") or [])
                    s_reasoning = ev.get("reasoning_content")
                    s_finish_reason = str(ev.get("finish_reason") or "stop")
                    usage = ev.get("usage")
                    if isinstance(usage, (tuple, list)) and len(usage) >= 3:
                        s_p_tok = _parse_clamped_int(usage[0], 0, min_val=0)
                        s_c_tok = _parse_clamped_int(usage[1], 0, min_val=0)
                        s_hit_tok = _parse_clamped_int(usage[2], 0, min_val=0)
        finally:
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

        if not loop_aborted and callable(on_text_delta):
            tail = parser.flush()
            if tail:
                try:
                    on_text_delta(tail)
                except Exception:
                    pass

        self.stats["prompt_tokens"] += s_p_tok
        self.stats["completion_tokens"] += s_c_tok
        self.stats["cache_hit_tokens"] += s_hit_tok
        self._last_finish_reason = s_finish_reason
        self._last_effort_used = effort
        self._last_tokens = (s_p_tok, s_c_tok, s_hit_tok)
        self._last_provider_used = provider
        self._last_model_used = model_name
        return s_content.strip(), s_tool_calls, s_reasoning, s_p_tok, s_c_tok, s_hit_tok

    async def _call_cloud_full(
        self,
        messages: list[dict[str, Any]],
        *,
        mode: str,
        min_max_tokens: int = 0,
        timeout_override_s: float | None = None,
        effort_override: str | None = None,
        max_tokens_override: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        allow_json_mode: bool = False,
        affect_modulation: AffectInferenceModulation | None = None,
        surface: str = "bubble",
        is_worker: bool = False,
        model_tier: str | None = None,
        persona_settings: Any = None,
        provider_override: str | None = None,
        model_override: str | None = None,
        key_lane: str | None = None,
        stream_mode: bool = False,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_meta: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[str, str, str, list[dict[str, Any]], str | None, int, int, int]:
        lane_norm = str(key_lane or "").strip().lower()
        is_steward_lane = lane_norm in ("steward", "subconscious")
        is_foreground_lane = lane_norm not in ("steward", "subconscious", "pantheon")
        if is_steward_lane:
            self.stats["steward_calls"] += 1
        if is_foreground_lane:
            self._foreground_inflight += 1
        try:
            candidates = self._ordered_cloud_providers(
                count_cooldown_skip=True,
                provider_override=provider_override,
                key_lane=key_lane,
            )
            if not candidates:
                raise RuntimeError("No cloud LLM API key configured.")

            if model_tier is not None:
                eff_tier = str(model_tier).strip().lower()
            elif bool(tools) or str(surface).strip().lower() == "chat_window" or mode == "tutor":
                eff_tier = "agent"
            else:
                eff_tier = "fast"

            has_backup = len(candidates) > 1
            default_total_timeout = _parse_finite_float(self.config.tutor_timeout_s if mode == "tutor" else self.config.timeout_s, 30.0, min_val=0.05)
            eff_total_timeout = _parse_finite_float(timeout_override_s, default_total_timeout, min_val=0.05) if timeout_override_s is not None else default_total_timeout
            short_budget = eff_total_timeout <= 6.0 and has_backup
            deadline = self._monotonic_clock() + eff_total_timeout if short_budget else None

            last_err: Exception | None = None
            last_provider = candidates[0][0]
            for idx, (provider, api_key) in enumerate(candidates):
                model_name = self._model_for_provider(
                    provider,
                    tier=eff_tier,
                    persona_settings=persona_settings,
                    model_override=model_override if idx == 0 else None,
                )
                if idx > 0:
                    self.stats["provider_failovers"] += 1
                    if last_provider == "nvidia" and provider == "nvidia":
                        self.stats["nvidia_key_failovers"] += 1
                    logger.warning(
                        "Cloud provider %s failed (%s); failing over to %s (%s).",
                        last_provider,
                        self._scrub_secret(str(last_err or "")),
                        provider,
                        model_name,
                    )
                per_provider_timeout = timeout_override_s
                if deadline is not None:
                    rem = deadline - self._monotonic_clock()
                    if rem <= 0.15:
                        break
                    per_provider_timeout = min(rem, eff_total_timeout * 0.65) if idx == 0 else rem
                elif provider == "gemini" and has_backup and mode == "banter" and not is_worker and self.config.gemini_banter_timeout_s > 0.0:
                    per_provider_timeout = min(eff_total_timeout, float(self.config.gemini_banter_timeout_s))
                elif provider == "nvidia" and self.config.nvidia_timeout_s > 0.0:
                    nv_cap = max(
                        float(self.config.nvidia_timeout_s),
                        45.0 if (is_worker or eff_tier == "deep" or bool(tools)) else float(self.config.nvidia_timeout_s),
                    )
                    per_provider_timeout = min(eff_total_timeout, nv_cap)
                try:
                    eff_call_effort = effort_override
                    if eff_call_effort is None and provider == "deepseek" and eff_tier == "deep" and mode == "tutor":
                        eff_call_effort = self.config.deepseek_deep_reasoning_effort
                    has_instant_sibling_key = (
                        provider == "nvidia"
                        and (idx + 1) < len(candidates)
                        and candidates[idx + 1][0] == "nvidia"
                    )
                    content, tool_calls, reasoning_content, p_tok, c_tok, hit_tok = await self._call_provider_full(
                        messages,
                        provider=provider,
                        mode=mode,
                        api_key=api_key,
                        min_max_tokens=min_max_tokens,
                        timeout_override_s=per_provider_timeout,
                        effort_override=eff_call_effort,
                        max_tokens_override=max_tokens_override,
                        tools=tools,
                        tool_choice=tool_choice,
                        allow_json_mode=allow_json_mode,
                        affect_modulation=affect_modulation,
                        surface=surface,
                        is_worker=is_worker,
                        allow_retries=(not short_budget) and (not has_instant_sibling_key),
                        model_override=model_name,
                        stream_mode=stream_mode,
                        on_text_delta=on_text_delta,
                        on_reasoning_delta=on_reasoning_delta,
                        on_meta=on_meta,
                        cancel_event=cancel_event,
                    )
                    self._mark_provider_success(provider, api_key=api_key)
                    return provider, model_name, content, tool_calls, reasoning_content, p_tok, c_tok, hit_tok
                except _TurnCancelledError:
                    raise
                except Exception as exc:
                    self.stats["cloud_failures"] += 1
                    if provider == "gemini":
                        self.stats["gemini_failures"] += 1
                    elif provider == "nvidia":
                        self.stats["nvidia_failures"] += 1
                    elif provider == "deepseek":
                        self.stats["deepseek_failures"] += 1
                    self._mark_provider_failure(provider, exc, api_key=api_key)
                    last_err = exc
                    last_provider = provider
                    self._last_provider_used = provider
                    self._last_model_used = model_name
            if last_err is not None:
                raise last_err
            raise RuntimeError("Cloud provider chain exhausted")
        finally:
            if is_foreground_lane:
                self._foreground_inflight = max(0, self._foreground_inflight - 1)

    async def call_structured_json(
        self,
        messages: list[dict[str, Any]],
        *,
        reasoning_effort: str = "none",
        max_tokens: int | None = None,
        timeout_s: float = 45.0,
        model_tier: str = "fast",
    ) -> dict[str, Any]:
        """Unified cloud-only structured JSON call across ALL configured providers (including Anthropic)."""
        if self._privacy_mode:
            raise RuntimeError("Privacy mode is active; cloud JSON calls are paused.")
        provider, model_name, raw_text, _, _, p_tok, c_tok, h_tok = await self._call_cloud_full(
            _ensure_json_prompt_mention(messages),
            mode="banter",
            model_tier=model_tier,
            effort_override=reasoning_effort,
            max_tokens_override=max_tokens,
            timeout_override_s=timeout_s,
            allow_json_mode=True,
            is_worker=True,
            stream_mode=False,
        )
        parsed = _parse_json_object(raw_text)
        if parsed is None:
            raise ValueError(f"{provider.capitalize()} did not return a valid JSON object.")
        return {
            "data": parsed,
            "raw_text": raw_text,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "cache_hit_tokens": h_tok,
            "provider": provider,
            "model": model_name,
        }

    # Backward-compatible alias
    call_deepseek_json = call_structured_json

    @staticmethod
    def _compact_stale_tool_messages(
        messages: list[dict[str, Any]],
        *,
        thread_id: str = "default",
        keep_recent_tool_msgs: int = 5,
        max_total_tool_chars: int = 48_000,
        spillover_dir: Path | None = None,
    ) -> int:
        tool_indices = [i for i, m in enumerate(messages) if i > 0 and str(m.get("role", "")).strip().lower() == "tool"]
        if len(tool_indices) <= keep_recent_tool_msgs:
            return 0
        if sum(len(str(messages[i].get("content") or "")) for i in tool_indices) <= max_total_tool_chars:
            return 0
        eff_dir = spillover_dir or (Path(__file__).resolve().parent.parent / "data" / "tool_spillover")
        safe_tid = re.sub(r"[^A-Za-z0-9_-]+", "_", str(thread_id or "default"))[:32] or "default"
        compacted = 0
        for idx in tool_indices[: max(0, len(tool_indices) - keep_recent_tool_msgs)]:
            raw_content = str(messages[idx].get("content") or "")
            if len(raw_content) <= 4000:
                continue
            tc_id = re.sub(r"[^A-Za-z0-9_-]+", "_", str(messages[idx].get("tool_call_id") or f"m{idx}"))[:40]
            try:
                eff_dir.mkdir(parents=True, exist_ok=True)
                spill_path = eff_dir / f"{safe_tid}_{tc_id}.txt"
                spill_path.write_text(raw_content, encoding="utf-8")
                spill_note = f" [Full output ({len(raw_content)} chars) saved to {spill_path}]"
            except OSError:
                spill_note = f" [Compacted from {len(raw_content)} chars]"
            messages[idx] = {
                **messages[idx],
                "content": f"{raw_content[:1200].rstrip()}\n... [compacted mid-turn] ...\n{raw_content[-600:].lstrip()}\n{spill_note}",
            }
            compacted += 1
        if compacted > 0:
            try:
                now_ts = time.time()
                spill_files = sorted(
                    (p for p in eff_dir.glob("*.txt") if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                for pos, sp in enumerate(spill_files):
                    try:
                        if pos >= 60 or (now_ts - sp.stat().st_mtime) > 86400.0:
                            sp.unlink(missing_ok=True)
                    except OSError:
                        pass
            except OSError:
                pass
        return compacted

    def _to_ollama_messages(self, messages: list[dict[str, Any]], *, image_b64: str | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        last_idx = len(messages) - 1
        for idx, msg in enumerate(messages):
            role = str(msg.get("role", "user"))
            if role == "tool" or (role == "assistant" and msg.get("tool_calls") and not str(msg.get("content") or "").strip()):
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                text_content = "\n".join(str(p.get("text", "")) for p in content if isinstance(p, Mapping) and p.get("type") == "text")
            else:
                text_content = str(content)
            item: dict[str, Any] = {"role": role, "content": text_content}
            if idx == last_idx and role == "user" and image_b64 and self.config.ollama_supports_vision:
                item["images"] = [image_b64]
            out.append(item)
        return out

    async def _call_ollama(self, messages: list[dict[str, Any]], *, image_b64: str | None, emergency: bool = True) -> str:
        url = f"{self.config.ollama_base_url.rstrip('/')}/api/chat"
        payload: dict[str, Any] = {
            "model": self.config.ollama_model,
            "messages": self._to_ollama_messages(messages, image_b64=image_b64),
            "stream": False,
            "keep_alive": self.config.ollama_keep_alive,
        }
        if emergency:
            emerg_tokens = int(self.config.local_emergency_max_tokens)
            if emerg_tokens > 0:
                payload["options"] = {"num_predict": emerg_tokens}
            timeout_s = float(self.config.local_emergency_timeout_s)
        else:
            timeout_s = float(self.config.ollama_timeout_s)
        self.stats["ollama_calls"] += 1
        client = self._get_ollama_client()
        self._ollama_inflight += 1
        try:
            await self._ensure_ollama_running(client)
            resp = await client.post(url, json=payload, timeout=timeout_s)
            resp.raise_for_status()
            data = resp.json()
            content = str((data.get("message") or {}).get("content", "")).strip() if isinstance(data, Mapping) else ""
            if not content:
                raise ValueError("Ollama returned empty content")
            return content
        finally:
            self._ollama_inflight = max(0, self._ollama_inflight - 1)
            if self._ollama_inflight == 0:
                self._arm_ollama_idle_shutdown()

    def _should_use_emergency_ollama(
        self,
        *,
        privacy_active: bool,
        is_interactive_user_reply: bool,
        image_b64: str | None,
        tools_required: bool,
        tools_executed: bool,
        is_worker: bool,
    ) -> bool:
        if is_worker or tools_required or tools_executed or not is_interactive_user_reply:
            return False
        if self.config.local_fallback_policy == "never":
            return False
        if self.config.local_fallback_policy == "always":
            if privacy_active:
                return bool(self.config.allow_local_in_privacy_mode) and _is_loopback_url(self.config.ollama_base_url)
            return True
        if image_b64 is not None:
            return False
        if privacy_active:
            return bool(self.config.allow_local_in_privacy_mode) and _is_loopback_url(self.config.ollama_base_url)
        return True

    def _sanitize_diagnostic_preview(self, text: str, *, max_len: int = 160) -> str:
        clean = " ".join(_UNPROMPTED_CTRL_RE.sub(" ", self._scrub_secret(str(text or ""))).split())
        return clean[: max(1, int(max_len))]

    def _classify_cloud_error(self, exc: Exception, *, provider: str = "") -> tuple[str, str]:
        eff_prov = str(provider or self.config.primary_provider or "deepseek").strip().lower()
        label = eff_prov.capitalize()
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code if exc.response is not None else 0
            body_raw = ""
            try:
                body_raw = exc.response.text if exc.response is not None else str(exc)
            except Exception:
                body_raw = str(exc)
            preview = self._sanitize_diagnostic_preview(body_raw, max_len=140)
            suffix = f": {preview}" if preview else ""
            if code in (401, 403):
                return "auth_error", f"{label} HTTP {code} (auth/key rejected){suffix}"
            if code == 402:
                return "billing_error", f"{label} HTTP 402 (insufficient balance){suffix}"
            if code in (400, 422):
                return "bad_request", f"{label} HTTP {code} (bad request/schema){suffix}"
            if code in (429, 529):
                return "rate_limited", f"{label} HTTP {code} (rate limited after retries){suffix}"
            if 500 <= code <= 599:
                return "server_error", f"{label} HTTP {code} (upstream server error){suffix}"
            return "http_error", f"{label} HTTP {code}{suffix}"
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return "timeout", f"{label} request timed out ({type(exc).__name__})"
        if isinstance(exc, httpx.RequestError):
            return "network_error", f"{label} network error ({type(exc).__name__})"
        if isinstance(exc, ValueError):
            msg = self._sanitize_diagnostic_preview(str(exc), max_len=160)
            low_msg = msg.lower()
            if "empty brain response" in low_msg or "returned empty content" in low_msg:
                return "empty_content", f"{label} returned empty content: {msg}"
            return "parse_error", f"{label} output parse failure: {msg}"
        return "unknown_error", f"{label} call failed ({type(exc).__name__}): {self._sanitize_diagnostic_preview(str(exc))}"

    def _build_local_fallback_response(
        self,
        *,
        snark_locked: bool,
        privacy_active: bool,
        tools_or_vision_blocked: bool,
        ollama_err: Exception | None = None,
        cloud_err: Exception | None = None,
        missing_api_key: bool = False,
        error_kind: str = "",
        error_detail: str = "",
        finish_reason: str = "",
        raw_provider: str = "",
        raw_model: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cache_hit_tokens: int = 0,
    ) -> BrainResponse:
        self.stats["local_fallbacks"] += 1
        eff_raw_provider = str(raw_provider or self._last_provider_used or self.config.primary_provider).strip().lower()
        prov_label = eff_raw_provider.capitalize()
        if error_kind:
            eff_kind, eff_detail = str(error_kind), self._scrub_secret(str(error_detail or ""))
        elif privacy_active and not self.config.allow_local_in_privacy_mode:
            eff_kind, eff_detail = "privacy_paused", "Privacy mode is active; cloud calls are paused."
        elif missing_api_key:
            eff_kind, eff_detail = "missing_api_key", "No cloud LLM API key configured."
        elif cloud_err is not None:
            eff_kind, eff_detail = self._classify_cloud_error(cloud_err, provider=eff_raw_provider)
        elif ollama_err is not None:
            eff_kind = "ollama_error"
            eff_detail = self._sanitize_diagnostic_preview(f"{type(ollama_err).__name__}: {ollama_err}")
        else:
            eff_kind, eff_detail = "", ""

        if privacy_active and not self.config.allow_local_in_privacy_mode:
            bubble = "Privacy mode is on—cloud chat is paused. Local shortcuts still work."
            model_label = "privacy_paused"
        elif tools_or_vision_blocked:
            bubble = f"{prov_label} error ({eff_detail or eff_kind or 'unreachable'})—could not complete tool turn."
            model_label = "local_fallback"
        elif isinstance(ollama_err, FileNotFoundError):
            bubble = "Local Ollama isn't installed (ollama.exe not found)."
            model_label = "local_fallback"
        elif isinstance(ollama_err, httpx.HTTPStatusError) and ollama_err.response is not None and ollama_err.response.status_code == 404:
            bubble = f"Local Ollama model '{self.config.ollama_model}' isn't pulled yet. Run: ollama pull {self.config.ollama_model}"
            model_label = "local_fallback"
        elif isinstance(ollama_err, (httpx.TimeoutException, TimeoutError)):
            bubble = f"Local Ollama timed out waiting for '{self.config.ollama_model}'."
            model_label = "local_fallback"
        elif isinstance(ollama_err, httpx.ConnectError):
            bubble = "Local Ollama isn't reachable on 127.0.0.1:11434."
            model_label = "local_fallback"
        elif isinstance(ollama_err, ValueError):
            bubble = "Local Ollama returned an unreadable response—try again in a moment."
            model_label = "local_fallback"
        elif eff_kind == "empty_content":
            bubble = f"{prov_label} returned an empty response—try again in a moment."
            model_label = "local_fallback"
        elif eff_kind == "parse_error":
            bubble = f"{prov_label} returned an unreadable response—try again in a moment."
            model_label = "local_fallback"
        else:
            bubble = f"Cloud LLM unreachable right now ({eff_detail or 'check API key or network'})."
            model_label = "local_fallback"

        transport_error = eff_detail if eff_kind in ("network_error", "timeout", "rate_limited", "server_error") else ""
        return BrainResponse(
            mood="grounded" if snark_locked else "chill",
            delay_seconds=0.0,
            bubble=bubble,
            follow_up_mode="none",
            provider="local_fallback",
            model=model_label,
            cache_hit_tokens=max(0, int(cache_hit_tokens or 0)),
            prompt_tokens=max(0, int(prompt_tokens or 0)),
            completion_tokens=max(0, int(completion_tokens or 0)),
            error=eff_detail,
            error_kind=eff_kind,
            finish_reason=str(finish_reason or ""),
            raw_provider=str(raw_provider or ""),
            raw_model=str(raw_model or ""),
            transport_error=transport_error,
        )

    def _apply_autopsy_report(self, report: Mapping[str, Any], *, blocked: int = 0) -> None:
        self._last_autopsy_report = dict(report)
        self.stats["failure_autopsy_runs"] = int(self.stats.get("failure_autopsy_runs", 0)) + 1
        self.stats["failure_autopsy_verified"] = int(report.get("verified_count", 0))
        self.stats["failure_autopsy_pruned"] = int(self.stats.get("failure_autopsy_pruned", 0)) + len(report.get("pruned_rules", ()))
        self.stats["failure_autopsy_prevented"] = int(self.stats.get("failure_autopsy_prevented", 0)) + int(report.get("prevented_credited", 0))
        if blocked:
            self.stats["failure_autopsy_blocked"] = int(self.stats.get("failure_autopsy_blocked", 0)) + blocked

    async def respond(
        self,
        user_text: str,
        *,
        context: BrainContext | None = None,
        mode: str = "banter",
        image_b64: str | None = None,
        is_user_reply: bool = True,
        tools_required: bool = False,
        effort_override: str | None = None,
        max_tokens_override: int | None = None,
        model_tier: str | None = None,
        untrusted_vision: bool = False,
        include_history: bool = True,
    ) -> BrainResponse:
        del untrusted_vision
        ctx = context or BrainContext()
        isolated = bool(getattr(ctx, "isolate_from_kiri_persona", False) or getattr(ctx, "active_shade_id", "") or getattr(ctx, "system_prompt_override", ""))
        cur_speaker = str(getattr(ctx, "speaker_label", "") or "").strip() or (str(getattr(ctx, "active_shade_id", "") or "").strip() if isolated else "Kiri")
        eff_mode = "tutor" if str(mode).strip().lower() == "tutor" else "banter"
        custom_p = _extract_custom_personalities(getattr(ctx, "persona_settings", None))
        eff_mod = ctx.affect_modulation if isolated else _apply_personality_modulation(ctx.affect_modulation, ctx.personality, base_temp=self.config.banter_temperature, custom_personalities=custom_p)
        privacy_active = bool(self._privacy_mode or ctx.privacy_mode)
        eff_tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
        if include_history:
            self._ensure_thread_history(eff_tid)
        live_cache_hook.invalidate_on_chat_recall(
            self,
            context=ctx,
            user_text=user_text,
            is_user_reply=is_user_reply,
            invalidate_fn=self.invalidate_context_cache,
        )
        rag_live_res = await live_cache_hook.retrieve_live_chat_context(
            self,
            context=ctx,
            user_text=user_text,
            is_user_reply=is_user_reply,
            privacy_mode=privacy_active,
            isolated=isolated,
        )
        if rag_live_res.get("lines"):
            ctx = replace(
                ctx,
                retrieved_memories=live_cache_hook.merge_rag_context_lines(
                    ctx.retrieved_memories,
                    rag_live_res["lines"],
                ),
            )
        temporal_res = live_recall_hook.invalidate_on_chat_recall(
            self,
            context=ctx,
            user_text=user_text,
            is_user_reply=is_user_reply,
            privacy_mode=privacy_active,
            isolated=isolated,
            invalidate_fn=self.invalidate_context_cache,
        )
        if temporal_res.get("lines"):
            ctx = replace(
                ctx,
                retrieved_memories=live_recall_hook.merge_temporal_recall_lines(
                    ctx.retrieved_memories,
                    temporal_res["lines"],
                ),
            )
        if is_user_reply and not isolated and not privacy_active:
            mem_store = getattr(self, "_memory_store", None) or getattr(self, "memory_store", None) or getattr(self, "memory", None)
            if mem_store is not None:
                try:
                    now_wall = float(self._now_dt_provider().timestamp())
                except Exception:
                    now_wall = time.time()
                try:
                    loop_cand = rem_recall_surface.select_next_open_loop_to_surface(
                        mem_store,
                        now_wall=now_wall,
                        exclude_lines=ctx.open_loops_lines,
                    )
                    if loop_cand is not None and loop_cand.get("id") is not None:
                        surfaced = rem_recall_surface.surface_open_loop(
                            mem_store,
                            int(loop_cand["id"]),
                            now=now_wall,
                        ) or loop_cand
                        recall_line = rem_recall_surface.format_open_loop_recall_line(surfaced)
                        if recall_line:
                            ctx = replace(
                                ctx,
                                open_loops_lines=rem_recall_surface.merge_open_loop_lines(
                                    ctx.open_loops_lines,
                                    recall_line,
                                ),
                            )
                            self.stats["rem_open_loops_surfaced"] = int(self.stats.get("rem_open_loops_surfaced", 0)) + 1
                except Exception:
                    logger.debug("rem_recall_surface live recall hook failed", exc_info=True)
        messages = self.build_messages(user_text, context=ctx, mode=eff_mode, image_b64=image_b64, include_history=include_history)
        self.stats["requests"] += 1
        eff_surface = "chat_window" if str(ctx.surface).strip().lower() == "chat_window" else "bubble"
        has_cloud_key = bool(self._ordered_cloud_providers())
        cloud_err: Exception | None = None

        if not privacy_active and has_cloud_key:
            try:
                eff_effort_in = (
                    effort_override
                    if (effort_override is not None and str(effort_override).strip())
                    else (str(getattr(ctx, "effort_override", "") or "").strip() or None)
                )
                eff_effort = self._resolve_effective_effort(mode=eff_mode, effort_override=eff_effort_in)
                timeout_ov = max(self.config.chat_timeout_s, self.config.tutor_timeout_s if eff_mode == "tutor" else self.config.timeout_s) if eff_surface == "chat_window" else None
                eff_max_tok = (
                    int(max_tokens_override)
                    if max_tokens_override is not None
                    else self._resolve_turn_max_tokens(mode=eff_mode, surface=eff_surface)
                )
                used_provider, used_model, raw_text, _, _, p_tok, c_tok, hit_tok = await self._call_cloud_full(
                    messages,
                    mode=eff_mode,
                    timeout_override_s=timeout_ov,
                    effort_override=eff_effort,
                    max_tokens_override=eff_max_tok,
                    affect_modulation=eff_mod,
                    surface=eff_surface,
                    model_tier=model_tier,
                    persona_settings=getattr(ctx, "persona_settings", None),
                    provider_override=str(getattr(ctx, "provider_override", "") or "").strip() or None,
                    model_override=str(getattr(ctx, "model_override", "") or "").strip() or None,
                    key_lane=str(getattr(ctx, "key_lane", "") or "").strip() or None,
                    cancel_event=getattr(ctx, "cancel_event", None),
                )
                if not raw_text.strip() and self._last_finish_reason == "length":
                    parsed = {
                        "subvocal": "",
                        "mood": "grounded" if ctx.snark_locked else "chill",
                        "delay_seconds": 0.0,
                        "bubble": _TRUNCATED_NOTICE_CHAT,
                        "follow_up_mode": "none",
                        "memory_candidate": None,
                    }
                else:
                    parsed = parse_brain_response(raw_text, snark_locked=bool(ctx.snark_locked))
                    if self._last_finish_reason == "length" and "token limit" not in parsed["bubble"].lower() and "truncated" not in parsed["bubble"].lower():
                        parsed["bubble"] = f"{parsed['bubble']}\n\n_(truncated at token limit)_"
                try:
                    rem_guard_res = rem_claim_guard_synapse.verify_consolidated_reply(
                        parsed["bubble"],
                        problem=user_text,
                        context=ctx,
                        brain=self,
                        task_kind="coding" if eff_mode == "tutor" else "",
                        defer_unverified_rewrite=True,
                    )
                    if rem_guard_res.checked:
                        self.stats["rem_claim_guard_runs"] = int(self.stats.get("rem_claim_guard_runs", 0)) + 1
                    if rem_guard_res.timed_out:
                        self.stats["rem_claim_guard_timeouts"] = int(self.stats.get("rem_claim_guard_timeouts", 0)) + 1
                    if rem_guard_res.superseded_count:
                        self.stats["rem_claim_guard_superseded"] = (
                            int(self.stats.get("rem_claim_guard_superseded", 0)) + rem_guard_res.superseded_count
                        )
                    if rem_guard_res.mutated and rem_guard_res.reply:
                        parsed["bubble"] = rem_guard_res.reply
                except Exception as exc:
                    self.stats["rem_claim_guard_failures"] = int(self.stats.get("rem_claim_guard_failures", 0)) + 1
                    logger.warning("rem_claim_guard_synapse verification failed: %s", exc, exc_info=True)
                    if parsed["bubble"] and "[rem claim guard unavailable]" not in parsed["bubble"]:
                        parsed["bubble"] = f"{parsed['bubble']}\n\n[rem claim guard unavailable]"
                try:
                    verify_res = brain_cognition_recall_synapse.recall_into_verification(
                        self,
                        user_text=user_text,
                        draft_text=parsed["bubble"],
                        context=ctx,
                        mode=eff_mode,
                        thread_id=eff_tid,
                        finish_reason=self._last_finish_reason,
                    )
                    if verify_res.triggered and verify_res.adjusted_bubble:
                        parsed["bubble"] = verify_res.adjusted_bubble
                except Exception as exc:
                    self.stats["verification_failure"] = int(self.stats.get("verification_failure", 0)) + 1
                    logger.warning("brain_cognition_recall_synapse verification failed: %s", exc, exc_info=True)
                    if parsed["bubble"] and "[verification unavailable]" not in parsed["bubble"]:
                        parsed["bubble"] = f"{parsed['bubble']}\n\n[verification unavailable]"
                try:
                    guard_res = brain_claim_guard.verify_and_annotate_reply(
                        parsed["bubble"],
                        problem=user_text,
                        context=ctx,
                        brain=self,
                        thread_id=eff_tid,
                        task_kind="coding" if eff_mode == "tutor" else "",
                    )
                    if guard_res.checked:
                        self.stats["brain_claim_guard_runs"] = int(self.stats.get("brain_claim_guard_runs", 0)) + 1
                    if guard_res.falsified_count:
                        self.stats["brain_claim_guard_falsified"] = (
                            int(self.stats.get("brain_claim_guard_falsified", 0)) + guard_res.falsified_count
                        )
                    if guard_res.belief_rows_recorded:
                        self.stats["brain_claim_guard_belief_rows"] = (
                            int(self.stats.get("brain_claim_guard_belief_rows", 0)) + guard_res.belief_rows_recorded
                        )
                    if guard_res.mutated and guard_res.reply:
                        parsed["bubble"] = guard_res.reply
                except Exception as exc:
                    self.stats["brain_claim_guard_failures"] = int(self.stats.get("brain_claim_guard_failures", 0)) + 1
                    logger.warning("brain_claim_guard verification failed: %s", exc, exc_info=True)
                if parsed["bubble"] and include_history:
                    self._append_history_pair(str(user_text).strip(), parsed["bubble"], parsed.get("subvocal", ""), thread_id=eff_tid, speaker_label=cur_speaker)
                    self._turn_counts[eff_tid] = self._turn_counts.get(eff_tid, 0) + 1
                    self._maybe_schedule_context_compaction(eff_tid)
                if self._injected_autopsy_rule_ids:
                    try:
                        self._apply_autopsy_report(
                            failure_autopsy.record_and_prune(
                                prevented_rule_ids=[*self._injected_autopsy_rule_ids, "cloud_tools" if tools_required else "cloud_llm"],
                                engine=self._failure_autopsy,
                            )
                        )
                    except Exception:
                        logger.debug("failure_autopsy outcome credit failed in respond()", exc_info=True)
                return BrainResponse(
                    mood=parsed["mood"],
                    delay_seconds=0.0,
                    bubble=parsed["bubble"],
                    follow_up_mode=parsed["follow_up_mode"],
                    memory_candidate=parsed["memory_candidate"],
                    provider=used_provider,
                    model=used_model,
                    used_vision=bool(image_b64),
                    cache_hit_tokens=hit_tok,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    raw_text=raw_text,
                    reasoning_effort_used=self._last_effort_used or eff_effort,
                    finish_reason=self._last_finish_reason,
                    raw_provider=used_provider,
                    raw_model=used_model,
                    subvocal=str(parsed.get("subvocal", "") or ""),
                )
            except _TurnCancelledError as ce:
                return BrainResponse(
                    mood="grounded" if ctx.snark_locked else "chill",
                    delay_seconds=0.0,
                    bubble=ce.partial_text,
                    follow_up_mode="none",
                    provider=ce.provider or self.config.primary_provider,
                    model=ce.model,
                    prompt_tokens=ce.usage[0],
                    completion_tokens=ce.usage[1],
                    cache_hit_tokens=ce.usage[2],
                    cancelled=True,
                )
            except Exception as exc:
                cloud_err = exc
                logger.warning("Cloud LLM request failed (%s): %s", self._last_provider_used, self._scrub_secret(str(exc)))
                try:
                    self._apply_autopsy_report(
                        failure_autopsy.record_and_prune(
                            error=exc,
                            tool_name="cloud_tools" if tools_required else "cloud_llm",
                            engine=self._failure_autopsy,
                        )
                    )
                except Exception:
                    logger.debug("failure_autopsy.record_and_prune failed in respond()", exc_info=True)

        if not self._should_use_emergency_ollama(
            privacy_active=privacy_active,
            is_interactive_user_reply=is_user_reply,
            image_b64=image_b64,
            tools_required=tools_required,
            tools_executed=False,
            is_worker=False,
        ):
            if image_b64 is not None or tools_required:
                self.stats["ollama_blocked_agentic"] += 1
            return self._build_local_fallback_response(
                snark_locked=bool(ctx.snark_locked),
                privacy_active=privacy_active,
                tools_or_vision_blocked=(image_b64 is not None or tools_required) and not privacy_active,
                cloud_err=cloud_err,
                missing_api_key=(not privacy_active and not has_cloud_key),
                finish_reason=self._last_finish_reason if cloud_err is not None else "",
                raw_provider=self._last_provider_used if cloud_err is not None else "",
                raw_model=self._last_model_used if cloud_err is not None else "",
            )

        ollama_err: Exception | None = None
        try:
            raw_text = await self._call_ollama(messages, image_b64=image_b64, emergency=(self.config.local_fallback_policy == "emergency_only"))
            parsed = parse_brain_response(raw_text, snark_locked=bool(ctx.snark_locked))
            bubble = (
                f"[offline] {parsed['bubble']}"
                if (self.config.local_fallback_policy == "emergency_only" and not privacy_active)
                else parsed["bubble"]
            )
            if bubble and include_history:
                self._append_history_pair(str(user_text).strip(), bubble, thread_id=eff_tid, speaker_label=cur_speaker)
            if self._injected_autopsy_rule_ids:
                try:
                    self._apply_autopsy_report(
                        failure_autopsy.record_and_prune(
                            prevented_rule_ids=[*self._injected_autopsy_rule_ids, "ollama_fallback"],
                            engine=self._failure_autopsy,
                        )
                    )
                except Exception:
                    logger.debug("failure_autopsy outcome credit failed on ollama success", exc_info=True)
            return BrainResponse(
                mood=parsed["mood"],
                delay_seconds=0.0,
                bubble=bubble,
                follow_up_mode="none",
                provider="ollama",
                model=self.config.ollama_model,
                raw_text=raw_text,
                degraded_offline=True,
            )
        except Exception as exc:
            ollama_err = exc
            self.stats["ollama_failures"] += 1
            try:
                self._apply_autopsy_report(
                    failure_autopsy.record_and_prune(
                        error=exc,
                        tool_name="ollama_fallback",
                        engine=self._failure_autopsy,
                    )
                )
            except Exception:
                logger.debug("failure_autopsy.record_and_prune failed on ollama fallback", exc_info=True)
        return self._build_local_fallback_response(
            snark_locked=bool(ctx.snark_locked),
            privacy_active=privacy_active,
            tools_or_vision_blocked=False,
            ollama_err=ollama_err,
        )

    def _can_parallelize_call(
        self,
        tc: Mapping[str, Any],
        *,
        registry: ToolRegistry,
        eff_trust_mode: str,
        workspace_path: str,
        used_write_paths: set[str],
    ) -> tuple[bool, str, dict[str, Any], str | None]:
        """Determine whether `tc` can execute safely in parallel inside the current DAG wave."""
        fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
        tname = str(fn.get("name") or "").strip()
        if tname == "tool_expand":
            return False, tname, {}, None
        raw_args = str(fn.get("arguments") or "{}")
        try:
            pargs = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError:
            return False, tname, {}, None
        if not isinstance(pargs, dict):
            return False, tname, {}, None
        spec = registry.get(tname)
        if spec is None:
            return False, tname, pargs, None
        tier = registry.resolve_effective_tier(tname, pargs, trust_mode=eff_trust_mode)
        if tier == ToolTier.APPROVAL_REQUIRED or tier == ToolTier.BLOCKED:
            return False, tname, pargs, None
        # Any READ_ONLY call (including dynamic tier_resolver read-only calls & subagent_spawn) parallelizes.
        if tier == ToolTier.READ_ONLY:
            return True, tname, pargs, None
        # SAFE_WRITE file writes/edits parallelize when targeting strictly disjoint file paths!
        write_path = _extract_tool_target_path(tname, pargs, workspace_path)
        if write_path is not None and write_path not in used_write_paths:
            return True, tname, pargs, write_path
        return False, tname, pargs, None

    async def _run_tool_loop(
        self,
        *,
        messages: list[dict[str, Any]],
        user_text: str,
        context: BrainContext,
        mode: str,
        registry: ToolRegistry | None,
        tool_ctx: ToolContext | None,
        openai_tools: list[dict[str, Any]] | None,
        allow_tools: bool,
        is_user_reply: bool,
        is_worker: bool,
        scope: str,
        max_steps: int,
        max_calls: int,
        start_step: int,
        calls_used: int,
        initial_effort: str,
        initial_used_vision: bool,
        initial_used_dev_tools: bool,
        image_b64: str | None,
        on_tool_start: Callable[[str], None] | None,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_meta: Callable[[dict[str, Any]], None] | None = None,
        on_rag_trace: Callable[[dict[str, Any]], None] | None = None,
        initial_tool_traces: Sequence[Mapping[str, Any]] = (),
        pending_remaining_calls: Sequence[Mapping[str, Any]] = (),
        model_tier: str = "agent",
        token_optimizer: Any = None,
        opt_metrics: dict[str, int] | None = None,
    ) -> BrainResponse:
        eff_model_tier = str(model_tier or "agent").strip().lower()
        if eff_model_tier not in ("nano", "fast", "agent", "deep"):
            eff_model_tier = "agent"
        is_shade_scoped = bool(getattr(registry, "is_shade_scoped", False))
        chars_compressed_total = 0
        isolated_loop = bool(getattr(context, "isolate_from_kiri_persona", False) or getattr(context, "active_shade_id", "") or getattr(context, "system_prompt_override", ""))
        loop_speaker = str(getattr(context, "speaker_label", "") or "").strip() or (str(getattr(context, "active_shade_id", "") or "").strip() if isolated_loop else "Kiri")
        custom_p = _extract_custom_personalities(getattr(context, "persona_settings", None))
        eff_mod = context.affect_modulation if isolated_loop else _apply_personality_modulation(context.affect_modulation, context.personality, base_temp=self.config.banter_temperature, custom_personalities=custom_p)
        privacy_active = bool(self._privacy_mode or context.privacy_mode)
        eff_surface = "chat_window" if str(context.surface).strip().lower() == "chat_window" else "bubble"
        has_cloud_key = bool(
            self._ordered_cloud_providers(
                provider_override=str(getattr(context, "provider_override", "") or "").strip() or None,
                key_lane=str(getattr(context, "key_lane", "") or "").strip() or None,
            )
        )
        eff_trust_mode = normalize_trust_mode(
            getattr(context, "trust_mode", None) or (getattr(tool_ctx, "trust_mode", "full_auto") if tool_ctx is not None else "full_auto")
        )
        if tool_ctx is not None:
            tool_ctx.trust_mode = eff_trust_mode

        timeout_override_s: float | None = None
        if eff_surface == "chat_window":
            timeout_override_s = max(self.config.chat_timeout_s, self.config.tutor_timeout_s if mode == "tutor" else self.config.timeout_s)
        if is_worker:
            timeout_override_s = max(timeout_override_s or 0.0, self.config.worker_timeout_s, self.config.tutor_timeout_s, self.config.chat_timeout_s)

        current_effort = initial_effort
        effort_downgraded_on_400 = False
        used_vision = initial_used_vision
        used_dev_tools = initial_used_dev_tools
        tools_executed = calls_used > 0
        total_p_tok = 0
        total_c_tok = 0
        total_hit_tok = 0
        turn_read_tools: list[str] = []
        turn_tool_traces: list[dict[str, Any]] = [dict(t) for t in initial_tool_traces if isinstance(t, Mapping)]
        step_trajectory: list[dict[str, Any]] = []
        eff_tid = str(getattr(context, "thread_id", "default") or "default").strip() or "default"
        eff_ws = str(getattr(context, "workspace_path", "") or "").strip()
        self._ensure_thread_history(eff_tid)
        cancel_ev = getattr(context, "cancel_event", None)
        step_provider = self.config.primary_provider
        step_model = self._model_for_provider(step_provider, tier=eff_model_tier, persona_settings=getattr(context, "persona_settings", None))

        if privacy_active or not has_cloud_key:
            step0_intent = bool(allow_tools and openai_tools and not is_worker and is_user_reply and _looks_like_tool_request(user_text))
            if not self._should_use_emergency_ollama(
                privacy_active=privacy_active,
                is_interactive_user_reply=is_user_reply,
                image_b64=image_b64,
                tools_required=step0_intent,
                tools_executed=tools_executed,
                is_worker=is_worker,
            ):
                return self._build_local_fallback_response(
                    snark_locked=bool(context.snark_locked),
                    privacy_active=privacy_active,
                    tools_or_vision_blocked=(is_worker or image_b64 is not None or step0_intent) and not privacy_active,
                    missing_api_key=(not privacy_active and not has_cloud_key),
                )
            return await self.respond(user_text, context=context, mode=mode, image_b64=image_b64, is_user_reply=is_user_reply, tools_required=step0_intent, effort_override=current_effort)

        self.stats["tool_loops"] += 1
        eff_tools = openai_tools if (allow_tools and openai_tools) else None
        unlimited_steps = max_steps < 0
        unlimited_calls = max_calls < 0
        step_limit = max(start_step + 250, 250) if unlimited_steps else max_steps
        last_step_failures: list[str] = []

        async def _execute_one(tc_id: str, tool_name: str, parsed_args: dict[str, Any], args_prev: str) -> tuple[ToolResult, dict[str, Any]]:
            t0 = time.monotonic()
            assert registry is not None and tool_ctx is not None
            matched_avoid = self._failure_autopsy.check_tool_invocation(tool_name, parsed_args)
            if matched_avoid:
                hit_ids = [str(r.get("rule_id") or "") for r in matched_avoid if r.get("rule_id")]
                directive = str(matched_avoid[0].get("avoidance_directive") or "avoid repeated failure")
                blocked_res = ToolResult(
                    ok=False,
                    denied=True,
                    output=json.dumps({"ok": False, "blocked_by_avoidance_rule": True, "rules": hit_ids, "directive": directive}),
                    summary=f"blocked by avoidance rule ({hit_ids[0]})",
                )
                try:
                    self._apply_autopsy_report(
                        failure_autopsy.record_and_prune(prevented_rule_ids=hit_ids, engine=self._failure_autopsy),
                        blocked=1,
                    )
                except Exception:
                    logger.debug("failure_autopsy block credit failed", exc_info=True)
                return blocked_res, {
                    "trace_id": tc_id, "tool_name": tool_name, "status": "err",
                    "args_preview": args_prev, "summary": blocked_res.summary,
                    "output_preview": str(blocked_res.output)[:2000],
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            try:
                result: ToolResult = await registry.execute(tool_name, parsed_args, tool_ctx, approved=False, scope=scope)  # type: ignore[arg-type]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                safe_err = self._scrub_secret(f"{type(exc).__name__}: {exc}")
                result = ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": safe_err}),
                    summary=f"error ({type(exc).__name__})",
                )
            dur_ms = int((time.monotonic() - t0) * 1000)
            if not result.ok or result.denied:
                scrubbed_out = self._scrub_secret(str(result.output or ""))
                scrubbed_sum = self._scrub_secret(str(result.summary or ""))
                if scrubbed_out != result.output or scrubbed_sum != result.summary:
                    result = ToolResult(
                        ok=result.ok,
                        output=scrubbed_out,
                        summary=scrubbed_sum,
                        is_dev_tool=result.is_dev_tool,
                        image_b64=result.image_b64,
                        denied=result.denied,
                    )
                try:
                    err_text = str(result.output or result.summary or "tool failure")
                    self._apply_autopsy_report(
                        self._failure_autopsy.post_mortem(
                            tool_errors=[{"tool": tool_name, "error": err_text}],
                            tool_traces=[
                                replay_arena.ToolTrace(
                                    tool=tool_name,
                                    ok=False,
                                    denied=bool(result.denied),
                                    latency_ms=float(dur_ms),
                                    output_tokens=max(1, len(str(result.output or "").split())),
                                    summary=str(result.summary or err_text)[:200],
                                )
                            ],
                        )
                    )
                except Exception:
                    logger.debug("failure_autopsy.post_mortem failed on tool error", exc_info=True)
            else:
                try:
                    self._apply_autopsy_report(
                        failure_autopsy.record_and_prune(
                            prevented_rule_ids=[tool_name, *self._injected_autopsy_rule_ids],
                            engine=self._failure_autopsy,
                        )
                    )
                except Exception:
                    logger.debug("failure_autopsy prevention credit failed on tool ok", exc_info=True)
            trace = {
                "trace_id": tc_id,
                "tool_name": tool_name,
                "status": "ok" if result.ok else "err",
                "args_preview": args_prev,
                "summary": result.summary or ("ok" if result.ok else "error"),
                "output_preview": str(result.output or "")[:2000],
                "duration_ms": dur_ms,
            }
            return result, trace

        def _emit_tool_rag_start(tc_id: str, tname: str, pargs: Mapping[str, Any]) -> None:
            if tname not in _SELF_RAG_SEARCH_TOOLS:
                return
            is_mem = tname == "memory_search"
            q_val = _sanitize_single_line_untrusted(pargs.get("query") or pargs.get("category") or user_text, max_len=240)
            sc_val = "memory" if is_mem else (str(pargs.get("scope") or "all").strip() or "all")
            self._emit_rag_trace(
                event_type="retrieval_start",
                payload={
                    "trace_id": tc_id,
                    "thread_id": eff_tid,
                    "tool_name": tname,
                    "query": q_val,
                    "scope": sc_val,
                    "source_kind": "memory" if is_mem else "file",
                },
                tool_ctx=tool_ctx,
                on_rag_trace=on_rag_trace,
            )

        def _emit_tool_rag_result(tc_id: str, tname: str, pargs: Mapping[str, Any], result: ToolResult, dur_ms: int) -> None:
            if tname not in _SELF_RAG_SEARCH_TOOLS:
                return
            is_mem = tname == "memory_search"
            q_val = _sanitize_single_line_untrusted(pargs.get("query") or pargs.get("category") or user_text, max_len=240)
            sc_val = "memory" if is_mem else (str(pargs.get("scope") or "all").strip() or "all")
            if not result.ok:
                self._emit_rag_trace(
                    event_type="chunks_fetched",
                    payload={
                        "trace_id": tc_id,
                        "thread_id": eff_tid,
                        "tool_name": tname,
                        "query": q_val,
                        "scope": sc_val,
                        "source_kind": "memory" if is_mem else "file",
                        "hit_count": 0,
                        "duration_ms": max(0, int(dur_ms)),
                        "chunks": [],
                        "error": str(result.summary or "failed"),
                    },
                    tool_ctx=tool_ctx,
                    on_rag_trace=on_rag_trace,
                )
                return
            chunks = _extract_rag_chunks_from_tool_output(tname, result.output, default_scope=sc_val)
            self._emit_rag_trace(
                event_type="chunks_fetched",
                payload={
                    "trace_id": tc_id,
                    "thread_id": eff_tid,
                    "tool_name": tname,
                    "query": q_val,
                    "scope": sc_val,
                    "source_kind": "memory" if is_mem else "file",
                    "hit_count": len(chunks),
                    "duration_ms": max(0, int(dur_ms)),
                    "chunks": chunks[:8],
                },
                tool_ctx=tool_ctx,
                on_rag_trace=on_rag_trace,
            )
            if chunks:
                self._emit_rag_trace(
                    event_type="citation_ready",
                    payload={
                        "trace_id": tc_id,
                        "thread_id": eff_tid,
                        "tool_name": tname,
                        "query": q_val,
                        "scope": sc_val,
                        "source_kind": "memory" if is_mem else "file",
                        "citation_count": len(chunks),
                        "citations": chunks[:12],
                    },
                    tool_ctx=tool_ctx,
                    on_rag_trace=on_rag_trace,
                )

        async def _execute_tool_calls_wave(
            wave_calls: Sequence[Mapping[str, Any]],
            *,
            step_idx: int,
        ) -> tuple[BrainResponse | None, list[dict[str, Any]], list[tuple[str, str]], list[str]]:
            nonlocal calls_used, tools_executed, used_vision, used_dev_tools, current_effort, eff_tools, chars_compressed_total
            assert registry is not None and tool_ctx is not None
            trace_cb = getattr(tool_ctx, "on_tool_event", None)
            step_results: list[dict[str, Any]] = []
            pending_imgs: list[tuple[str, str]] = []
            failures_this_wave: list[str] = []
            n = len(wave_calls)
            consumed = [False] * n
            idx = 0

            while idx < n:
                if consumed[idx]:
                    idx += 1
                    continue
                if cancel_ev is not None and cancel_ev.is_set():
                    return (
                        BrainResponse(
                            mood="grounded" if context.snark_locked else "chill",
                            delay_seconds=0.0,
                            bubble="",
                            follow_up_mode="none",
                            provider=step_provider,
                            model=step_model,
                            used_vision=used_vision,
                            prompt_tokens=total_p_tok,
                            completion_tokens=total_c_tok,
                            cache_hit_tokens=total_hit_tok,
                            tool_calls_executed=calls_used,
                            used_dev_tools=used_dev_tools,
                            tool_traces=tuple(turn_tool_traces),
                            cancelled=True,
                        ),
                        step_results,
                        pending_imgs,
                        failures_this_wave,
                    )

                # Build maximal contiguous parallel DAG batch without mixing reads and writes or crossing barriers
                batch: list[tuple[int, str, str, dict[str, Any], str]] = []
                used_writes: set[str] = set()
                batch_is_write: bool | None = None
                probe_calls = calls_used
                for j in range(idx, n):
                    if consumed[j]:
                        continue
                    if (not unlimited_calls) and probe_calls >= max_calls:
                        break
                    can_par, p_name, p_args, w_path = self._can_parallelize_call(
                        wave_calls[j],
                        registry=registry,
                        eff_trust_mode=eff_trust_mode,
                        workspace_path=eff_ws,
                        used_write_paths=used_writes,
                    )
                    if not can_par:
                        break
                    is_write = w_path is not None
                    if batch_is_write is not None and is_write != batch_is_write:
                        break
                    batch_is_write = is_write
                    p_id = str(wave_calls[j].get("id") or f"call_{step_idx}_{j}")
                    if w_path is not None:
                        used_writes.add(w_path)
                    batch.append((j, p_id, p_name, p_args, sanitize_arguments_preview(p_args, max_len=160)))
                    probe_calls += 1

                if len(batch) >= 2:
                    for j, b_id, b_name, b_args, b_prev in batch:
                        consumed[j] = True
                        if callable(on_tool_start):
                            try:
                                on_tool_start(b_name)
                            except Exception:
                                pass
                        _emit_tool_rag_start(b_id, b_name, b_args)
                        if callable(trace_cb):
                            try:
                                trace_cb({"trace_id": b_id, "tool_name": b_name, "status": "running", "args_preview": b_prev, "summary": f"Running {b_name}...", "output_preview": "", "duration_ms": 0})
                            except Exception:
                                pass
                    calls_used += len(batch)
                    tools_executed = True
                    self.stats["tool_calls_executed"] += len(batch)
                    gathered = await asyncio.gather(*(_execute_one(b_id, b_name, b_args, b_prev) for _, b_id, b_name, b_args, b_prev in batch))
                    for (_, b_id, b_name, b_args, _), (result, trace_entry) in zip(batch, gathered):
                        turn_tool_traces.append(trace_entry)
                        _emit_tool_rag_result(b_id, b_name, b_args, result, int(trace_entry.get("duration_ms") or 0))
                        if callable(trace_cb):
                            try:
                                trace_cb(dict(trace_entry))
                            except Exception:
                                pass
                        spec_b = registry.get(b_name)
                        if result.ok and spec_b is not None and not spec_b.mutating:
                            turn_read_tools.append(b_name)
                        if not result.ok or result.denied:
                            failures_this_wave.append(f"{b_name} ({result.summary or 'failed'})")
                        if result.is_dev_tool:
                            used_dev_tools = True
                            if current_effort == "none":
                                current_effort = self.config.debug_reasoning_effort
                        if result.image_b64:
                            used_vision = True
                            pending_imgs.append((b_name, result.image_b64))
                        out_content = result.output
                        if token_optimizer is not None and hasattr(token_optimizer, "compress_tool_output"):
                            out_content, saved_c = token_optimizer.compress_tool_output(out_content, tool_name=b_name)
                            chars_compressed_total += saved_c
                            if opt_metrics is not None:
                                opt_metrics["chars_compressed"] = chars_compressed_total
                        tmsg = {"role": "tool", "tool_call_id": b_id, "content": out_content}
                        messages.append(tmsg)
                        step_results.append(tmsg)
                        step_trajectory.append({"role": "tool", "tool_call_id": b_id, "content": _compact_tool_output_for_history(result.output)})
                        if token_optimizer is not None and not is_shade_scoped and spec_b is not None and eff_tools is not None:
                            if not any((t.get("function") or {}).get("name") == b_name for t in eff_tools if isinstance(t, dict)):
                                eff_tools = sorted([*eff_tools, spec_b.to_openai_tool()], key=lambda t: str((t.get("function") or {}).get("name") or ""))
                    continue

                # Sequential single tool execution (handles malformed JSON, budget, APPROVAL_REQUIRED chaining)
                consumed[idx] = True
                tc = wave_calls[idx]
                tc_id = str(tc.get("id") or f"call_{step_idx}_{idx}")
                fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
                tool_name = str(fn.get("name") or "").strip()
                raw_args = str(fn.get("arguments") or "{}")

                if (not unlimited_calls) and calls_used >= max_calls:
                    tmsg = {"role": "tool", "tool_call_id": tc_id, "content": json.dumps({"ok": False, "error": f"Tool call budget ({max_calls}) reached."})}
                    messages.append(tmsg)
                    step_results.append(tmsg)
                    idx += 1
                    continue
                try:
                    parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError as exc:
                    tmsg = {"role": "tool", "tool_call_id": tc_id, "content": json.dumps({"ok": False, "error": f"Malformed JSON arguments ({exc.msg})."})}
                    messages.append(tmsg)
                    step_results.append(tmsg)
                    idx += 1
                    continue
                if not isinstance(parsed_args, dict):
                    tmsg = {"role": "tool", "tool_call_id": tc_id, "content": json.dumps({"ok": False, "error": "Tool arguments must be a JSON object."})}
                    messages.append(tmsg)
                    step_results.append(tmsg)
                    idx += 1
                    continue

                if tool_name == "tool_expand" and token_optimizer is not None and not is_shade_scoped and hasattr(token_optimizer, "expand_pack_tools"):
                    pack_arg = str(parsed_args.get("pack") or "all").strip().lower()
                    eff_tools, unlocked = token_optimizer.expand_pack_tools(
                        pack_arg,
                        registry,
                        existing_tools=eff_tools,
                        scope=scope,
                    )
                    calls_used += 1
                    tools_executed = True
                    self.stats["tool_calls_executed"] += 1
                    exp_out = json.dumps({"ok": True, "pack": pack_arg, "unlocked": unlocked}, ensure_ascii=False)
                    exp_trace = {
                        "trace_id": tc_id,
                        "tool_name": "tool_expand",
                        "status": "ok",
                        "args_preview": sanitize_arguments_preview(parsed_args, max_len=160),
                        "summary": f"expanded pack {pack_arg} ({len(unlocked)} unlocked)",
                        "output_preview": exp_out[:2000],
                        "duration_ms": 0,
                    }
                    turn_tool_traces.append(exp_trace)
                    if callable(trace_cb):
                        try:
                            trace_cb(dict(exp_trace))
                        except Exception:
                            pass
                    tmsg = {"role": "tool", "tool_call_id": tc_id, "content": exp_out}
                    messages.append(tmsg)
                    step_results.append(tmsg)
                    step_trajectory.append({"role": "tool", "tool_call_id": tc_id, "content": exp_out})
                    idx += 1
                    continue

                tier = registry.resolve_effective_tier(tool_name, parsed_args, trust_mode=eff_trust_mode)
                if tier == ToolTier.APPROVAL_REQUIRED:
                    pre_fail = await registry.check_preconditions(tool_name, parsed_args, tool_ctx)
                    if pre_fail is not None:
                        calls_used += 1
                        tools_executed = True
                        failures_this_wave.append(f"{tool_name} ({self._scrub_secret(pre_fail.summary or 'precondition failed')})")
                        tmsg = {"role": "tool", "tool_call_id": tc_id, "content": self._scrub_secret(pre_fail.output)}
                        messages.append(tmsg)
                        step_results.append(tmsg)
                        idx += 1
                        continue
                if tier == ToolTier.APPROVAL_REQUIRED and scope == "chat":
                    now_mono = self._monotonic_clock()
                    preview = sanitize_arguments_preview(parsed_args)
                    remaining = [wave_calls[k] for k in range(n) if not consumed[k]]
                    pending = PendingApproval(
                        tool_name=tool_name,
                        arguments=parsed_args,
                        sanitized_preview=preview,
                        tool_call_id=tc_id,
                        created_ts=now_mono,
                        expires_at=now_mono + 600.0,
                        continuation_messages=list(messages),
                        prior_tool_results=list(step_results),
                        remaining_tool_calls=remaining,
                        step_index=step_idx,
                        calls_used=calls_used,
                        user_text=user_text,
                        mode=mode,
                        surface=eff_surface,
                        reasoning_effort=current_effort,
                        used_vision=used_vision,
                        used_dev_tools=used_dev_tools,
                        image_b64=image_b64,
                        thread_id=eff_tid,
                        workspace_path=eff_ws,
                        provider_override=str(getattr(context, "provider_override", "") or "").strip() or None,
                        model_override=str(getattr(context, "model_override", "") or "").strip() or None,
                        effort_override=str(getattr(context, "effort_override", "") or "").strip() or None,
                        context_refs=tuple(getattr(context, "context_refs", ()) or ()),
                        attachments=tuple(getattr(context, "attachments", ()) or ()),
                        stream_mode=bool(getattr(context, "stream_mode", True)),
                        active_shade_id=str(getattr(context, "active_shade_id", "") or ""),
                        system_prompt_override=str(getattr(context, "system_prompt_override", "") or ""),
                        isolate_from_kiri_persona=bool(getattr(context, "isolate_from_kiri_persona", False)),
                        speaker_label=str(getattr(context, "speaker_label", "") or ""),
                    )
                    return (
                        BrainResponse(
                            mood="grounded" if context.snark_locked else "copilot",
                            delay_seconds=0.0,
                            bubble=f"Approval needed to run `{tool_name}` ({preview}). Approve to run or deny to cancel.",
                            follow_up_mode="none",
                            provider=step_provider,
                            model=step_model,
                            used_vision=used_vision,
                            prompt_tokens=total_p_tok,
                            completion_tokens=total_c_tok,
                            cache_hit_tokens=total_hit_tok,
                            pending_approval=pending,
                            tool_calls_executed=calls_used,
                            used_dev_tools=used_dev_tools,
                            reasoning_effort_used=self._last_effort_used or current_effort,
                            tool_traces=tuple(turn_tool_traces),
                        ),
                        step_results,
                        pending_imgs,
                        failures_this_wave,
                    )

                args_prev = sanitize_arguments_preview(parsed_args, max_len=160)
                if callable(on_tool_start):
                    try:
                        on_tool_start(tool_name)
                    except Exception:
                        pass
                _emit_tool_rag_start(tc_id, tool_name, parsed_args)
                if callable(trace_cb):
                    try:
                        trace_cb({"trace_id": tc_id, "tool_name": tool_name, "status": "running", "args_preview": args_prev, "summary": f"Running {tool_name}...", "output_preview": "", "duration_ms": 0})
                    except Exception:
                        pass
                calls_used += 1
                tools_executed = True
                self.stats["tool_calls_executed"] += 1
                result, trace_entry = await _execute_one(tc_id, tool_name, parsed_args, args_prev)
                turn_tool_traces.append(trace_entry)
                _emit_tool_rag_result(tc_id, tool_name, parsed_args, result, int(trace_entry.get("duration_ms") or 0))
                if callable(trace_cb):
                    try:
                        trace_cb(dict(trace_entry))
                    except Exception:
                        pass
                spec_exec = registry.get(tool_name)
                if result.ok and spec_exec is not None and not spec_exec.mutating:
                    turn_read_tools.append(tool_name)
                if not result.ok or result.denied:
                    failures_this_wave.append(f"{tool_name} ({result.summary or 'failed'})")
                if result.is_dev_tool:
                    used_dev_tools = True
                    if current_effort == "none" and not effort_downgraded_on_400:
                        current_effort = self.config.debug_reasoning_effort
                if result.image_b64:
                    used_vision = True
                    pending_imgs.append((tool_name, result.image_b64))
                out_content = result.output
                if token_optimizer is not None:
                    if not is_shade_scoped and tool_name == "tool_expand" and result.ok and hasattr(token_optimizer, "expand_pack_tools"):
                        pack_arg = str(parsed_args.get("pack") or "all")
                        eff_tools, unlocked = token_optimizer.expand_pack_tools(
                            pack_arg,
                            registry,
                            existing_tools=eff_tools,
                            scope=scope,
                        )
                        out_content = json.dumps({"ok": True, "pack": pack_arg, "unlocked": unlocked}, ensure_ascii=False)
                    else:
                        if not is_shade_scoped and spec_exec is not None and eff_tools is not None:
                            if not any((t.get("function") or {}).get("name") == tool_name for t in eff_tools if isinstance(t, dict)):
                                eff_tools = sorted([*eff_tools, spec_exec.to_openai_tool()], key=lambda t: str((t.get("function") or {}).get("name") or ""))
                        if hasattr(token_optimizer, "compress_tool_output"):
                            out_content, saved_c = token_optimizer.compress_tool_output(out_content, tool_name=tool_name)
                            chars_compressed_total += saved_c
                            if opt_metrics is not None:
                                opt_metrics["chars_compressed"] = chars_compressed_total
                tmsg = {"role": "tool", "tool_call_id": tc_id, "content": out_content}
                messages.append(tmsg)
                step_results.append(tmsg)
                step_trajectory.append({"role": "tool", "tool_call_id": tc_id, "content": _compact_tool_output_for_history(result.output)})
                idx += 1

            return None, step_results, pending_imgs, failures_this_wave

        # Finish any pending chained calls left over from `resume_after_approval` before starting the next LLM step
        if pending_remaining_calls and registry is not None and tool_ctx is not None:
            pause_resp, _, rem_imgs, rem_fails = await _execute_tool_calls_wave(pending_remaining_calls, step_idx=max(0, start_step - 1))
            if pause_resp is not None:
                return pause_resp
            last_step_failures = rem_fails
            for tname, img_b64 in rem_imgs:
                messages.append({"role": "user", "content": [{"type": "text", "text": f"[IMAGE FROM {tname}]"}, {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}]})

        for step in range(start_step, step_limit + 1):
            if cancel_ev is not None and cancel_ev.is_set():
                return BrainResponse(
                    mood="grounded" if context.snark_locked else "chill",
                    delay_seconds=0.0,
                    bubble="",
                    follow_up_mode="none",
                    provider=step_provider,
                    model=step_model,
                    used_vision=used_vision,
                    prompt_tokens=total_p_tok,
                    completion_tokens=total_c_tok,
                    cache_hit_tokens=total_hit_tok,
                    tool_calls_executed=calls_used,
                    used_dev_tools=used_dev_tools,
                    tool_traces=tuple(turn_tool_traces),
                    cancelled=True,
                )
            calls_exhausted = (not unlimited_calls) and (calls_used >= max_calls)
            budget_exhausted = bool(eff_tools and (step >= step_limit or calls_exhausted))
            step_tools = eff_tools if (allow_tools and eff_tools) else None
            tool_choice: str | dict[str, Any] | None = (
                "none" if (budget_exhausted and step_tools) else ("auto" if step_tools else ("none" if (not allow_tools and openai_tools) else None))
            )
            if step > 0:
                self._compact_stale_tool_messages(messages, thread_id=eff_tid)
            step_messages = messages
            if budget_exhausted and tools_executed:
                step_messages = [*messages, {"role": "user", "content": _TOOL_BUDGET_SYNTHESIS_NOTE}]

            try:
                step_provider, step_model, content, tool_calls, reasoning_content, p_tok, c_tok, hit_tok = await self._call_cloud_full(
                    step_messages,
                    mode=mode,
                    timeout_override_s=timeout_override_s,
                    effort_override=current_effort,
                    max_tokens_override=self._resolve_turn_max_tokens(mode=mode, surface=eff_surface, is_worker=is_worker),
                    tools=step_tools,
                    tool_choice=tool_choice,
                    allow_json_mode=False,
                    affect_modulation=None if is_worker else eff_mod,
                    surface=eff_surface,
                    is_worker=is_worker,
                    model_tier=eff_model_tier,
                    persona_settings=getattr(context, "persona_settings", None),
                    provider_override=str(getattr(context, "provider_override", "") or "").strip() or None,
                    model_override=str(getattr(context, "model_override", "") or "").strip() or None,
                    key_lane=str(getattr(context, "key_lane", "") or "").strip() or None,
                    stream_mode=bool(getattr(context, "stream_mode", False)) and (callable(on_text_delta) or callable(on_reasoning_delta)),
                    on_text_delta=on_text_delta if bool(getattr(context, "stream_mode", False)) else None,
                    on_reasoning_delta=on_reasoning_delta if bool(getattr(context, "stream_mode", False)) else None,
                    on_meta=on_meta if (bool(getattr(context, "stream_mode", False)) and not is_worker) else None,
                    cancel_event=cancel_ev,
                )
                total_p_tok += p_tok
                total_c_tok += c_tok
                total_hit_tok += hit_tok
            except _TurnCancelledError as ce:
                return BrainResponse(
                    mood="grounded" if context.snark_locked else "chill",
                    delay_seconds=0.0,
                    bubble=ce.partial_text,
                    follow_up_mode="none",
                    provider=ce.provider or step_provider,
                    model=ce.model or step_model,
                    used_vision=used_vision,
                    prompt_tokens=total_p_tok + ce.usage[0],
                    completion_tokens=total_c_tok + ce.usage[1],
                    cache_hit_tokens=total_hit_tok + ce.usage[2],
                    tool_calls_executed=calls_used,
                    used_dev_tools=used_dev_tools,
                    tool_traces=tuple(turn_tool_traces),
                    cancelled=True,
                )
            except Exception as exc:
                # DeepSeek reasoning_content HTTP 400 recovery: downgrade effort to "none" and retry once
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response is not None
                    and exc.response.status_code == 400
                    and current_effort != "none"
                    and "reasoning" in (exc.response.text or "").lower()
                ):
                    current_effort = "none"
                    effort_downgraded_on_400 = True
                    try:
                        step_provider, step_model, content, tool_calls, reasoning_content, p_tok, c_tok, hit_tok = await self._call_cloud_full(
                            step_messages,
                            mode=mode,
                            timeout_override_s=timeout_override_s,
                            effort_override="none",
                            max_tokens_override=self._resolve_turn_max_tokens(mode=mode, surface=eff_surface, is_worker=is_worker),
                            tools=step_tools,
                            tool_choice=tool_choice,
                            allow_json_mode=False,
                            affect_modulation=None if is_worker else eff_mod,
                            surface=eff_surface,
                            is_worker=is_worker,
                            model_tier=eff_model_tier,
                            persona_settings=getattr(context, "persona_settings", None),
                            provider_override=str(getattr(context, "provider_override", "") or "").strip() or None,
                            model_override=str(getattr(context, "model_override", "") or "").strip() or None,
                            key_lane=str(getattr(context, "key_lane", "") or "").strip() or None,
                            stream_mode=bool(getattr(context, "stream_mode", False)) and (callable(on_text_delta) or callable(on_reasoning_delta)),
                            on_text_delta=on_text_delta if bool(getattr(context, "stream_mode", False)) else None,
                            on_reasoning_delta=on_reasoning_delta if bool(getattr(context, "stream_mode", False)) else None,
                            on_meta=on_meta if (bool(getattr(context, "stream_mode", False)) and not is_worker) else None,
                            cancel_event=cancel_ev,
                        )
                        total_p_tok += p_tok
                        total_c_tok += c_tok
                        total_hit_tok += hit_tok
                    except _TurnCancelledError as ce:
                        return BrainResponse(
                            mood="grounded" if context.snark_locked else "chill",
                            delay_seconds=0.0,
                            bubble=ce.partial_text,
                            follow_up_mode="none",
                            provider=ce.provider or step_provider,
                            model=ce.model or step_model,
                            used_vision=used_vision,
                            prompt_tokens=total_p_tok + ce.usage[0],
                            completion_tokens=total_c_tok + ce.usage[1],
                            cache_hit_tokens=total_hit_tok + ce.usage[2],
                            tool_calls_executed=calls_used,
                            used_dev_tools=used_dev_tools,
                            tool_traces=tuple(turn_tool_traces),
                            cancelled=True,
                        )
                    except Exception as retry_exc:
                        exc = retry_exc
                    else:
                        exc = None  # type: ignore[assignment]
                # Upstream VLM image safety-screening HTTP 5xx recovery: strip image_url parts and retry once text-only
                if (
                    exc is not None
                    and self._is_vlm_safety_screening_error(exc)
                    and self._messages_have_image_url(step_messages)
                ):
                    stripped_step, removed_imgs = self._strip_image_url_parts(step_messages)
                    if removed_imgs > 0:
                        logger.warning(
                            "Upstream VLM safety screening unavailable; retrying text-only after omitting %d image(s).",
                            removed_imgs,
                        )
                        messages, _ = self._strip_image_url_parts(messages)
                        step_messages = stripped_step
                        used_vision = False
                        try:
                            step_provider, step_model, content, tool_calls, reasoning_content, p_tok, c_tok, hit_tok = await self._call_cloud_full(
                                step_messages,
                                mode=mode,
                                timeout_override_s=timeout_override_s,
                                effort_override=current_effort,
                                max_tokens_override=self._resolve_turn_max_tokens(mode=mode, surface=eff_surface, is_worker=is_worker),
                                tools=step_tools,
                                tool_choice=tool_choice,
                                allow_json_mode=False,
                                affect_modulation=None if is_worker else eff_mod,
                                surface=eff_surface,
                                is_worker=is_worker,
                                model_tier=eff_model_tier,
                                persona_settings=getattr(context, "persona_settings", None),
                                provider_override=str(getattr(context, "provider_override", "") or "").strip() or None,
                                model_override=str(getattr(context, "model_override", "") or "").strip() or None,
                                key_lane=str(getattr(context, "key_lane", "") or "").strip() or None,
                                stream_mode=bool(getattr(context, "stream_mode", False)) and (callable(on_text_delta) or callable(on_reasoning_delta)),
                                on_text_delta=on_text_delta if bool(getattr(context, "stream_mode", False)) else None,
                                on_reasoning_delta=on_reasoning_delta if bool(getattr(context, "stream_mode", False)) else None,
                                on_meta=on_meta if (bool(getattr(context, "stream_mode", False)) and not is_worker) else None,
                                cancel_event=cancel_ev,
                            )
                            total_p_tok += p_tok
                            total_c_tok += c_tok
                            total_hit_tok += hit_tok
                        except _TurnCancelledError as ce:
                            return BrainResponse(
                                mood="grounded" if context.snark_locked else "chill",
                                delay_seconds=0.0,
                                bubble=ce.partial_text,
                                follow_up_mode="none",
                                provider=ce.provider or step_provider,
                                model=ce.model or step_model,
                                used_vision=used_vision,
                                prompt_tokens=total_p_tok + ce.usage[0],
                                completion_tokens=total_c_tok + ce.usage[1],
                                cache_hit_tokens=total_hit_tok + ce.usage[2],
                                tool_calls_executed=calls_used,
                                used_dev_tools=used_dev_tools,
                                tool_traces=tuple(turn_tool_traces),
                                cancelled=True,
                            )
                        except Exception as retry_exc:
                            exc = retry_exc
                        else:
                            exc = None  # type: ignore[assignment]
                if exc is not None:
                    logger.warning("Cloud agent loop failed (%s) at step=%d: %s", self._last_provider_used, step, self._scrub_secret(str(exc)))
                    step0_needs_tools = bool(step == 0 and allow_tools and _looks_like_tool_request(user_text))
                    if step0_needs_tools:
                        self.stats["ollama_blocked_agentic"] += 1
                    if (
                        step == 0
                        and not tools_executed
                        and not step0_needs_tools
                        and self._should_use_emergency_ollama(
                            privacy_active=privacy_active,
                            is_interactive_user_reply=is_user_reply,
                            image_b64=image_b64,
                            tools_required=False,
                            tools_executed=False,
                            is_worker=is_worker,
                        )
                    ):
                        try:
                            raw_text = await self._call_ollama(
                                messages,
                                image_b64=None,
                                emergency=(self.config.local_fallback_policy == "emergency_only"),
                            )
                            parsed_ol = parse_brain_response(raw_text, snark_locked=bool(context.snark_locked))
                            bubble_ol = (
                                f"[offline] {parsed_ol['bubble']}"
                                if (self.config.local_fallback_policy == "emergency_only" and not privacy_active)
                                else parsed_ol["bubble"]
                            )
                            if bubble_ol and not is_worker:
                                self._append_history_pair(str(user_text).strip(), bubble_ol, thread_id=eff_tid, speaker_label=loop_speaker)
                            return BrainResponse(
                                mood=parsed_ol["mood"],
                                delay_seconds=0.0,
                                bubble=bubble_ol,
                                follow_up_mode="none",
                                provider="ollama",
                                model=self.config.ollama_model,
                                raw_text=raw_text,
                                degraded_offline=True,
                            )
                        except Exception as ol_exc:
                            self.stats["ollama_failures"] += 1
                            return self._build_local_fallback_response(
                                snark_locked=bool(context.snark_locked),
                                privacy_active=privacy_active,
                                tools_or_vision_blocked=False,
                                cloud_err=exc,
                                ollama_err=ol_exc,
                                finish_reason=self._last_finish_reason,
                                raw_provider=self._last_provider_used,
                                raw_model=self._last_model_used,
                                prompt_tokens=total_p_tok + self._last_tokens[0],
                                completion_tokens=total_c_tok + self._last_tokens[1],
                                cache_hit_tokens=total_hit_tok + self._last_tokens[2],
                            )
                    return self._build_local_fallback_response(
                        snark_locked=bool(context.snark_locked),
                        privacy_active=privacy_active,
                        tools_or_vision_blocked=True,
                        cloud_err=exc,
                        finish_reason=self._last_finish_reason,
                        raw_provider=self._last_provider_used,
                        raw_model=self._last_model_used,
                        prompt_tokens=total_p_tok + self._last_tokens[0],
                        completion_tokens=total_c_tok + self._last_tokens[1],
                        cache_hit_tokens=total_hit_tok + self._last_tokens[2],
                    )

            if not tool_calls or not allow_tools or registry is None or tool_ctx is None or step >= step_limit or budget_exhausted:
                eff_content = _strip_leaked_tool_markup(content)
                if not eff_content:
                    if self._last_finish_reason == "degenerate_loop":
                        return BrainResponse(
                            mood="grounded" if context.snark_locked else ("copilot" if is_worker else "chill"),
                            delay_seconds=0.0,
                            bubble="",
                            follow_up_mode="none",
                            provider=step_provider,
                            model=step_model,
                            used_vision=used_vision,
                            prompt_tokens=total_p_tok,
                            completion_tokens=total_c_tok,
                            cache_hit_tokens=total_hit_tok,
                            tool_calls_executed=calls_used,
                            used_dev_tools=used_dev_tools,
                            tool_traces=tuple(turn_tool_traces),
                            error="Stream aborted after detecting degenerate repetition loop",
                            error_kind="degenerate_loop",
                            finish_reason="degenerate_loop",
                        )
                    if self._last_finish_reason == "length":
                        eff_content = _TRUNCATED_NOTICE_WORKER if is_worker else _TRUNCATED_NOTICE_CHAT
                    elif budget_exhausted or tools_executed:
                        eff_content = _TOOL_BUDGET_EMPTY_FALLBACK
                    else:
                        return self._build_local_fallback_response(
                            snark_locked=bool(context.snark_locked),
                            privacy_active=privacy_active,
                            tools_or_vision_blocked=bool(tools_executed or image_b64 is not None),
                            cloud_err=ValueError(f"{step_provider.capitalize()} returned empty content"),
                            finish_reason=self._last_finish_reason,
                            raw_provider=step_provider,
                            raw_model=step_model,
                            prompt_tokens=total_p_tok,
                            completion_tokens=total_c_tok,
                            cache_hit_tokens=total_hit_tok,
                        )
                try:
                    parsed = parse_brain_response(eff_content, snark_locked=bool(context.snark_locked), default_mood="copilot" if is_worker else "chill")
                except ValueError as parse_exc:
                    if self._last_finish_reason == "length":
                        parsed = {
                            "subvocal": "",
                            "mood": "grounded" if context.snark_locked else ("copilot" if is_worker else "chill"),
                            "delay_seconds": 0.0,
                            "bubble": _TRUNCATED_NOTICE_WORKER if is_worker else _TRUNCATED_NOTICE_CHAT,
                            "follow_up_mode": "none",
                            "memory_candidate": None,
                        }
                    else:
                        return self._build_local_fallback_response(
                            snark_locked=bool(context.snark_locked),
                            privacy_active=privacy_active,
                            tools_or_vision_blocked=bool(tools_executed or image_b64 is not None),
                            cloud_err=parse_exc,
                            finish_reason=self._last_finish_reason,
                            raw_provider=step_provider,
                            raw_model=step_model,
                            prompt_tokens=total_p_tok,
                            completion_tokens=total_c_tok,
                            cache_hit_tokens=total_hit_tok,
                        )
                bubble_out = parsed["bubble"]
                if self._last_finish_reason == "length" and "token limit" not in bubble_out.lower():
                    bubble_out = f"{bubble_out}\n\n_(truncated at token limit)_"
                # Only mention unrecovered tool failures from the FINAL tool wave (never recovered intermediate errors)
                if not is_worker and last_step_failures:
                    low_b = bubble_out.lower()
                    if not any(w in low_b for w in ("fail", "error", "denied", "couldn't", "could not", "unable")):
                        bubble_out = f"{bubble_out}\n\nNote: final tool step reported: {'; '.join(last_step_failures[:3])}"
                if bubble_out and not is_worker:
                    self._append_history_pair(str(user_text).strip(), bubble_out, parsed.get("subvocal", ""), thread_id=eff_tid, tool_trajectory=step_trajectory, speaker_label=loop_speaker)
                    self._turn_counts[eff_tid] = self._turn_counts.get(eff_tid, 0) + 1
                    self._maybe_schedule_context_compaction(eff_tid, memory=getattr(tool_ctx, "memory", None))
                return BrainResponse(
                    mood=parsed["mood"],
                    delay_seconds=0.0,
                    bubble=bubble_out,
                    follow_up_mode=parsed["follow_up_mode"],
                    memory_candidate=parsed["memory_candidate"],
                    provider=step_provider,
                    model=step_model,
                    used_vision=used_vision,
                    cache_hit_tokens=total_hit_tok,
                    prompt_tokens=total_p_tok,
                    completion_tokens=total_c_tok,
                    raw_text=content,
                    tool_calls_executed=calls_used,
                    used_dev_tools=used_dev_tools,
                    reasoning_effort_used=self._last_effort_used or current_effort,
                    subvocal=str(reasoning_content or parsed.get("subvocal") or ""),
                    finish_reason=self._last_finish_reason,
                    raw_provider=step_provider,
                    raw_model=step_model,
                    turn_tool_failures=tuple(last_step_failures),
                    turn_read_tools=tuple(dict.fromkeys(turn_read_tools)),
                    tool_traces=tuple(turn_tool_traces),
                )

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": content or "", "tool_calls": tool_calls}
            if reasoning_content is not None:
                assistant_msg["reasoning_content"] = reasoning_content
            messages.append(assistant_msg)
            step_trajectory.append({"role": "assistant", "content": content or "", "tool_calls": [dict(tc) for tc in tool_calls]})

            pause_resp, _, pending_imgs, wave_fails = await _execute_tool_calls_wave(tool_calls, step_idx=step)
            if pause_resp is not None:
                return pause_resp
            last_step_failures = wave_fails
            for tname, img_b64 in pending_imgs:
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"[IMAGE FROM {tname}]"},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                        ],
                    }
                )

        return self._build_local_fallback_response(
            snark_locked=bool(context.snark_locked),
            privacy_active=privacy_active,
            tools_or_vision_blocked=True,
            error_kind="loop_exhausted",
            error_detail=f"Tool loop hit max_steps={max_steps} without a final response.",
        )

    def run_tool_evolution_hook(self, registry: ToolRegistry | None, tool_ctx: ToolContext | None = None, *, force: bool = False) -> dict[str, Any] | None:
        if self._tool_evolution_checked and not force:
            return self._last_tool_evolution_report
        env_on = os.environ.get("KIRI_TOOL_EVOLUTION_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
        if not (bool(getattr(self.config, "tool_evolution_enabled", False)) or env_on):
            self._tool_evolution_checked = True
            return None
        from core.tools.evolution.registry import run_brain_tool_evolution_hook
        sk_mgr = getattr(tool_ctx, "skill_manager", None) if tool_ctx is not None else None
        self._last_tool_evolution_report = run_brain_tool_evolution_hook(enabled=True, registry=registry, skill_manager=sk_mgr)
        self._tool_evolution_checked = True
        return self._last_tool_evolution_report

    async def respond_with_tools(
        self,
        user_text: str,
        *,
        context: BrainContext | None = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        mode: str = "banter",
        image_b64: str | None = None,
        allow_tools: bool = True,
        is_user_reply: bool = True,
        is_worker: bool = False,
        scope: str = "chat",
        max_steps: int | None = None,
        max_calls: int | None = None,
        effort_override: str | None = None,
        on_tool_start: Callable[[str], None] | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_meta: Callable[[dict[str, Any]], None] | None = None,
        on_rag_trace: Callable[[dict[str, Any]], None] | None = None,
        model_tier: str | None = None,
    ) -> BrainResponse:
        ctx = context or BrainContext()
        user_supplied_refs = tuple(getattr(ctx, "context_refs", ()) or ())
        eff_tid = str(getattr(ctx, "thread_id", "default") or "default").strip() or "default"
        if not is_worker and tool_ctx is not None and getattr(tool_ctx, "memory", None) is not None:
            self.ensure_thread_rehydrated(tool_ctx.memory, eff_tid)
        self._ensure_thread_history(eff_tid)
        eff_mode = "tutor" if str(mode).strip().lower() == "tutor" else "banter"
        ctx_effort = str(getattr(ctx, "effort_override", "") or "").strip().lower() or None
        eff_effort = self._resolve_effective_effort(mode=eff_mode, effort_override=effort_override if effort_override is not None else ctx_effort)

        # Auto-match triggered skills on Turn 0 when skill_manager is attached and caller didn't pre-populate
        if not ctx.triggered_skills and tool_ctx is not None:
            sk_mgr = getattr(tool_ctx, "skill_manager", None)
            if sk_mgr is not None and hasattr(sk_mgr, "match_triggered_skills"):
                try:
                    matched = sk_mgr.match_triggered_skills(user_text)
                    if matched:
                        ctx = replace(ctx, triggered_skills=tuple(matched))
                except Exception:
                    pass
        if allow_tools and registry is not None and not self._tool_evolution_checked:
            evo_report = self.run_tool_evolution_hook(registry, tool_ctx)
            if evo_report is not None and callable(on_meta):
                try:
                    on_meta({"tool_evolution": evo_report})
                except Exception:
                    pass

        # Pre-hydrate @codebase / @docs semantic RAG & @file context refs concurrently off the event loop
        if ctx.context_refs:
            st = getattr(tool_ctx, "state", None) if tool_ctx is not None else None
            idxr = getattr(st, "indexer", None) if st is not None else None
            has_idxr = idxr is not None and hasattr(idxr, "search")
            ws_eff = str(getattr(ctx, "workspace_path", "") or (getattr(tool_ctx, "active_workspace_path", "") if tool_ctx is not None else "") or "").strip()

            explicit_file_ranges: dict[str, list[tuple[int, int]]] = {}
            rag_scopes_ordered: list[str] = []
            rag_scope_seen: set[str] = set()
            file_ref_indices: list[tuple[int, str]] = []
            for idx_r, raw_ref in enumerate(ctx.context_refs):
                ref_s = str(raw_ref or "").strip()
                if not ref_s:
                    continue
                r_low = ref_s.lower()
                if has_idxr and r_low in ("@codebase", "codebase", "@docs", "docs"):
                    scope_val = "docs" if "docs" in r_low else "workspace"
                    if scope_val not in rag_scope_seen:
                        rag_scope_seen.add(scope_val)
                        rag_scopes_ordered.append(scope_val)
                    continue
                parsed_f = _parse_file_context_ref(ref_s, workspace_path=ws_eff)
                if parsed_f is not None:
                    fp_obj, f_sl, f_el = parsed_f
                    try:
                        fp_key = os.path.normcase(str(fp_obj.resolve()))
                    except (OSError, ValueError):
                        fp_key = os.path.normcase(str(fp_obj))
                    explicit_file_ranges.setdefault(fp_key, []).append((f_sl, f_el))
                    file_ref_indices.append((idx_r, ref_s))

            pre_trace_id = ""
            rag_t0 = 0.0
            rag_query_clean = _sanitize_single_line_untrusted(user_text, max_len=240)
            gather_coros: list[Awaitable[Any]] = []
            if has_idxr:
                if rag_scopes_ordered:
                    pre_trace_id = self._next_rag_trace_id(eff_tid)
                    rag_t0 = self._monotonic_clock()
                    self._emit_rag_trace(
                        event_type="retrieval_start",
                        payload={
                            "trace_id": pre_trace_id,
                            "thread_id": eff_tid,
                            "query": rag_query_clean,
                            "scope": ",".join(rag_scopes_ordered),
                            "scopes": list(rag_scopes_ordered),
                            "source_kind": "codebase" if "workspace" in rag_scopes_ordered else "docs",
                        },
                        tool_ctx=tool_ctx,
                        on_rag_trace=on_rag_trace,
                    )
                for scope_val in rag_scopes_ordered:
                    gather_coros.append(
                        self.retrieve_context(
                            user_text,
                            indexer=idxr,
                            scope=scope_val,
                            workspace_path=ws_eff or None,
                            top_k=5,
                        )
                    )
            for _idx_r, ref_s in file_ref_indices:
                gather_coros.append(asyncio.to_thread(_hydrate_context_ref, ref_s, workspace_path=ws_eff))

            if gather_coros:
                gather_results = await asyncio.gather(*gather_coros, return_exceptions=True)
                n_rag = len(rag_scopes_ordered) if has_idxr else 0
                rag_hits_by_scope: dict[str, list[Any] | None] = {}
                rag_cache_hit_types: list[str] = []
                for i, scope_val in enumerate(rag_scopes_ordered if has_idxr else ()):
                    res = gather_results[i]
                    if not isinstance(res, BaseException) and isinstance(res, tuple) and len(res) == 2:
                        scope_hits, lookup_res = res
                        rag_hits_by_scope[scope_val] = scope_hits if scope_hits else None
                        rag_cache_hit_types.append(str(getattr(lookup_res, "hit_type", "miss") or "miss"))
                    else:
                        rag_hits_by_scope[scope_val] = None
                hydrated_files_by_idx: dict[int, str] = {}
                for j, (idx_r, _ref_s) in enumerate(file_ref_indices):
                    res = gather_results[n_rag + j]
                    if not isinstance(res, BaseException) and isinstance(res, str) and res.startswith("<context_file"):
                        hydrated_files_by_idx[idx_r] = res

                new_refs: list[str] = []
                emitted_rag_scopes: set[str] = set()
                seen_rag_ranges: dict[str, list[tuple[int, int]]] = {}
                seen_rag_snippets: set[tuple[str, str]] = set()
                accepted_rag_chunks: list[dict[str, Any]] = []
                changed_refs = False

                for idx_r, ref in enumerate(ctx.context_refs):
                    ref_s = str(ref)
                    r_low = ref_s.strip().lower()
                    if has_idxr and r_low in ("@codebase", "codebase", "@docs", "docs"):
                        scope_val = "docs" if "docs" in r_low else "workspace"
                        if scope_val in emitted_rag_scopes:
                            changed_refs = True
                            continue
                        emitted_rag_scopes.add(scope_val)
                        hits = rag_hits_by_scope.get(scope_val)
                        if hits:
                            header = f"[RAG {r_low} matches]"
                            lines = [header]
                            block_len = len(header)
                            for h in hits:
                                if not isinstance(h, Mapping):
                                    continue
                                fp = str(h.get("file_path", "") or "")
                                try:
                                    fp_key = os.path.normcase(str(Path(fp).resolve())) if fp else ""
                                except OSError:
                                    fp_key = os.path.normcase(fp)
                                sym = str(h.get("symbol", "") or "")
                                sl = int(h.get("start_line", 1) or 1)
                                el = int(h.get("end_line", sl) or sl)
                                snippet = str(h.get("content", "") or "")[:600].strip()
                                if fp_key:
                                    # Skip if completely covered by an explicit @file ref
                                    if any(fs <= sl and el <= fe for fs, fe in explicit_file_ranges.get(fp_key, ())):
                                        continue
                                    # Skip if overlapping >=50% with an already-included RAG hit in the same file
                                    is_dup_overlap = False
                                    for ps, pe in seen_rag_ranges.get(fp_key, ()):
                                        overlap = max(0, min(el, pe) - max(sl, ps) + 1)
                                        min_span = max(1, min(el - sl + 1, pe - ps + 1))
                                        if (overlap / min_span) >= 0.5:
                                            is_dup_overlap = True
                                            break
                                    if is_dup_overlap:
                                        continue
                                snip_key = (fp_key, snippet)
                                if snippet and snip_key in seen_rag_snippets:
                                    continue
                                hdr = f"{fp}:{sl}-{el}" + (f" ({sym})" if sym else "")
                                entry = f"- {hdr}\n{snippet}"
                                if block_len + len(entry) + 1 > _MAX_RAG_BLOCK_CHARS:
                                    if len(lines) == 1:
                                        avail = max(0, _MAX_RAG_BLOCK_CHARS - block_len - len(hdr) - 8)
                                        if avail > 0:
                                            lines.append(f"- {hdr}\n{snippet[:avail].rstrip()}...")
                                            accepted_rag_chunks.append(
                                                _normalize_rag_chunk(
                                                    h,
                                                    idx=len(accepted_rag_chunks) + 1,
                                                    source_type="file",
                                                    default_scope=scope_val,
                                                )
                                            )
                                    break
                                lines.append(entry)
                                block_len += len(entry) + 1
                                accepted_rag_chunks.append(
                                    _normalize_rag_chunk(
                                        h,
                                        idx=len(accepted_rag_chunks) + 1,
                                        source_type="file",
                                        default_scope=scope_val,
                                    )
                                )
                                if fp_key:
                                    seen_rag_ranges.setdefault(fp_key, []).append((sl, el))
                                if snippet:
                                    seen_rag_snippets.add(snip_key)
                            changed_refs = True
                            if len(lines) > 1:
                                new_refs.append("\n".join(lines))
                            continue
                    if idx_r in hydrated_files_by_idx:
                        new_refs.append(hydrated_files_by_idx[idx_r])
                        changed_refs = True
                        continue
                    new_refs.append(ref_s)
                if changed_refs:
                    ctx = replace(ctx, context_refs=tuple(new_refs))
                if pre_trace_id:
                    rag_dur_ms = max(0, int((self._monotonic_clock() - rag_t0) * 1000))
                    scope_label = ",".join(rag_scopes_ordered)
                    cache_hit = bool(rag_cache_hit_types) and all(ht in ("exact", "semantic") for ht in rag_cache_hit_types)
                    if rag_cache_hit_types and all(ht == "exact" for ht in rag_cache_hit_types):
                        cache_mode = "exact"
                    elif rag_cache_hit_types and all(ht == "semantic" for ht in rag_cache_hit_types):
                        cache_mode = "semantic"
                    elif any(ht in ("exact", "semantic") for ht in rag_cache_hit_types):
                        cache_mode = "mixed"
                    else:
                        cache_mode = "miss"
                    self._emit_rag_trace(
                        event_type="chunks_fetched",
                        payload={
                            "trace_id": pre_trace_id,
                            "thread_id": eff_tid,
                            "query": rag_query_clean,
                            "scope": scope_label,
                            "source_kind": "file",
                            "hit_count": len(accepted_rag_chunks),
                            "duration_ms": rag_dur_ms,
                            "chunks": accepted_rag_chunks[:8],
                            "cache_hit": cache_hit,
                            "cache_mode": cache_mode,
                        },
                        tool_ctx=tool_ctx,
                        on_rag_trace=on_rag_trace,
                    )
                    if accepted_rag_chunks:
                        self._emit_rag_trace(
                            event_type="citation_ready",
                            payload={
                                "trace_id": pre_trace_id,
                                "thread_id": eff_tid,
                                "query": rag_query_clean,
                                "scope": scope_label,
                                "source_kind": "file",
                                "citation_count": len(accepted_rag_chunks),
                                "citations": accepted_rag_chunks[:12],
                            },
                            tool_ctx=tool_ctx,
                            on_rag_trace=on_rag_trace,
                        )

        # Turn-0 recalled long-term memories trace emission
        if not is_worker and getattr(ctx, "retrieved_memories", ()):
            mem_chunks = _parse_retrieved_memory_chunks(ctx.retrieved_memories)
            if mem_chunks:
                mem_trace_id = self._next_rag_trace_id(eff_tid)
                mem_query_clean = _sanitize_single_line_untrusted(user_text, max_len=240)
                self._emit_rag_trace(
                    event_type="retrieval_start",
                    payload={
                        "trace_id": mem_trace_id,
                        "thread_id": eff_tid,
                        "query": mem_query_clean,
                        "scope": "memory",
                        "source_kind": "memory",
                    },
                    tool_ctx=tool_ctx,
                    on_rag_trace=on_rag_trace,
                )
                self._emit_rag_trace(
                    event_type="chunks_fetched",
                    payload={
                        "trace_id": mem_trace_id,
                        "thread_id": eff_tid,
                        "query": mem_query_clean,
                        "scope": "memory",
                        "source_kind": "memory",
                        "hit_count": len(mem_chunks),
                        "duration_ms": 0,
                        "chunks": mem_chunks[:8],
                    },
                    tool_ctx=tool_ctx,
                    on_rag_trace=on_rag_trace,
                )
                self._emit_rag_trace(
                    event_type="citation_ready",
                    payload={
                        "trace_id": mem_trace_id,
                        "thread_id": eff_tid,
                        "query": mem_query_clean,
                        "scope": "memory",
                        "source_kind": "memory",
                        "citation_count": len(mem_chunks),
                        "citations": mem_chunks[:12],
                    },
                    tool_ctx=tool_ctx,
                    on_rag_trace=on_rag_trace,
                )

        # Turn-0 Self-Learning Experience & Knowledge Graph injection when ExperienceEngine is attached
        isolated_turn = bool(getattr(ctx, "isolate_from_kiri_persona", False) or getattr(ctx, "active_shade_id", "") or getattr(ctx, "system_prompt_override", ""))
        if getattr(ctx, "active_shade_id", "") and getattr(ctx, "shade_memory_enabled", None) is not False:
            ctx = self._hydrate_shade_memory_context(ctx, tool_ctx=tool_ctx)
        exp_engine = getattr(getattr(tool_ctx, "state", None), "experience_engine", None) if tool_ctx is not None else None
        exp_ws_scope = str(getattr(ctx, "workspace_path", "") or (getattr(tool_ctx, "active_workspace_path", "") if tool_ctx is not None else "") or "global").strip() or "global"
        if exp_engine is not None and not is_worker and not isolated_turn and hasattr(exp_engine, "get_turn_context_block"):
            try:
                exp_block = exp_engine.get_turn_context_block(user_text, workspace_scope=exp_ws_scope)
                if exp_block:
                    ctx = replace(ctx, context_refs=(*ctx.context_refs, exp_block))
            except Exception:
                pass

        # Turn-0 Celestia Prompt Evolver Champion Directive + User Twin + Vagus Nerve injection (non-fatal)
        turn_state = getattr(tool_ctx, "state", None) if tool_ctx is not None else None
        evolver = getattr(turn_state, "prompt_evolver", None) if turn_state is not None else None
        user_twin = getattr(turn_state, "user_twin", None) if turn_state is not None else None
        active_t_kind = "general"
        classified_task_kind: str | None = None
        active_genome_id: int | None = None
        if not is_worker and not isolated_turn:
            try:
                from core.router_intel import classify_task_kind

                classified_task_kind = classify_task_kind(user_text)
                active_t_kind = classified_task_kind
            except Exception:
                classified_task_kind = "general"
                active_t_kind = "general"

        if user_twin is not None and not is_worker and not isolated_turn:
            if hasattr(user_twin, "observe_user_turn"):
                try:
                    await user_twin.observe_user_turn(
                        user_text,
                        thread_id=eff_tid,
                        workspace_path="" if exp_ws_scope == "global" else exp_ws_scope,
                    )
                except Exception:
                    pass
            if hasattr(user_twin, "get_turn_directive"):
                try:
                    twin_dir = str(user_twin.get_turn_directive(active_t_kind) or "").strip()
                    if twin_dir:
                        ctx = replace(ctx, context_refs=(*ctx.context_refs, twin_dir))
                except Exception:
                    pass

        if evolver is not None and not is_worker and not isolated_turn and hasattr(evolver, "get_champion"):
            try:
                champ_obj = evolver.get_champion(active_t_kind)
                if isinstance(champ_obj, Mapping):
                    active_genome_id = int(champ_obj.get("id") or 0) or None
                    directive = str(champ_obj.get("prompt_text") or "").strip()
                else:
                    directive = str(evolver.get_active_directive(active_t_kind) or "").strip()
                if directive:
                    ctx = replace(ctx, context_refs=(*ctx.context_refs, f"[ACTIVE CHAMPION DIRECTIVE ({active_t_kind})]\n{directive}"))
            except Exception:
                pass
        elif evolver is not None and not is_worker and not isolated_turn and hasattr(evolver, "get_active_directive"):
            try:
                directive = str(evolver.get_active_directive(active_t_kind) or "").strip()
                if directive:
                    ctx = replace(ctx, context_refs=(*ctx.context_refs, f"[ACTIVE CHAMPION DIRECTIVE ({active_t_kind})]\n{directive}"))
            except Exception:
                pass

        # Vagus Nerve: additive interoceptive compute & precision modulation
        aff_eng = getattr(turn_state, "affect_engine", None) if turn_state is not None else None
        steward_eng = getattr(turn_state, "steward_engine", None) if turn_state is not None else None
        if aff_eng is not None and not is_worker and not isolated_turn and hasattr(aff_eng, "compute_vagus_modulation"):
            try:
                err_streak = int(steward_eng.recent_error_streak()) if (steward_eng is not None and hasattr(steward_eng, "recent_error_streak")) else 0
                vagus = aff_eng.compute_vagus_modulation(
                    struggle=0.65 if (ctx.frustration_active or err_streak >= 3) else 0.0,
                    late_night=bool(ctx.late_night),
                    error_streak=err_streak,
                    frustration_active=bool(ctx.frustration_active),
                )
                if vagus.regime != "baseline":
                    if vagus.directive:
                        ctx = replace(ctx, context_refs=(*ctx.context_refs, f"[VAGUS NEUROMODULATION ({vagus.regime})]\n{vagus.directive}"))
                    base_mod = ctx.affect_modulation
                    base_temp = float(base_mod.temperature) if base_mod is not None else float(self.config.banter_temperature)
                    base_top_p = float(base_mod.top_p) if base_mod is not None else 0.92
                    ctx = replace(
                        ctx,
                        affect_modulation=AffectInferenceModulation(
                            temperature=round(max(0.25, min(1.15, base_temp + float(vagus.temp_offset))), 4),
                            top_p=base_top_p,
                        ),
                    )
                    if (
                        vagus.min_effort == "high"
                        and effort_override is None
                        and not ctx_effort
                        and eff_effort in ("", "none", "minimal", "low", "medium")
                    ):
                        eff_effort = "high"
            except Exception:
                pass

        messages = self.build_messages(user_text, context=ctx, mode=eff_mode, image_b64=image_b64, include_history=not is_worker)
        self.stats["requests"] += 1
        all_openai_tools = registry.get_openai_tools(scope=scope) if (allow_tools and registry is not None) else None  # type: ignore[arg-type]
        openai_tools = all_openai_tools
        is_shade_scoped = bool(getattr(registry, "is_shade_scoped", False)) if registry is not None else False
        eff_model_tier = str(model_tier or "agent").strip().lower() if model_tier else "agent"
        opt_state = getattr(tool_ctx, "state", None) if tool_ctx is not None else None
        tok_opt = getattr(opt_state, "token_optimizer", None) if opt_state is not None else None
        opt_active = bool(tok_opt is not None and getattr(tok_opt, "enabled", False) and not getattr(ctx, "model_override", ""))
        opt_tools_total = len(all_openai_tools) if isinstance(all_openai_tools, list) else 0
        opt_tools_sent = opt_tools_total
        opt_routing_meta: dict[str, Any] | None = None
        if opt_active and not is_worker:
            try:
                has_img_att_cls = any(
                    isinstance(a, Mapping) and (str(a.get("kind") or "").lower() == "image" or str(a.get("mime") or "").lower().startswith("image/"))
                    for a in (getattr(ctx, "attachments", ()) or ())
                )
                gov = getattr(opt_state, "compute_governor", None) if opt_state is not None else None
                synth_source = getattr(ctx, "synthesis_source_code", None) or getattr(ctx, "source_code", None)
                synth_entry = getattr(ctx, "synthesis_entry_func", None) or getattr(ctx, "entry_func", None)
                synth_cases = getattr(ctx, "synthesis_test_cases", None) or getattr(ctx, "test_cases", None)
                if not synth_source and "```" in user_text:
                    _py_fence = re.search(r"```(?:python|py)\s*\n(.*?)```", user_text, re.DOTALL | re.IGNORECASE)
                    if _py_fence:
                        synth_source = _py_fence.group(1)
                opt_routing_meta = tok_opt.optimize(
                    user_text,
                    has_attachments=bool(image_b64) or has_img_att_cls or bool(getattr(ctx, "attachments", ())),
                    context_refs=user_supplied_refs,
                    governor=gov,
                    source_code=synth_source,
                    entry_func=synth_entry,
                    test_cases=synth_cases,
                )
                if not model_tier:
                    eff_model_tier = str(opt_routing_meta.get("effective_tier") or "agent")
                if allow_tools and registry is not None and not is_shade_scoped:
                    scoped_tools, _scope_meta = tok_opt.select_scoped_tools(
                        user_text,
                        registry,
                        scope=scope,
                        needs_tools=bool(opt_routing_meta.get("needs_tools", True)),
                    )
                    openai_tools = scoped_tools
                    opt_tools_sent = len(scoped_tools)
            except Exception:
                logger.debug("TokenOptimizer classification skipped", exc_info=True)
        elif opt_active and is_worker and allow_tools and registry is not None and not is_shade_scoped:
            try:
                scoped_tools, _scope_meta = tok_opt.select_scoped_tools(
                    user_text,
                    registry,
                    scope=scope,
                    needs_tools=True,
                )
                openai_tools = scoped_tools
                opt_tools_sent = len(scoped_tools)
            except Exception:
                pass
        raw_steps = int(max_steps if max_steps is not None else self.config.max_tool_steps)
        raw_calls = int(max_calls if max_calls is not None else self.config.max_tool_calls_per_turn)
        eff_max_steps = -1 if raw_steps < 0 else max(1, raw_steps)
        eff_max_calls = -1 if raw_calls < 0 else max(1, raw_calls)
        has_img_att = any(
            isinstance(a, Mapping) and (str(a.get("kind") or "").lower() == "image" or str(a.get("mime") or "").lower().startswith("image/"))
            for a in (getattr(ctx, "attachments", ()) or ())
        )
        _turn_t0 = time.monotonic()
        opt_metrics: dict[str, int] = {
            "chars_compressed": int(((opt_routing_meta or {}).get("synthesis") or {}).get("chars_saved") or 0)
        }
        resp = await self._run_tool_loop(
            messages=messages,
            user_text=user_text,
            context=ctx,
            mode=eff_mode,
            registry=registry,
            tool_ctx=tool_ctx,
            openai_tools=openai_tools,
            allow_tools=allow_tools,
            is_user_reply=is_user_reply,
            is_worker=is_worker,
            scope=scope,
            max_steps=eff_max_steps,
            max_calls=eff_max_calls,
            start_step=0,
            calls_used=0,
            initial_effort=eff_effort,
            initial_used_vision=bool(image_b64) or has_img_att,
            initial_used_dev_tools=False,
            image_b64=image_b64,
            on_tool_start=on_tool_start,
            on_text_delta=on_text_delta,
            on_reasoning_delta=on_reasoning_delta,
            on_meta=on_meta,
            on_rag_trace=on_rag_trace,
            model_tier=eff_model_tier,
            token_optimizer=tok_opt if opt_active else None,
            opt_metrics=opt_metrics if opt_active else None,
        )
        if opt_active and not is_worker and hasattr(tok_opt, "record_turn_routing"):
            try:
                prov_used = str(getattr(resp, "raw_provider", "") or getattr(resp, "provider", "") or self.config.primary_provider)
                mod_used = str(getattr(resp, "raw_model", "") or getattr(resp, "model", "") or "")
                baseline_mod = self._model_for_provider(prov_used, tier="agent", persona_settings=getattr(ctx, "persona_settings", None))
                tok_opt.record_turn_routing(
                    provider=prov_used,
                    chosen_tier=eff_model_tier,
                    chosen_model=mod_used,
                    baseline_model=baseline_mod,
                    tools_total=opt_tools_total,
                    tools_sent=opt_tools_sent,
                    chars_compressed=int(opt_metrics.get("chars_compressed", 0) or 0),
                )
            except Exception:
                pass
        # Post-turn zero-LLM experience distillation (learned fixes, procedural playbooks, entity graph)
        if exp_engine is not None and not is_worker and not isolated_turn and getattr(resp, "tool_traces", ()) and hasattr(exp_engine, "distill_turn_experience"):
            try:
                exp_engine.distill_turn_experience(
                    user_text,
                    list(resp.tool_traces),
                    str(resp.bubble or ""),
                    workspace_scope=exp_ws_scope,
                )
            except Exception:
                pass
        # Post-turn Counterfactual User Twin file/response snapshot for implicit behavioral delta tracking
        if user_twin is not None and not is_worker and not isolated_turn and hasattr(user_twin, "record_assistant_turn"):
            try:
                user_twin.record_assistant_turn(
                    thread_id=eff_tid,
                    domain=active_t_kind,
                    genome_id=active_genome_id,
                    assistant_text=str(getattr(resp, "bubble", "") or ""),
                    tool_traces=tuple(getattr(resp, "tool_traces", ()) or ()),
                    workspace_path="" if exp_ws_scope == "global" else exp_ws_scope,
                )
            except Exception:
                pass
        # Post-turn routing & cost telemetry recording (non-fatal)
        tel_engine = getattr(getattr(tool_ctx, "state", None), "telemetry_engine", None) if tool_ctx is not None else None
        if tel_engine is not None and hasattr(tel_engine, "record_turn"):
            try:
                if classified_task_kind is None:
                    from core.router_intel import classify_task_kind

                    classified_task_kind = classify_task_kind(user_text)

                elapsed_ms = (time.monotonic() - _turn_t0) * 1000.0
                tel_engine.record_turn(
                    str(getattr(resp, "raw_provider", "") or getattr(resp, "provider", "") or "unknown"),
                    str(getattr(resp, "raw_model", "") or getattr(resp, "model", "") or ""),
                    task_kind=classified_task_kind,
                    ttft_ms=elapsed_ms * 0.25,
                    total_ms=elapsed_ms,
                    input_tokens=int(getattr(resp, "prompt_tokens", 0) or 0),
                    cached_tokens=int(getattr(resp, "cache_hit_tokens", 0) or 0),
                    output_tokens=int(getattr(resp, "completion_tokens", 0) or 0),
                    ok=not bool(getattr(resp, "error", "") or getattr(resp, "error_kind", "")),
                    error_kind=str(getattr(resp, "error_kind", "") or ""),
                )
            except Exception:
                pass
        return resp

    async def resume_after_approval(
        self,
        pending: PendingApproval,
        *,
        context: BrainContext,
        registry: ToolRegistry,
        tool_ctx: ToolContext,
        on_tool_start: Callable[[str], None] | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_meta: Callable[[dict[str, Any]], None] | None = None,
    ) -> BrainResponse:
        """Execute an approved PendingApproval call and chain any remaining calls (including secondary approvals)."""
        p_tid = str(getattr(pending, "thread_id", "default") or "default").strip() or "default"
        c_tid = str(getattr(context, "thread_id", "default") or "default").strip() or "default"
        eff_tid = p_tid if (c_tid == "default" and p_tid != "default") else c_tid
        eff_context = replace(
            context,
            thread_id=eff_tid,
            workspace_path=getattr(context, "workspace_path", "") or str(getattr(pending, "workspace_path", "") or ""),
            provider_override=getattr(context, "provider_override", "") or str(getattr(pending, "provider_override", "") or ""),
            model_override=getattr(context, "model_override", "") or str(getattr(pending, "model_override", "") or ""),
            effort_override=getattr(context, "effort_override", "") or str(getattr(pending, "effort_override", "") or ""),
            context_refs=getattr(context, "context_refs", ()) or tuple(getattr(pending, "context_refs", ()) or ()),
            attachments=getattr(context, "attachments", ()) or tuple(getattr(pending, "attachments", ()) or ()),
            stream_mode=bool(getattr(context, "stream_mode", False) or ((callable(on_text_delta) or callable(on_reasoning_delta)) and bool(getattr(pending, "stream_mode", True)))),
        )
        if tool_ctx is not None and hasattr(tool_ctx, "thread_id"):
            tool_ctx.thread_id = eff_tid

        shade_id = str(getattr(pending, "active_shade_id", "") or getattr(context, "active_shade_id", "") or "").strip()
        hp_inst = getattr(getattr(tool_ctx, "state", None), "heavenly_principles", None) if tool_ctx is not None else None
        eff_registry: Any = registry
        eff_model_tier = "agent"
        shade_meta: dict[str, Any] | None = None
        if shade_id and hp_inst is not None:
            try:
                p_sys = str(getattr(pending, "system_prompt_override", "") or getattr(context, "system_prompt_override", "") or "").strip()
                if not p_sys and hasattr(hp_inst, "compile_entity_system_prompt"):
                    p_sys = hp_inst.compile_entity_system_prompt(shade_id)
                if shade_id == "heavenly_principles":
                    eff_model_tier = "agent"
                    shade_meta = hp_inst.build_shade_meta("heavenly_principles", tier="agent", mode="sovereign_solo")
                    eff_registry = hp_inst.build_sovereign_registry(registry) if hasattr(hp_inst, "build_sovereign_registry") else registry
                    eff_context = replace(
                        eff_context,
                        active_shade_id="heavenly_principles",
                        system_prompt_override=p_sys,
                        isolate_from_kiri_persona=True,
                        speaker_label="The Heavenly Principles",
                    )
                else:
                    shade_snap = hp_inst.get_shade(shade_id)
                    eff_registry = hp_inst.build_scoped_registry(shade_id, registry)
                    eff_model_tier = str(shade_snap.get("current_tier") or "agent")
                    shade_meta = hp_inst.build_shade_meta(shade_id, tier=eff_model_tier, mode="solo")
                    eff_context = replace(
                        eff_context,
                        active_shade_id=shade_id,
                        system_prompt_override=p_sys,
                        isolate_from_kiri_persona=True,
                        speaker_label=f"{shade_snap['name']} ({shade_snap['title']})",
                    )
            except Exception as exc:
                logger.warning("Failed restoring Shade scope for %s in resume_after_approval: %s", shade_id, self._scrub_secret(str(exc)))
                return BrainResponse(
                    mood="grounded" if context.snark_locked else "chill",
                    delay_seconds=0.0,
                    bubble=f"Blocked `{pending.tool_name}`: could not restore Shade authority scope for '{shade_id}'.",
                    follow_up_mode="none",
                    provider=self.config.primary_provider,
                    model=self._model_for_provider(self.config.primary_provider, tier=eff_model_tier),
                    error=self._scrub_secret(f"Failed restoring Shade scope for {shade_id}: {type(exc).__name__}: {exc}"),
                    error_kind="authority_error",
                )

        messages = list(pending.continuation_messages)
        calls_used = int(pending.calls_used) + 1
        self.stats["tool_calls_executed"] += 1
        if callable(on_tool_start):
            try:
                on_tool_start(pending.tool_name)
            except Exception:
                pass
        trace_cb = getattr(tool_ctx, "on_tool_event", None)
        args_prev = sanitize_arguments_preview(pending.arguments, max_len=160)
        if callable(trace_cb):
            try:
                trace_cb({"trace_id": pending.tool_call_id, "tool_name": pending.tool_name, "status": "running", "args_preview": args_prev, "summary": f"Running {pending.tool_name}...", "output_preview": "", "duration_ms": 0})
            except Exception:
                pass
        t0 = time.monotonic()
        try:
            approved_res = await eff_registry.execute(pending.tool_name, pending.arguments, tool_ctx, approved=True, scope="chat")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe_err = self._scrub_secret(f"{type(exc).__name__}: {exc}")
            approved_res = ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": safe_err}),
                summary=f"error ({type(exc).__name__})",
            )
        app_trace = {
            "trace_id": pending.tool_call_id,
            "tool_name": pending.tool_name,
            "status": "ok" if approved_res.ok else "err",
            "args_preview": args_prev,
            "summary": approved_res.summary or ("ok" if approved_res.ok else "error"),
            "output_preview": str(approved_res.output or "")[:2000],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
        if callable(trace_cb):
            try:
                trace_cb(dict(app_trace))
            except Exception:
                pass
        messages.append({"role": "tool", "tool_call_id": pending.tool_call_id, "content": approved_res.output})
        if approved_res.image_b64:
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"[IMAGE FROM {pending.tool_name}]"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{approved_res.image_b64}"}},
                    ],
                }
            )
        raw_calls = int(self.config.max_tool_calls_per_turn)
        raw_steps = int(self.config.max_tool_steps)
        resp = await self._run_tool_loop(
            messages=messages,
            user_text=pending.user_text,
            context=eff_context,
            mode=pending.mode,
            registry=eff_registry,
            tool_ctx=tool_ctx,
            openai_tools=eff_registry.get_openai_tools(scope="chat"),
            allow_tools=True,
            is_user_reply=True,
            is_worker=False,
            scope="chat",
            max_steps=-1 if raw_steps < 0 else max(1, raw_steps),
            max_calls=-1 if raw_calls < 0 else max(1, raw_calls),
            start_step=int(pending.step_index) + 1,
            calls_used=calls_used,
            initial_effort=eff_context.effort_override or pending.reasoning_effort or self.config.banter_reasoning_effort,
            initial_used_vision=bool(pending.used_vision or approved_res.image_b64),
            initial_used_dev_tools=bool(pending.used_dev_tools or approved_res.is_dev_tool),
            image_b64=pending.image_b64,
            on_tool_start=on_tool_start,
            on_text_delta=on_text_delta,
            on_reasoning_delta=on_reasoning_delta,
            on_meta=on_meta,
            initial_tool_traces=[app_trace],
            pending_remaining_calls=list(pending.remaining_tool_calls or ()),
            model_tier=eff_model_tier,
        )
        if shade_id and hp_inst is not None:
            try:
                ok_out = not bool(getattr(resp, "error", "") or getattr(resp, "error_kind", ""))
                hp_inst.record_shade_outcome(
                    shade_id,
                    ok=ok_out,
                    summary=f"Approved call completed: {pending.tool_name}" if ok_out else "",
                    error_kind=str(getattr(resp, "error_kind", "") or ""),
                    error_text=str(getattr(resp, "error", "") or ""),
                )
            except Exception:
                pass
            if shade_meta is not None:
                resp = replace(resp, shade_meta=shade_meta)
        return resp

    async def generate_autonomous_quip(
        self,
        prompt_text: str,
        *,
        context: BrainContext | None = None,
        memory: Any | None = None,
        timeout_s: float | None = None,
    ) -> BrainResponse | None:
        ctx = context or BrainContext()
        can_ok, _ = self.can_attempt_autonomous_quip(state_privacy_mode=ctx.privacy_mode, memory=memory)
        if not can_ok or not self._ordered_cloud_providers():
            self.stats["autonomous_fallbacks"] += 1
            return None
        eff_timeout = _parse_finite_float(
            self.config.autonomous_timeout_s if timeout_s is None else timeout_s,
            _parse_finite_float(self.config.autonomous_timeout_s, 5.0, min_val=0.05),
            min_val=0.05,
        )
        messages = self.build_messages(prompt_text, context=ctx, mode="banter", include_history=False)
        self._autonomous_inflight += 1
        self.stats["autonomous_requests"] += 1
        try:
            used_provider, used_model, raw_text, _, _, p_tok, c_tok, hit_tok = await asyncio.wait_for(
                self._call_cloud_full(
                    messages,
                    mode="banter",
                    timeout_override_s=eff_timeout,
                    effort_override="none",
                    max_tokens_override=192 if int(self.config.banter_max_tokens) <= 0 else min(192, int(self.config.banter_max_tokens)),
                    surface="bubble",
                    model_tier="fast",
                    persona_settings=getattr(ctx, "persona_settings", None),
                ),
                timeout=eff_timeout,
            )
            parsed = parse_brain_response(raw_text, snark_locked=bool(ctx.snark_locked))
            self._autonomous_quips_used += 1
            if memory is not None:
                today = self._current_date_str()
                try:
                    await asyncio.to_thread(lambda: (memory.set_meta("autonomous_quips_date", today), memory.set_meta("autonomous_quips_used", str(self._autonomous_quips_used))))
                except Exception:
                    pass
            self.stats["autonomous_successes"] += 1
            return BrainResponse(
                mood=parsed["mood"],
                delay_seconds=0.0,
                bubble=parsed["bubble"],
                follow_up_mode="none",
                provider=used_provider,
                model=used_model,
                cache_hit_tokens=hit_tok,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                raw_text=raw_text,
            )
        except Exception:
            self.stats["autonomous_fallbacks"] += 1
            return None
        finally:
            self._autonomous_inflight = max(0, self._autonomous_inflight - 1)

    async def generate_episodic_text(
        self,
        prompt_text: str,
        *,
        context: BrainContext | None = None,
        timeout_s: float = 5.0,
        max_tokens: int | None = None,
    ) -> BrainResponse | None:
        ctx = context or BrainContext()
        if not self.config.enabled or self._privacy_mode or ctx.privacy_mode or not self._ordered_cloud_providers():
            return None
        self.stats["episodic_requests"] += 1
        try:
            used_provider, used_model, raw_text, _, _, p_tok, c_tok, hit_tok = await asyncio.wait_for(
                self._call_cloud_full(
                    self.build_messages(prompt_text, context=ctx, mode="banter", include_history=False),
                    mode="banter",
                    timeout_override_s=_parse_finite_float(timeout_s, 5.0, min_val=0.05),
                    effort_override="none",
                    max_tokens_override=-1 if (max_tokens is None or int(max_tokens) <= 0) else max(16, int(max_tokens)),
                    model_tier="fast",
                ),
                timeout=_parse_finite_float(timeout_s, 5.0, min_val=0.05),
            )
            parsed = parse_brain_response(raw_text, snark_locked=bool(ctx.snark_locked))
            return BrainResponse(
                mood=parsed["mood"],
                delay_seconds=0.0,
                bubble=parsed["bubble"],
                follow_up_mode="none",
                provider=used_provider,
                model=used_model,
                cache_hit_tokens=hit_tok,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                raw_text=raw_text,
            )
        except Exception:
            return None

    async def transcribe_audio(self, wav_b64: str) -> str:
        if not wav_b64 or self._privacy_mode:
            return ""
        api_key = self._resolve_provider_api_key("gemini")
        if api_key:
            payload: dict[str, Any] = {
                "model": self.config.gemini_fast_model or self.config.gemini_model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Transcribe the user's speech accurately. Return ONLY the plain transcript text. If silence or noise, return empty string."},
                            {"type": "input_audio", "input_audio": {"data": wav_b64, "format": "wav"}},
                        ],
                    }
                ],
                "temperature": 0.0,
            }
            try:
                resp = await self._get_client().post(
                    self.config.gemini_base_url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=20.0,
                )
                resp.raise_for_status()
                choices = resp.json().get("choices") or []
                if choices and isinstance(choices[0], Mapping):
                    txt = str((choices[0].get("message") or {}).get("content") or "").strip()
                    return "" if txt.lower() in ("[silence]", "(silence)", "[no speech]", "(no speech)", "silence", "none") else txt
            except Exception as exc:
                logger.warning("Audio transcription failed: %s", self._scrub_secret(str(exc)))
        try:
            import base64
            from core.voice import transcribe_wav_offline

            wav_bytes = base64.b64decode(wav_b64)
            return await asyncio.to_thread(transcribe_wav_offline, wav_bytes)
        except Exception as exc:
            logger.debug("Offline audio transcription fallback failed: %s", exc)
            return ""
