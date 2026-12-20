from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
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
from core.tools.policy import normalize_trust_mode
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.shades")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHADES_STATE_PATH = PROJECT_ROOT / "data" / "heavenly_principles.json"

SHADE_IDS: Final[tuple[str, ...]] = ("reason", "space", "time", "life", "death")
DECREE_PIPELINE: Final[tuple[str, ...]] = ("time", "reason", "life", "space", "death")
TIER_ORDER: Final[tuple[str, ...]] = ("nano", "fast", "agent", "deep")
MAX_MEMORIES_PER_SHADE: Final[int] = 25
MAX_PERSONA_CHARS: Final[int] = 480
MAX_EDICTS: Final[int] = 200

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
}

AUTHORITY_TOOL_MAP: Final[dict[str, tuple[str, ...]]] = {
    # Logos (reason)
    "tree_of_thought": ("celestia_reason",),
    "cognitive_council": ("council_deliberate",),
    "deep_research": ("deep_research", "web_search", "web_fetch", "web_download"),
    "goal_decomposition": ("goal_plan_create", "goal_plan_manage", "todo_manage", "contract_manage"),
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
    ),
    # Istaroth (time)
    "memory_recall": (
        "memory_search", "memory_manage", "memory_list", "memory_add", "memory_forget",
        "memory_supersede", "memory_restore", "memory_clear_category", "recall_search",
        "recall_timeline", "recall_clipboard", "experience_query", "experience_record",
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
    "red_team_arena": ("arena_stress_test",),
    "immune_healing": ("immune_status", "immune_heal_now"),
    "sentinel_rollback": ("sentinel_run", "sentinel_history", "checkpoint_manage"),
    "compute_governor": ("governor_status", "governor_configure", "routing_analytics"),
    "process_termination": (
        "process_manage", "shell_bg_kill", "cancel_job", "subagent_cancel",
        "system_control", "self_restart",
    ),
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
        "bonds": {"space": -20, "time": 35, "life": 5, "death": 20},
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
        "bonds": {"reason": -20, "time": 15, "life": 30, "death": 10},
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
        "bonds": {"reason": 35, "space": 10, "life": -10, "death": 25},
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
        "bonds": {"reason": 5, "space": 30, "time": -5, "death": -30},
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
        "bonds": {"reason": 20, "space": 5, "time": 25, "life": -30},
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
_LEADING_SHADE_RE = re.compile(
    r"^((?:@(?:logos|asmoday|istaroth|naberius|ronova|reason|space|time|life|death)\b[,;\s]*)+)([\s\S]*)$",
    re.I,
)
_SHADE_TOKEN_RE = re.compile(r"@(logos|asmoday|istaroth|naberius|ronova|reason|space|time|life|death)\b", re.I)
_EXACT_SHADE_REF_RE = re.compile(r"^@(logos|asmoday|istaroth|naberius|ronova|reason|space|time|life|death)$", re.I)
_ASTERISK_ROLEPLAY_RE = re.compile(r"\*[a-z ]{3,20}\*", re.I)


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
    """Parse omnichannel Shade directives (`/decree`, leading `@shade`, or `context_refs` fallback)."""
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

    # Rule B: Leading 1-5 @shade mentions
    lm = _LEADING_SHADE_RE.match(raw)
    if lm:
        prefix = lm.group(1)
        rest = lm.group(2).strip()
        seen: list[str] = []
        for tm in _SHADE_TOKEN_RE.finditer(prefix):
            canon = SHADE_ALIASES.get(tm.group(1).lower())
            if canon and canon not in seen:
                seen.append(canon)
        if seen:
            return {
                "mode": "solo" if len(seen) == 1 else "multi_shade",
                "shade_ids": seen,
                "task": rest,
            }

    # Rule D: Belt-and-suspenders context_refs fallback
    if context_refs:
        seen_refs: list[str] = []
        for ref in context_refs:
            r = str(ref or "").strip()
            rm = _EXACT_SHADE_REF_RE.match(r)
            if rm:
                canon = SHADE_ALIASES.get(rm.group(1).lower())
                if canon and canon not in seen_refs:
                    seen_refs.append(canon)
        if seen_refs:
            return {
                "mode": "solo" if len(seen_refs) == 1 else "multi_shade",
                "shade_ids": seen_refs,
                "task": raw.strip(),
            }

    # Rule C: Mid-sentence @shade or email returns None
    return None


def is_external_provider_fault(error_kind: str = "", error_text: str = "") -> bool:
    combined = f"{error_kind} {error_text}".lower()
    return any(tok in combined for tok in _EXTERNAL_FAULT_TOKENS)


class ScopedToolRegistry:
    """Duck-typed ToolRegistry enforcing live Shade authority scoping & hard execution denial."""

    is_shade_scoped: bool = True

    def __init__(self, hp: HeavenlyPrinciples, shade_id: str, base_registry: ToolRegistry) -> None:
        self._hp = hp
        self.shade_id = hp.resolve_shade_alias(shade_id) or str(shade_id)
        self._base = base_registry

    def _allowed_set(self) -> set[str]:
        return set(self._hp.get_allowed_tools_for_shade(self.shade_id, self._base))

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
        allowed = self._allowed_set()
        if clean not in allowed:
            spec = self._base.get(clean)
            auths = resolve_tool_authorities(clean, spec)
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
            return ToolResult(
                ok=False,
                denied=True,
                tier=ToolTier.BLOCKED,
                output=json.dumps({"ok": False, "error": msg, "authority": revoked_auth, "holder": holder}),
                summary=f"authority revoked: {clean}",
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

    return len(raw) >= 60, "Generic trial verified." if len(raw) >= 60 else "Submission too short."


class HeavenlyPrinciples:
    """Sovereign Meta-Governor orchestrating the Five Living Shades, Tribunal Edicts, Trials & Decrees."""

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        event_bus: Any = None,
        token_optimizer: Any = None,
    ) -> None:
        self._state_path = Path(state_path) if state_path is not None else DEFAULT_SHADES_STATE_PATH
        self._event_bus = event_bus
        self._token_optimizer = token_optimizer
        self._lock = threading.RLock()
        self._auto_tribunal: bool = True
        self._shades: dict[str, dict[str, Any]] = {}
        self._edicts: list[dict[str, Any]] = []
        self._init_default_state()
        self._load()

    def _default_shade(self, sid: str) -> dict[str, Any]:
        d = SHADE_DOSSIERS[sid]
        b = d["baselines"]
        shade = {
            "id": d["id"],
            "alias": d["alias"],
            "name": d["name"],
            "title": d["title"],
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

    def _init_default_state(self) -> None:
        self._auto_tribunal = True
        self._shades = {sid: self._default_shade(sid) for sid in SHADE_IDS}
        self._edicts = []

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
                        if isinstance(inc.get("stats"), dict):
                            for sk, sv in inc["stats"].items():
                                base["stats"][sk] = int(sv or 0)
                        base["mood_state"] = self._derive_mood(base)
                    self._shades[sid] = base
            if isinstance(raw.get("edicts"), list):
                self._edicts = [dict(e) for e in raw["edicts"] if isinstance(e, dict)][-MAX_EDICTS:]
        except Exception:
            logger.warning("Failed loading HeavenlyPrinciples state from %s", self._state_path, exc_info=True)

    def _persist_locked(self) -> None:
        payload = {
            "sovereign": "The Heavenly Principles",
            "medallion_url": ENTITY_VISUALS["heavenly_principles"]["medallion_url"],
            "auto_tribunal": self._auto_tribunal,
            "shades": self._shades,
            "edicts": self._edicts[-MAX_EDICTS:],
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
        clean_kind = kind if kind in ("triumph", "grievance", "rivalry", "redemption", "edict") else "edict"
        clean_sum = " ".join(str(summary or "").split()).strip()[:200]
        is_pinned = bool(weight >= 8) if pinned is None else bool(pinned)
        mems: list[dict[str, Any]] = shade.setdefault("memories", [])

        # Routine win folding
        if clean_kind == "triumph" and weight <= 5 and mems:
            last = mems[-1]
            if last.get("kind") == "triumph" and int(last.get("weight") or 0) <= 5 and not last.get("pinned"):
                cnt = int(last.get("count") or 1) + 1
                last["count"] = cnt
                last["ts"] = _now_iso()
                last["summary"] = f"Completed {cnt} consecutive clean orders (latest: {clean_sum[:100]})"
                return last

        entry = {
            "id": f"mem_{uuid.uuid4().hex[:6]}",
            "ts": _now_iso(),
            "kind": clean_kind,
            "weight": int(weight),
            "pinned": is_pinned,
            "count": 1,
            "actors": [str(a) for a in actors] or [shade["id"]],
            "summary": clean_sum,
        }
        mems.append(entry)

        # Salience-preserving eviction
        while len(mems) > MAX_MEMORIES_PER_SHADE:
            unpinned = [i for i, m in enumerate(mems) if not m.get("pinned")]
            if unpinned:
                # Lowest weight + recency index bonus
                victim_idx = min(unpinned, key=lambda i: (int(mems[i].get("weight") or 0), i))
            else:
                victim_idx = 0
            mems.pop(victim_idx)
        return entry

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
            shades_copy = {sid: json.loads(json.dumps(self._shades[sid])) for sid in SHADE_IDS}
            for sid in SHADE_IDS:
                shades_copy[sid]["mood_state"] = self._derive_mood(shades_copy[sid])
                shades_copy[sid]["effective_authorities"] = self._effective_authorities_locked(self._shades[sid])
            return {
                "ok": True,
                "sovereign": "The Heavenly Principles",
                "medallion_url": ENTITY_VISUALS["heavenly_principles"]["medallion_url"],
                "auto_tribunal": self._auto_tribunal,
                "shades": shades_copy,
                "edicts": list(reversed(self._edicts[-50:])),
                "token_optimizer": self._token_optimizer.get_stats() if self._token_optimizer is not None else None,
            }

    def get_shade(self, shade_id: str) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        with self._lock:
            s = json.loads(json.dumps(self._shades[canon]))
            s["mood_state"] = self._derive_mood(s)
            s["effective_authorities"] = self._effective_authorities_locked(self._shades[canon])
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
                "tier": str(tier or "deep"),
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

        # Rank top 2 memories by (pinned, weight, ts)
        mems = sorted(
            s.get("memories") or [],
            key=lambda m: (bool(m.get("pinned")), int(m.get("weight") or 0), str(m.get("ts") or "")),
            reverse=True,
        )[:2]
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
            if tname == "tool_expand":
                continue
            if tname == "self_inspect":
                allowed.append(tname)
                continue
            owning = set(resolve_tool_authorities(tname, spec))
            if owning & eff_auths:
                allowed.append(tname)
        allowed.sort()
        return allowed

    def build_scoped_registry(self, shade_id: str, registry: ToolRegistry) -> ScopedToolRegistry:
        return ScopedToolRegistry(self, shade_id, registry)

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

    def censure_shade(self, shade_id: str, *, reason: str = "") -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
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
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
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

    def exile_shade(self, shade_id: str, *, reason: str = "") -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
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
            self._persist_locked()
        return {"ok": True, "shade": self.get_shade(canon)}

    def reset_throne(self) -> dict[str, Any]:
        with self._lock:
            self._init_default_state()
            self._persist_locked()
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
        return {"ok": True, "changed": changed}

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
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        prompt = (custom_challenge or "").strip() or _REDEMPTION_CHALLENGES[canon]
        submission = ""

        if runner is not None:
            raw = runner(canon, prompt)
            submission = str(await raw if inspect.isawaitable(raw) else raw)
        elif brain is not None and self._has_live_cloud_key(brain):
            try:
                from core.brain import BrainContext

                bctx = BrainContext(
                    surface="chat_window",
                    active_shade_id=canon,
                    context_refs=(self.compile_shade_persona_block(canon),),
                )
                resp = await brain.respond(prompt, context=bctx, mode="tutor", is_user_reply=True)
                if getattr(resp, "provider", "") == "local_fallback":
                    submission = ""
                else:
                    submission = str(getattr(resp, "bubble", "") or "")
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

    def offline_shade_reply(self, shade_id: str, task: str) -> str:
        s = self.get_shade(shade_id)
        snip = " ".join(str(task or "standing order").split()).strip()[:80] or "standing order"
        allowed_count = len(s.get("effective_authorities") or ())
        status = s["status"]
        merit = s["merit_score"]
        ts = _now_iso()
        if shade_id == "reason":
            return (
                f"Premise 1: live inference key is offline. Premise 2: scoping [{snip}] to invariants "
                f"under {status} standing (merit {merit}). Next step: verify edge cases and attach a provider key or runner for live tool execution."
            )
        if shade_id == "space":
            return (
                f"Offline survival channel active—no cloud key wired. Holding position on [{snip}] "
                f"with {allowed_count} spatial authorities ready; run the check locally once a provider key is set."
            )
        if shade_id == "time":
            return (
                f"The archive is clear, though live inference is paused (no cloud key). Recording [{snip}] "
                f"at {ts}; checkpoint and recall authorities remain armed."
            )
        if shade_id == "life":
            return (
                f"Forge is primed but no cloud key is active. Queuing [{snip}] as a candidate pattern "
                f"under {status} standing—attach a key to birth the live implementation."
            )
        return (
            f"Verdict (offline probe): zero provider key configured; refusing to fabricate live execution "
            f"for [{snip}]. Active shields: {allowed_count} authorities intact."
        )

    def _resolve_shade_tier(self, shade: Mapping[str, Any], governor: Any = None) -> str:
        tier = str(shade.get("current_tier") or shade.get("default_tier") or "agent").strip().lower()
        if tier not in TIER_ORDER:
            tier = "agent"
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
    ) -> dict[str, Any]:
        canon = self.resolve_shade_alias(shade_id)
        if not canon:
            raise ValueError(f"Unknown shade_id: {shade_id!r}")
        shade = self.get_shade(canon)
        gov = getattr(getattr(tool_ctx, "state", None), "compute_governor", None) if tool_ctx is not None else None
        eff_tier = self._resolve_shade_tier(shade, governor=gov)
        shade_meta = self.build_shade_meta(canon, tier=eff_tier, mode=mode)
        thread_id = str(getattr(context, "thread_id", "") or getattr(tool_ctx, "thread_id", "") or "default")

        if shade["status"] == "exiled":
            refusal = (
                f"{shade['name']} remains cast out in Exile. All authorities are sealed. "
                "Issue a Redemption Trial or Sovereign Pardon before ordering execution."
            )
            return {
                "ok": False,
                "blocked_exile": True,
                "shade_id": canon,
                "name": shade["name"],
                "mood_state": "bitter_exile",
                "status": "exiled",
                "tier": eff_tier,
                "reply": refusal,
                "tool_calls": 0,
                "tool_traces": (),
                "pending_approval": None,
                "edict_hint": "Run a Redemption Trial or issue a Sovereign Pardon to restore execution.",
                "shade_meta": shade_meta,
                "status_snapshot": self.get_shade(canon),
            }

        persona_block = self.compile_shade_persona_block(canon, active_rival=active_rival)
        scoped_reg = self.build_scoped_registry(canon, registry) if registry is not None else None

        # TrustMode safety: sovereign_authorized only elevates supervised -> full_auto (never plan!)
        raw_trust = normalize_trust_mode(
            getattr(context, "trust_mode", None)
            or (getattr(tool_ctx, "trust_mode", "full_auto") if tool_ctx is not None else "full_auto")
        )
        eff_trust = "full_auto" if (sovereign_authorized and raw_trust == "supervised") else raw_trust

        reply_text = ""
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
                else:
                    reply_text = str(res_val or "")
                provider_used = "runner"
                if on_text_delta and reply_text:
                    on_text_delta(reply_text)
            except Exception as exc:
                ok_flag = False
                err_text = str(exc)
                err_kind = type(exc).__name__
                reply_text = f"{shade['name']} execution fault: {exc}"
        elif brain is not None and self._has_live_cloud_key(brain):
            from core.brain import BrainContext

            base_ctx = context if context is not None else BrainContext()
            eff_refs = (*tuple(getattr(base_ctx, "context_refs", ()) or ()), persona_block)
            eff_ctx = replace(
                base_ctx,
                active_shade_id=canon,
                context_refs=eff_refs,
                trust_mode=eff_trust,
                surface=str(getattr(base_ctx, "surface", "chat_window") or "chat_window"),
            )
            eff_tctx = tool_ctx
            if eff_tctx is not None:
                eff_tctx.trust_mode = eff_trust

            rwt_kw: dict[str, Any] = {
                "context": eff_ctx,
                "registry": scoped_reg,
                "tool_ctx": eff_tctx,
                "mode": "tutor" if eff_tier == "deep" else "banter",
                "allow_tools": scoped_reg is not None,
                "is_user_reply": True,
                "max_steps": max_steps,
                "max_calls": max_calls,
                "on_tool_start": on_tool_start,
                "on_text_delta": on_text_delta,
                "on_reasoning_delta": on_reasoning_delta,
            }
            try:
                sig_params = inspect.signature(brain.respond_with_tools).parameters
                if "model_tier" in sig_params:
                    rwt_kw["model_tier"] = eff_tier
            except (TypeError, ValueError):
                pass
            resp = await brain.respond_with_tools(task, **rwt_kw)
            reply_text = str(getattr(resp, "bubble", "") or "")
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
                reply_text = self.offline_shade_reply(canon, task)
                ok_flag = True
                err_kind = "offline"
        else:
            reply_text = self.offline_shade_reply(canon, task)
            provider_used = "local_fallback"
            model_used = "offline"
            ok_flag = True
            err_kind = "missing_api_key"
            if on_text_delta:
                on_text_delta(reply_text)

        if not cancelled and pending_approval is None:
            if provider_used == "local_fallback" and ok_flag:
                # Don't spam triumph memories or error penalties in offline mode
                pass
            else:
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

        self._emit(
            "celestia.shade.invoked",
            {
                "shade_id": canon,
                "name": updated_shade["name"],
                "status": updated_shade["status"],
                "mood_state": updated_shade["mood_state"],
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
    ) -> dict[str, Any]:
        pipeline: list[str] = []
        for raw_sid in shade_ids:
            canon = self.resolve_shade_alias(raw_sid)
            if canon and canon not in pipeline:
                pipeline.append(canon)
        if not pipeline:
            pipeline = list(DECREE_PIPELINE)

        decree_id = f"dec_{uuid.uuid4().hex[:8]}"
        thread_id = str(getattr(context, "thread_id", "") or getattr(tool_ctx, "thread_id", "") or "default")
        shade_meta = self.build_shade_meta(
            "heavenly_principles",
            tier="deep",
            mode="decree" if decree_mode == "decree" else "multi_shade",
            participating_shades=pipeline,
        )
        self._emit(
            "celestia.shade.decree_started",
            {
                "decree_id": decree_id,
                "goal": goal,
                "pipeline": pipeline,
                "thread_id": thread_id,
                "shade_meta": shade_meta,
            },
            priority=Priority.HIGH,
        )

        stages: list[dict[str, Any]] = []
        exiled_takeovers: list[str] = []
        baton_lines: list[str] = []
        prev_shade: str | None = None

        for idx, sid in enumerate(pipeline):
            sh = self.get_shade(sid)
            if sh["status"] == "exiled":
                exiled_takeovers.append(sid)
                notice = f"THE HEAVENLY PRINCIPLES assumes [{sh['title']}] authority directly while {sh['name']} remains in Exile."
                stage = {
                    "stage_index": idx,
                    "shade_id": sid,
                    "actor": "heavenly_principles",
                    "name": "The Heavenly Principles",
                    "mood_state": "sovereign_pride",
                    "exiled_takeover": True,
                    "text": notice,
                    "tool_calls": 0,
                }
                stages.append(stage)
                baton_lines.append(f"[{sh['name']} EXILED — Throne assumed control]")
                self._emit("celestia.shade.decree_stage", {"decree_id": decree_id, "thread_id": thread_id, **stage})
                prev_shade = sid
                continue

            baton = "\n".join(baton_lines[-3:])
            stage_task = (
                f"SOVEREIGN DECREE ({idx + 1}/{len(pipeline)}): {goal}\n"
                + (f"Prior baton:\n{baton}\n" if baton else "")
                + "Respond concisely in character with concrete technical output (bounded tool budget: max 2 steps / 3 calls)."
            )
            res = await self.invoke_shade(
                sid,
                stage_task,
                brain=brain,
                registry=registry,
                tool_ctx=tool_ctx,
                context=context,
                runner=runner,
                max_steps=2,
                max_calls=3,
                sovereign_authorized=sovereign_authorized,
                active_rival=prev_shade,
                mode="decree" if decree_mode == "decree" else "multi_shade",
            )
            text_out = str(res.get("reply") or "")
            stage = {
                "stage_index": idx,
                "shade_id": sid,
                "actor": sid,
                "name": sh["name"],
                "mood_state": res.get("mood_state", sh["mood_state"]),
                "exiled_takeover": False,
                "text": text_out,
                "tool_calls": int(res.get("tool_calls") or 0),
                "ok": bool(res.get("ok", True)),
            }
            stages.append(stage)
            baton_lines.append(f"{sh['name']}: {text_out[:280]}")
            self._emit("celestia.shade.decree_stage", {"decree_id": decree_id, "thread_id": thread_id, **stage})
            prev_shade = sid

        verdict = (
            f"SOVEREIGN VERDICT — {len(pipeline)} Shade stage(s) executed for [{goal[:100]}]"
            + (f" ({len(exiled_takeovers)} assumed directly by The Heavenly Principles)." if exiled_takeovers else ".")
        )
        compiled_reply = "\n\n".join(
            [
                f"### {'Sovereign Decree' if decree_mode == 'decree' else 'Multi-Shade Directive'} — {goal}",
                *[
                    f"**{st['name']}** (`{st['mood_state']}`"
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
                "decree_id": decree_id,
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
            "decree_id": decree_id,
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
        )
