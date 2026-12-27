from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import os
import re
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.affect import (
    AppraisalClassifier,
    KiriAffectEngine,
    compute_late_night,
    compute_ostracism,
    compute_reciprocity,
    compute_struggle,
)
from core.brain import AffectInferenceModulation, BrainContext, BrainResponse
from core.bus import Event, Priority
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.memory import DEFAULT_CHAT_TURNS_MAX_ROWS, format_activity_micro_entry, format_familiarity_context
from core.personalities import get_personality_default_pose, get_personality_profile
from core.state import CompanionState
from core.tools.approval import APPROVE_REPLIES, DEFAULT_APPROVAL_TTL_S, DENY_REPLIES, PendingApproval, classify_approval_reply
from core.tools.approval_cards import build_approval_card
from core.tools.registry import ToolContext
from core.vision import DEFAULT_PEEK_DENYLIST, capture_screen_on_demand, capture_window_hwnd, check_sensitive_window
from ui.protocol import VALID_PERSONALITIES, is_valid_personality, sanitize_outfit_id


def is_late_night_time(
    dt: datetime,
    *,
    bedtime_hour: int = 1,
    bedtime_minute: int = 0,
    morning_cutoff_hour: int = 5,
) -> bool:
    cur = dt.hour * 60 + dt.minute
    start = int(bedtime_hour) * 60 + int(bedtime_minute)
    end = int(morning_cutoff_hour) * 60
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end


def _is_chat_surface(surface: str) -> bool:
    return str(surface or "").strip().lower() in ("chat_window", "web_workbench", "spotlight")

_UPLOAD_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DATA_URL_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", flags=re.IGNORECASE | re.DOTALL)
_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
_UPLOAD_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/pdf": ".pdf",
}
_DEFAULT_THREAD_TITLES = frozenset({"", "New Chat", "New Thread", "Untitled"})


def _safe_upload_thread_id(raw_thread_id: str) -> str:
    clean = str(raw_thread_id or "").strip()
    if _UPLOAD_THREAD_ID_RE.match(clean):
        return clean
    return "default"


def _is_within_dir(path_obj: Path, base_dir: Path) -> bool:
    try:
        path_obj.resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def _prepare_web_attachments(
    raw_attachments: Any,
    *,
    thread_id: str,
    upload_root: Path,
    jail_paths: bool = False,
) -> list[dict[str, Any]]:
    if not isinstance(raw_attachments, list):
        return []
    safe_tid = _safe_upload_thread_id(thread_id)
    thread_dir = (upload_root / safe_tid).resolve()
    prepared: list[dict[str, Any]] = []
    for item in raw_attachments:
        if not isinstance(item, Mapping):
            continue
        att = dict(item)
        data_url = att.pop("data_url", None)
        mime_val = str(att.get("mime") or "").split(";", 1)[0].strip().lower()
        name_val = Path(str(att.get("name") or "")).name
        if name_val.lower().endswith(".svg") or mime_val == "image/svg+xml":
            continue

        if isinstance(data_url, str) and data_url.strip():
            m = _DATA_URL_RE.match(data_url.strip())
            if m is None:
                continue
            parsed_mime = m.group(1).strip().lower()
            if parsed_mime == "image/svg+xml" or parsed_mime not in _UPLOAD_EXT_BY_MIME:
                continue
            b64_body = m.group(2).strip()
            if len(b64_body) > ((_UPLOAD_MAX_BYTES * 4) // 3) + 64:
                continue
            try:
                raw_bytes = base64.b64decode(b64_body, validate=True)
            except Exception:
                continue
            if not raw_bytes or len(raw_bytes) > _UPLOAD_MAX_BYTES:
                continue
            ext = _UPLOAD_EXT_BY_MIME[parsed_mime]
            thread_dir.mkdir(parents=True, exist_ok=True)
            fname = f"{uuid.uuid4().hex[:16]}{ext}"
            dest = (thread_dir / fname).resolve()
            if not _is_within_dir(dest, thread_dir):
                continue
            dest.write_bytes(raw_bytes)
            att["id"] = str(att.get("id") or uuid.uuid4().hex[:12])
            att["kind"] = "image" if parsed_mime.startswith("image/") else "file"
            att["name"] = name_val or fname
            att["mime"] = parsed_mime
            att["size"] = len(raw_bytes)
            att["path"] = str(dest)
            att["url"] = f"/api/uploads/{safe_tid}/{fname}"
            att["source"] = "web_upload"
            prepared.append(att)
            continue

        raw_path = att.get("path")
        if isinstance(raw_path, str) and raw_path.strip():
            p_raw = Path(raw_path.strip())
            try:
                p_res = p_raw.resolve()
                if p_res.is_file():
                    att["path"] = str(p_res)
                    if _is_within_dir(p_res, thread_dir):
                        att["url"] = att.get("url") or f"/api/uploads/{safe_tid}/{p_res.name}"
                        att["source"] = att.get("source") or "web_upload"
                    else:
                        att["source"] = att.get("source") or "local_path"
            except Exception:
                pass
        prepared.append(att)
    return prepared


logger = logging.getLogger(__name__)

_ZERO_SNARK_EXACT = frozenset(
    {
        "rough day",
        "bad day",
        "stressed",
        "overwhelmed",
        "chill",
        "chill mode",
        "no snark",
        "be nice",
    }
)
_ZERO_SNARK_PHRASE_RE = re.compile(
    r"\b(?:rough day|bad day|stressed|overwhelmed|chill mode|no snark|be nice)\b",
    flags=re.IGNORECASE,
)
_AUTO_GROUNDED_DISTRESS_RE = re.compile(
    r"\b(?:exhausted|burned out|burnt out|can't think|cant think|"
    r"losing my mind|giving up|so tired|fried|drained|worn out|"
    r"stuck for hours|hate this|ready to quit|migraine|headache)\b",
    flags=re.IGNORECASE,
)
AUTO_GROUNDED_TTL_S: float = 1800.0
STATE_VECTOR_FLUSH_DEBOUNCE_S: float = 15.0
STATE_VECTOR_FLUSH_THRESHOLD: float = 0.03
_UNLOCK_SNARK_EXACT = frozenset({"snark on", "normal mode", "roast me"})
_FOCUS_PREFIXES: tuple[str, ...] = (
    "focus:",
    "/focus ",
    "contract:",
    "let's focus on ",
    "lets focus on ",
)
_FOCUS_DONE_EXACT = frozenset({"done", "done focusing", "finished", "contract done"})
_FOCUS_CANCEL_EXACT = frozenset({"cancel focus", "stop focus", "clear contract"})
_FOCUS_DISMISS_EXACT = frozenset(
    {
        "not focusing",
        "just browsing",
        "chill, not working",
        "chill not working",
        "not working",
    }
)
_WORK_CALIBRATE_STUCK_EXACT = frozenset(
    {
        "i'm stuck",
        "im stuck",
        "i am stuck",
        "stuck",
    }
)
_WORK_CALIBRATE_DODGING_EXACT = frozenset(
    {
        "just dodging",
        "dodging",
        "procrastinating",
        "i'm dodging",
        "im dodging",
        "just procrastinating",
    }
)
_WORK_CALIBRATE_BREAK_EXACT = frozenset(
    {
        "taking a break",
        "on a break",
        "break",
        "taking a quick break",
        "need a break",
    }
)
MAX_LOOKUP_HOPS: int = 1
_PRIVACY_ON_EXACT = frozenset({"/privacy on", "privacy mode", "offline mode"})
_PRIVACY_OFF_EXACT = frozenset({"/privacy off", "cloud mode"})
_PEEK_OFF_EXACT = frozenset(
    {
        "don't look at my screen",
        "dont look at my screen",
        "do not look at my screen",
        "stop looking at my screen",
        "disable screen peek",
        "screen peek off",
        "/peek off",
    }
)
_PEEK_ON_EXACT = frozenset(
    {
        "you can look at my screen",
        "allow screen peek",
        "enable screen peek",
        "screen peek on",
        "/peek on",
    }
)
_REMEMBER_PREFIXES: tuple[str, ...] = ("remember:", "remember that ")
_REFRESH_MCP_EXACT = frozenset({"refresh mcp tools", "/mcp refresh", "mcp refresh"})
_WORKSPACES_LIST_EXACT = frozenset({"workspaces", "/workspaces"})
_WORKSPACE_SET_PREFIXES: tuple[str, ...] = ("workspace ", "/workspace ")
_JOBS_LIST_EXACT = frozenset({"jobs", "/jobs"})
_SHOW_JOB_RE = re.compile(r"^(?:show\s+job|/job)\s+#?(\d+)$", flags=re.IGNORECASE)
_RUN_JOB_NOW_RE = re.compile(r"^run\s+job\s+#?(\d+)\s+now$", flags=re.IGNORECASE)
_RSI_STATUS_EXACT = frozenset({"rsi status", "/rsi status"})
_RSI_DIFF_RE = re.compile(r"^(?:/?rsi\s+diff)\s+#?(\d+)$", flags=re.IGNORECASE)
_RSI_MERGE_RE = re.compile(r"^(?:/?merge\s+rsi)\s+#?(\d+)$", flags=re.IGNORECASE)
_RSI_REJECT_RE = re.compile(r"^(?:/?reject\s+rsi)\s+#?(\d+)$", flags=re.IGNORECASE)
_PROJECTS_LIST_EXACT = frozenset({"projects", "/projects"})
_PROJECT_CANCEL_RE = re.compile(r"^(?:/?project\s+cancel)\s+#?(\d+)$", flags=re.IGNORECASE)
_PERSONALITY_CMD_RE = re.compile(r"^/personality(?:\s+([a-z0-9_-]+))?$", flags=re.IGNORECASE)
_OUTFIT_CMD_RE = re.compile(r"^/outfit(?:\s+([a-z0-9_-]+))?$", flags=re.IGNORECASE)
_CODING_PROCESS_HINTS: tuple[str, ...] = (
    "code.exe",
    "cursor.exe",
    "pycharm64.exe",
    "devenv.exe",
    "godot",
    "windowsterminal.exe",
    "wt.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "antigravity",
    "idea64.exe",
    "webstorm64.exe",
)
_CODING_TEXT_KEYWORDS: tuple[str, ...] = (
    "bug",
    "error",
    "traceback",
    "stack",
    "test",
    "fail",
    "crash",
    "diff",
    "git",
    "code",
    "fix",
    "debug",
)

_MGMT_WORD_RE = re.compile(
    r"\b(?:"
    r"memor(?:y|ies)|goal(?:s)?|habit(?:s)?|preference(?:s)?|joke(?:s)?|"
    r"remember|forget|delete|remove|clear|clean|wipe|reset|"
    r"update|change|edit|replace|modify|focus|contract|list|"
    r"snark|privacy|offline|cloud"
    r")\b",
    flags=re.IGNORECASE,
)
_MGMT_PHRASE_RE = re.compile(
    r"\b(?:what do you know|what do you remember|running joke|session log|my notes)\b",
    flags=re.IGNORECASE,
)
_UNTRUSTED_EVENT_SOURCES = frozenset(
    {
        "browser_bridge",
        "external_webhook",
        "study_copilot",
        "distraction_drift",
        "late_night",
        "idle_return",
        "ambient_senses",
        "media_sense",
        "external",
    }
)
_UNBACKED_MUTATION_RE = re.compile(
    r"\b(?:cleared|wiped|deleted|removed|forgotten|forgot|updated|saved|added|reset|cancelled|canceled|completed|locked|unlocked|enabled|disabled|restored|undid|brought back)\b"
    r".{0,48}\b(?:memor(?:y|ies)|goal(?:s)?|habit(?:s)?|preference(?:s)?|joke(?:s)?|session|contract|focus|snark|privacy)\b",
    flags=re.IGNORECASE,
)
_PROJECT_INTENT_RE = re.compile(
    r"\b(create|make|new|start|scaffold|build|set up)\b.{0,32}\b(folder|directory|project|app|repo)\b",
    flags=re.IGNORECASE,
)
_UNBACKED_PROJECT_CLAIM_RE = re.compile(
    r"\b(?:created|made|set up|initiali[sz]ed|scaffolded|built|wrote|generated|implemented|finished|completed)\b"
    r".{0,48}\b(?:folder|directory|project|repo(?:sitory)?|files?|app|scaffold|feature)\b",
    flags=re.IGNORECASE,
)
_UNBACKED_NEGATION_RE = re.compile(
    r"\b(?:no|none|nothing|already|empty|haven't|have not|didn't|did not|couldn't|could not|can't|cannot|not)\b",
    flags=re.IGNORECASE,
)
_ACTIVITY_WORD_RE = re.compile(
    r"\b(?:yesterday|earlier|history|activity|logs?|helped|deleted|removed|undo|restored?)\b",
    flags=re.IGNORECASE,
)
_ACTIVITY_PHRASE_RE = re.compile(
    r"\b(?:what did you|what did we|what have you|what have we|bring back|last time|"
    r"did you (?:change|delete|remove|forget|clear|save|add|help|restore))\b",
    flags=re.IGNORECASE,
)
_AFFECT_INTROSPECTION_RE = re.compile(
    r"(?:"
    r"\bhow\s+(?:have\s+you\s+been\s+feeling|are\s+you\s+feeling|have\s+you\s+felt|do\s+you\s+feel|"
    r"has\s+(?:living|being|things)\s+(?:on\s+my\s+desktop\s+)?felt)\b|"
    r"\bdid\s+i\s+(?:annoy|upset|bother|hurt|offend|ignore|frustrate|piss\s+off)\s+you\b|"
    r"\bare\s+you\s+(?:mad|angry|upset|annoyed|hurt|okay|ok|alright|good)\s+(?:at|with)\s+me\b|"
    r"\bwhy\s+(?:were|are)\s+you\s+(?:so\s+)?(?:quiet|clipped|short|cold|distant|terse|off|weird|tense|guarded)\b|"
    r"\bwhat(?:'s|s|\s+has)\s+been\s+on\s+your\s+mind\b|"
    r"\b(?:acting\s+out|faking|roleplaying)\s+(?:a\s+)?(?:mood|emotion|feeling|script|variable)\b|"
    r"\b(?:your\s+(?:feelings|mood|headspace|journal|diary|inner\s+life|self[- ]beliefs?))\b"
    r")",
    flags=re.IGNORECASE,
)
_BASE64_DATA_URI_RE = re.compile(
    r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+",
    flags=re.IGNORECASE,
)
_LONG_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{64,}={0,2}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def is_memory_management_intent(text: str) -> bool:
    """Return True when user text appears to inspect, clear, forget, or update memory/state."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_MGMT_WORD_RE.search(raw) or _MGMT_PHRASE_RE.search(raw))


def is_activity_log_intent(text: str) -> bool:
    """Return True when user text asks about past actions, help history, or undo/restore."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_ACTIVITY_WORD_RE.search(raw) or _ACTIVITY_PHRASE_RE.search(raw))


def is_affective_introspection_intent(text: str) -> bool:
    """Return True when user text asks relational/introspective meta-questions about Kiri's feelings or history."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_AFFECT_INTROSPECTION_RE.search(raw))


def is_project_intent(text: str) -> bool:
    """Return True when user text asks to create, scaffold, build, or start a project/folder."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_PROJECT_INTENT_RE.search(raw))


def _sanitize_activity_text(text: Any, *, max_len: int = 200) -> str:
    raw = str(text or "")
    raw = _BASE64_DATA_URI_RE.sub("[image]", raw)
    raw = _LONG_BASE64_RE.sub("[omitted]", raw)
    raw = _HTML_TAG_RE.sub(" ", raw)
    cleaned = " ".join(_CTRL_RE.sub(" ", raw).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _format_activity_entry(entry: Mapping[str, Any]) -> str:
    raw_ts = str(entry.get("created_at", "")).strip()
    ts_str = raw_ts
    if raw_ts:
        try:
            iso_norm = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
            dt = datetime.fromisoformat(iso_norm)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts_str = dt.astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            ts_str = raw_ts
    act = str(entry.get("action_type", "")).strip() or "unknown"
    src = str(entry.get("trigger_source", "")).strip() or "system"
    summary = _sanitize_activity_text(entry.get("summary", ""), max_len=240)
    raw_ids = entry.get("target_ids")
    ids = [int(x) for x in raw_ids if not isinstance(x, bool) and int(x) > 0] if isinstance(raw_ids, list) else []
    if ids:
        return f"{ts_str} | {act} | ids={ids} | {summary} [{src}]"
    return f"{ts_str} | {act} | {summary} [{src}]"


def _resolve_event_provenance(event: Event) -> str:
    """Resolve strict event provenance; non-user or untrusted origins can never become user_explicit."""
    source = str(event.source or "").strip().lower()
    raw_prov = event.payload.get("provenance")
    prov_str = str(raw_prov).strip().lower() if raw_prov is not None else ""

    if source in _UNTRUSTED_EVENT_SOURCES or source.startswith(("browser", "external", "webhook")):
        return "external_untrusted"
    if bool(event.payload.get("untrusted", False)):
        return "external_untrusted"

    if event.topic != "user.quick_reply":
        if prov_str and prov_str != "user_explicit":
            return prov_str
        return "system_observed"

    if "provenance" not in event.payload or raw_prov is None:
        return "user_explicit"
    return prov_str or "external_untrusted"


@dataclass(slots=True)
class ActionExecutionReport:
    """Outcome counters and factual error messages for executed brain actions."""

    attempted: int = 0
    added_count: int = 0
    deleted_count: int = 0
    updated_count: int = 0
    restored_count: int = 0
    state_changes: int = 0
    errors: list[str] = field(default_factory=list)
    added_keys: set[tuple[str, str]] = field(default_factory=set)

    @property
    def succeeded_count(self) -> int:
        return (
            self.added_count
            + self.deleted_count
            + self.updated_count
            + self.restored_count
            + self.state_changes
        )


def _forget_active_memory_record(memory: Any, mem_id: int) -> Any | None:
    rec = memory.get_memory(mem_id)
    if rec is None or rec.is_deleted or rec.valid_to is not None:
        return None
    if bool(memory.forget_memory(mem_id)):
        return rec
    return None


def _forget_active_memory(memory: Any, mem_id: int) -> bool:
    return _forget_active_memory_record(memory, mem_id) is not None


def _soft_clear_category_ids(memory: Any, category: str) -> list[int]:
    cat_filter = None if category == "all" else [category]
    deleted_ids: list[int] = []
    while True:
        rows = memory.list_memories(
            categories=cat_filter,
            include_history=False,
            include_deleted=False,
            limit=500,
        )
        if not rows:
            break
        batch_deleted = 0
        for row in rows:
            if memory.forget_memory(row.id):
                deleted_ids.append(int(row.id))
                batch_deleted += 1
        if batch_deleted == 0:
            break
    return deleted_ids


def _soft_clear_category(memory: Any, category: str) -> int:
    return len(_soft_clear_category_ids(memory, category))


def _restore_memory_record(memory: Any, mem_id: int) -> Any | None:
    if not bool(memory.restore_memory(mem_id)):
        return None
    return memory.get_memory(mem_id)


def _claims_unbacked_mutation(bubble: str) -> bool:
    text = str(bubble or "").strip()
    if not text or _UNBACKED_NEGATION_RE.search(text):
        return False
    return bool(_UNBACKED_MUTATION_RE.search(text))

_VISION_TRIGGERS: tuple[str, ...] = (
    "look at my screen",
    "look at this",
    "on my screen",
    "on screen",
    "this screen",
    "this error",
    "this bug",
    "this code",
    "what am i looking at",
    "what's on my screen",
    "whats on my screen",
    "screenshot",
    "/see",
    "/vision",
)
_VISION_SLASH_RE = re.compile(r"(?:^|\s)/(?:see|vision)(?:$|\s|[.,!?:;])")


def _matches_vision_trigger(low: str) -> bool:
    for tok in _VISION_TRIGGERS:
        if tok.startswith("/"):
            continue
        if tok in low:
            return True
    return bool(_VISION_SLASH_RE.search(low))
_TUTOR_TRIGGERS: tuple[str, ...] = (
    "/tutor ",
    "tutor:",
    "explain ",
    "explain this",
    "why does",
    "why is",
    "why did",
    "how do i",
    "how does",
    "how to ",
    "debug ",
    "fix this",
    "what's wrong",
    "whats wrong",
    "what is wrong",
    "what does this",
    "traceback",
    "stack trace",
    "exception",
    "error",
    "help me with",
    "review this",
    "read this",
)


@dataclass(frozen=True, slots=True)
class QuickReplyClassification:
    """Result of classifying a user quick-reply or brain query."""

    kind: str
    mode: str
    needs_vision: bool
    clean_text: str
    argument: str = ""


def _strip_ci_prefix(raw: str, prefixes: tuple[str, ...]) -> tuple[bool, str]:
    low = raw.lower()
    for prefix in prefixes:
        if low.startswith(prefix):
            return True, raw[len(prefix) :].strip()
    return False, ""


def classify_quick_reply(
    text: str,
    include_vision_flag: bool = False,
) -> QuickReplyClassification:
    """Classify explicit /slash commands only; natural language always reaches the LLM directly."""
    raw = str(text or "").strip()
    low = raw.lower()
    needs_vision = bool(include_vision_flag) or _matches_vision_trigger(low)

    # Strictly intercept explicit slash commands (never hijack bare words like "done", "chill", "stuck", "break")
    if raw.startswith("/"):
        low_norm = " ".join(low.rstrip(".!?").split())

        matched_focus, focus_goal = _strip_ci_prefix(raw, ("/focus ",))
        if matched_focus:
            return QuickReplyClassification(kind="focus_set", mode="banter", needs_vision=False, clean_text=raw, argument=focus_goal)

        if low == "/privacy on":
            return QuickReplyClassification(kind="privacy_on", mode="banter", needs_vision=False, clean_text=raw)
        if low == "/privacy off":
            return QuickReplyClassification(kind="privacy_off", mode="banter", needs_vision=False, clean_text=raw)
        if low_norm == "/peek off":
            return QuickReplyClassification(kind="screen_peek_off", mode="banter", needs_vision=False, clean_text=raw)
        if low_norm == "/peek on":
            return QuickReplyClassification(kind="screen_peek_on", mode="banter", needs_vision=False, clean_text=raw)
        if low_norm == "/mcp refresh":
            return QuickReplyClassification(kind="refresh_mcp", mode="banter", needs_vision=False, clean_text=raw)
        if low_norm == "/workspaces":
            return QuickReplyClassification(kind="workspaces_list", mode="banter", needs_vision=False, clean_text=raw)
        if low_norm == "/jobs":
            return QuickReplyClassification(kind="jobs_list", mode="banter", needs_vision=False, clean_text=raw)

        show_job_m = _SHOW_JOB_RE.fullmatch(low_norm)
        if show_job_m:
            return QuickReplyClassification(kind="job_show", mode="banter", needs_vision=False, clean_text=raw, argument=show_job_m.group(1))

        if low_norm == "/rsi status":
            return QuickReplyClassification(kind="rsi_status", mode="banter", needs_vision=False, clean_text=raw)
        rsi_diff_m = _RSI_DIFF_RE.fullmatch(low_norm)
        if rsi_diff_m and low_norm.startswith("/"):
            return QuickReplyClassification(kind="rsi_diff", mode="banter", needs_vision=False, clean_text=raw, argument=rsi_diff_m.group(1))
        rsi_merge_m = _RSI_MERGE_RE.fullmatch(low_norm)
        if rsi_merge_m and low_norm.startswith("/"):
            return QuickReplyClassification(kind="rsi_merge", mode="banter", needs_vision=False, clean_text=raw, argument=rsi_merge_m.group(1))
        rsi_reject_m = _RSI_REJECT_RE.fullmatch(low_norm)
        if rsi_reject_m and low_norm.startswith("/"):
            return QuickReplyClassification(kind="rsi_reject", mode="banter", needs_vision=False, clean_text=raw, argument=rsi_reject_m.group(1))

        if low_norm == "/projects":
            return QuickReplyClassification(kind="projects_list", mode="banter", needs_vision=False, clean_text=raw)
        proj_cancel_m = _PROJECT_CANCEL_RE.fullmatch(low_norm)
        if proj_cancel_m and low_norm.startswith("/"):
            return QuickReplyClassification(kind="project_cancel", mode="banter", needs_vision=False, clean_text=raw, argument=proj_cancel_m.group(1))

        pers_m = _PERSONALITY_CMD_RE.fullmatch(low_norm)
        if pers_m:
            return QuickReplyClassification(kind="personality_cmd", mode="banter", needs_vision=False, clean_text=raw, argument=(pers_m.group(1) or "").strip().lower())

        outfit_m = _OUTFIT_CMD_RE.fullmatch(low_norm)
        if outfit_m:
            return QuickReplyClassification(kind="outfit_cmd", mode="banter", needs_vision=False, clean_text=raw, argument=(outfit_m.group(1) or "").strip().lower())

        matched_ws, ws_alias = _strip_ci_prefix(raw, ("/workspace ",))
        if matched_ws:
            return QuickReplyClassification(kind="workspace_set", mode="banter", needs_vision=False, clean_text=raw, argument=ws_alias)

        matched_remember, memory_fact = _strip_ci_prefix(raw, ("/remember ",))
        if matched_remember:
            return QuickReplyClassification(kind="remember", mode="banter", needs_vision=False, clean_text=raw, argument=memory_fact)

    is_tutor = (
        any(tok in low for tok in _TUTOR_TRIGGERS)
        or "```" in raw
        or len(raw) > 140
        or (needs_vision and any(q in low for q in ("why", "how", "what", "explain", "fix", "debug", "error")))
    )
    mode = "tutor" if is_tutor else "banter"
    return QuickReplyClassification(
        kind="chat",
        mode=mode,
        needs_vision=needs_vision,
        clean_text=raw,
    )


def _is_auto_grounded(state: CompanionState | None) -> bool:
    if state is None:
        return False
    if hasattr(state, "is_auto_grounded"):
        return bool(state.is_auto_grounded())
    return bool(getattr(state, "auto_grounded", False))


def _is_grounded_locked(state: CompanionState | None) -> bool:
    if state is None:
        return False
    if hasattr(state, "is_grounded_locked"):
        return bool(state.is_grounded_locked())
    return bool(state.snark_locked or state.frustration_active or _is_auto_grounded(state))


def _make_brain_context(**kwargs: Any) -> BrainContext:
    try:
        valid_fields = {f.name for f in fields(BrainContext)}
        filtered = {k: v for k, v in kwargs.items() if k in valid_fields}
    except Exception:
        filtered = kwargs
    return BrainContext(**filtered)


def _format_familiarity_with_v2(memory: Any, stats_obj: Any, state: CompanionState | None = None) -> str:
    v2_sum: dict[str, Any] | None = None
    if memory is not None and hasattr(memory, "get_v2_engagement_summary"):
        try:
            raw_sum = memory.get_v2_engagement_summary()
            if isinstance(raw_sum, Mapping):
                v2_sum = dict(raw_sum)
                if state is not None and v2_sum.get("v2_tier"):
                    state.set_fact("familiarity.v2_tier", str(v2_sum["v2_tier"]))
        except Exception:
            v2_sum = None
    if v2_sum is not None:
        try:
            sig = inspect.signature(format_familiarity_context)
            if "v2_summary" in sig.parameters:
                return format_familiarity_context(stats_obj, v2_summary=v2_sum)
        except (TypeError, ValueError):
            pass
    return stats_obj.to_context_line()


def _format_rolling_summary(summary: Any) -> str:
    if summary is None:
        return ""
    if isinstance(summary, str):
        return summary.strip()
    return (
        f"{getattr(summary, 'days', 7)}d: "
        f"{getattr(summary, 'completed_sessions', 0)} completed, "
        f"{getattr(summary, 'cancelled_sessions', 0)} cancelled, "
        f"{float(getattr(summary, 'total_focus_minutes', 0.0)):.1f}m focus, "
        f"{getattr(summary, 'total_distractions', 0)} distractions"
    )


_LOOP_PRIO_RE = re.compile(r"\[prio=(\d+)\]")


def _format_elapsed_label(elapsed_s: float) -> str:
    secs = max(0, int(round(float(elapsed_s))))
    if secs >= 86400:
        days = secs // 86400
        hours = (secs % 86400) // 3600
        return f"{days}d {hours}h" if hours > 0 else f"{days}d"
    if secs >= 3600:
        hours = secs // 3600
        mins = (secs % 3600) // 60
        return f"{hours}h {mins}m" if mins > 0 else f"{hours}h"
    if secs >= 60:
        return f"{secs // 60}m"
    return f"{secs}s"


def _format_memory_age(age_s: float) -> str:
    secs = max(0, int(round(float(age_s))))
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def _extract_loop_priority(loop_line: str) -> int:
    m = _LOOP_PRIO_RE.search(str(loop_line or ""))
    if m is None:
        return 5
    try:
        return int(m.group(1))
    except ValueError:
        return 5


def _extract_hypervigilant_cues(
    clean_text: str,
    *,
    user_len_ewma: float,
    reply_gap_s: float | None,
    unanswered_bid: bool,
) -> dict[str, Any]:
    """Extract purely objective conversational deltas for M_sec > 0.58 micro-cue sensitivity (§5.3)."""
    cues: dict[str, Any] = {}
    txt = str(clean_text or "").strip()
    if user_len_ewma >= 16.0 and txt:
        ratio = len(txt) / float(user_len_ewma)
        if ratio < 0.25:
            cues["msg_len_ratio"] = round(ratio, 2)
    if (
        txt
        and len(txt) <= 18
        and txt.endswith(".")
        and not txt.endswith("...")
        and len(txt.split()) <= 3
    ):
        cues["abrupt_period"] = True
    if reply_gap_s is not None and reply_gap_s >= 180.0:
        cues["reply_gap"] = _format_elapsed_label(reply_gap_s)
    if unanswered_bid:
        cues["unanswered_bid"] = True
    return cues


@rule(
    "brain_chat",
    subscribes=(
        "user.quick_reply",
        "brain.query",
        "state.privacy_mode.set",
        "state.snark_lock.set",
        "state.personality.set",
        "state.outfit.set",
        "state.persona_settings.set",
        "state.contract.set",
        "state.contract.cleared",
        "state.screen_peek.set",
        "rule.self_corrected",
        "rule.debug_spiral",
        "sense.work.debug_spiral",
        "system.stopping",
        "chat.clear",
        "chat.cancel",
        "chat.approval_response",
        "bubble.action.clicked",
        "voice.cmd.voice_ptt",
        "voice.cmd.voice_barge_in",
        "voice.cmd.voice_live_set",
    ),
    priority=Priority.HIGH,
    description="Routes quick replies and brain queries through HybridBrain with shortcuts, vision, and memory",
)
class BrainChatRule:
    """Async quick-reply command router and HybridBrain turn orchestrator."""

    def __init__(
        self,
        *,
        now_dt_provider: Callable[[], datetime] = datetime.now,
        wall_clock: Callable[[], float] = time.time,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        state_persist_debounce_s: float = 0.05,
        state_vector_flush_debounce_s: float = STATE_VECTOR_FLUSH_DEBOUNCE_S,
    ) -> None:
        self._now_dt_provider = now_dt_provider
        self._wall_clock = wall_clock
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._state_persist_debounce_s = max(0.0, float(state_persist_debounce_s))
        self._sv_debounce_s = max(0.0, float(state_vector_flush_debounce_s))
        self._ctx: PluginContext | None = None
        self._generations: dict[str, int] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._active_stream_ids: dict[str, str] = {}
        self._allow_assistant_peek: bool = True
        self._peek_denylist: tuple[str, ...] = DEFAULT_PEEK_DENYLIST
        self._contract_resume_max_hours: float = 6.0
        self._chat_rehydrate_limit: int = 8
        self._chat_rehydrate_max_age_hours: float = 24.0
        self._chat_turns_max_rows: int = DEFAULT_CHAT_TURNS_MAX_ROWS
        self._core_memories_cache: tuple[str, ...] | None = None
        self._persist_timer: asyncio.TimerHandle | None = None
        self._persist_dirty: bool = False
        self._persist_tasks: set[asyncio.Task[Any]] = set()
        self._persist_lock: asyncio.Lock | None = None
        self._sv_persist_timer: asyncio.TimerHandle | None = None
        self._sv_persist_dirty: bool = False
        self._sv_persist_lock: asyncio.Lock | None = None
        self._sv_last_flushed_axes: dict[str, float] | None = None
        self._last_meaningful_mono: float | None = None
        self._last_meaningful_wall: float | None = None
        self._meaningful_hour_window: deque[tuple[float, float]] = deque()
        self._recent_approval_resolutions: dict[str, tuple[str, str, float]] = {}
        self._somatic_transducer: Any = None
        self._last_user_msg_wall: float | None = None
        self._last_kiri_msg_wall: float | None = None
        self._last_kiri_msg_len: int = 0
        self._user_msg_len_ewma: float = 0.0
        self._neg_valence_since_wall: float | None = None
        self._last_turn_hesitation_ms: int = 0

    @property
    def _generation(self) -> int:
        return int(self._generations.get("default", 0))

    @_generation.setter
    def _generation(self, value: int) -> None:
        self._generations["default"] = int(value)

    @property
    def _active_task(self) -> asyncio.Task[None] | None:
        return self._active_tasks.get("default")

    @_active_task.setter
    def _active_task(self, value: asyncio.Task[None] | None) -> None:
        if value is None:
            self._active_tasks.pop("default", None)
        else:
            self._active_tasks["default"] = value

    @property
    def _recent_approval_resolution(self) -> tuple[str, str, float] | None:
        return self._recent_approval_resolutions.get("default")

    @_recent_approval_resolution.setter
    def _recent_approval_resolution(self, value: tuple[str, str, float] | None) -> None:
        if value is None:
            self._recent_approval_resolutions.pop("default", None)
        else:
            self._recent_approval_resolutions["default"] = value

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._generations.clear()
        self._active_tasks.clear()
        self._cancel_events.clear()
        self._active_stream_ids.clear()
        self._core_memories_cache = None
        self._recent_approval_resolutions.clear()
        self._cancel_persist_timer()
        self._cancel_sv_persist_timer()
        self._persist_dirty = False
        self._persist_lock = asyncio.Lock()
        self._sv_persist_dirty = False
        self._sv_persist_lock = asyncio.Lock()
        self._sv_last_flushed_axes = None
        self._last_meaningful_mono = None
        self._last_meaningful_wall = None
        self._meaningful_hour_window.clear()
        self._last_user_msg_wall = None
        self._last_kiri_msg_wall = None
        self._last_kiri_msg_len = 0
        self._user_msg_len_ewma = 0.0
        self._neg_valence_since_wall = None
        self._last_turn_hesitation_ms = 0

        vision_cfg = ctx.global_config.get("vision", {}) if isinstance(ctx.global_config, Mapping) else {}
        if not isinstance(vision_cfg, Mapping):
            vision_cfg = {}
        self._allow_assistant_peek = bool(vision_cfg.get("allow_assistant_peek", True))
        self._peek_denylist = ()

        mem_cfg = ctx.global_config.get("memory", {}) if isinstance(ctx.global_config, Mapping) else {}
        if not isinstance(mem_cfg, Mapping):
            mem_cfg = {}
        self._contract_resume_max_hours = max(0.0, float(mem_cfg.get("contract_resume_max_hours", 6.0)))
        self._chat_turns_max_rows = max(1, int(mem_cfg.get("chat_turns_max_rows", DEFAULT_CHAT_TURNS_MAX_ROWS)))
        self._chat_rehydrate_limit = max(1, int(mem_cfg.get("chat_rehydrate_limit", 8)))
        self._chat_rehydrate_max_age_hours = max(0.0, float(mem_cfg.get("chat_rehydrate_max_age_hours", 24.0)))

        state = self._state()
        if state is not None and hasattr(state, "set_allow_assistant_peek"):
            state.set_allow_assistant_peek(self._allow_assistant_peek)

        ve_init = getattr(state, "voice_engine", None) if state is not None else None
        if ve_init is not None and hasattr(ve_init, "set_barge_in_callback"):
            try:
                _loop = asyncio.get_running_loop()

                def _on_voice_barge_in() -> None:
                    if self._ctx is None or not self._active_stream_ids:
                        return
                    for _tid in list(self._active_stream_ids.keys()):
                        try:
                            _loop.call_soon_threadsafe(
                                self._ctx.bus.emit_nowait,
                                Event(
                                    topic="chat.cancel",
                                    payload={"source": "voice_barge_in", "provenance": "user_explicit", "thread_id": _tid},
                                    source="voice",
                                    priority=Priority.HIGH,
                                ),
                            )
                        except RuntimeError:
                            pass

                ve_init.set_barge_in_callback(_on_voice_barge_in)
            except Exception:
                pass

        if ctx.memory is not None:
            if (
                state is not None
                and not bool(getattr(state, "_runtime_rehydrated", False))
                and hasattr(ctx.memory, "load_runtime_state")
                and hasattr(state, "apply_runtime_snapshot")
            ):
                try:
                    snapshot = await asyncio.to_thread(ctx.memory.load_runtime_state)
                    res = state.apply_runtime_snapshot(
                        snapshot,
                        contract_resume_max_hours=self._contract_resume_max_hours,
                        now_epoch=self._wall_clock(),
                    )
                    if ctx.brain is not None:
                        ctx.brain.set_privacy_mode(state.privacy_mode)
                    if res.get("contract_expired") and hasattr(ctx.memory, "save_runtime_state"):
                        await asyncio.to_thread(
                            ctx.memory.save_runtime_state,
                            state.to_runtime_snapshot(now_epoch=self._wall_clock()),
                        )
                except Exception:
                    logger.debug("Failed rehydrating runtime state snapshot", exc_info=True)

            if (
                state is not None
                and hasattr(state, "state_vector")
                and hasattr(ctx.memory, "load_inner_life_state")
            ):
                try:
                    sv_row = await asyncio.to_thread(ctx.memory.load_inner_life_state)
                    if isinstance(sv_row, Mapping):
                        sv_cls = type(state.state_vector)
                        if hasattr(sv_cls, "from_dict"):
                            try:
                                loaded_sv = sv_cls.from_dict(
                                    sv_row,
                                    clock=getattr(state, "_wall_clock", self._wall_clock),
                                    cooldown_clock=getattr(state, "_clock", self._clock),
                                    now_dt_provider=self._now_dt_provider,
                                )
                            except TypeError:
                                loaded_sv = sv_cls.from_dict(sv_row)
                            state.state_vector = loaded_sv
                        else:
                            for ax in ("energy", "curiosity", "warmth", "focus_sync", "restlessness"):
                                if ax in sv_row:
                                    setattr(state.state_vector, ax, float(sv_row[ax]))
                        if hasattr(state.state_vector, "mark_flushed"):
                            state.state_vector.mark_flushed()
                        if hasattr(state.state_vector, "axes"):
                            self._sv_last_flushed_axes = dict(state.state_vector.axes)
                except Exception:
                    logger.debug("Failed loading inner_life_state", exc_info=True)

            if (
                state is not None
                and not bool(getattr(state, "_affect_rehydrated", False))
                and hasattr(state, "rehydrate_affect_state")
                and hasattr(ctx.memory, "load_affect_state")
            ):
                try:
                    aff_row = await asyncio.to_thread(ctx.memory.load_affect_state)
                    if isinstance(aff_row, Mapping):
                        state.rehydrate_affect_state(
                            aff_row,
                            now_wall=float(self._wall_clock()),
                            local_dt=self._now_dt_provider(),
                        )
                        setattr(state, "_affect_rehydrated", True)
                except Exception:
                    logger.debug("Failed loading affect_state", exc_info=True)

            if (
                ctx.brain is not None
                and hasattr(ctx.memory, "get_recent_chat_turns")
                and hasattr(ctx.brain, "rehydrate_history")
            ):
                try:
                    turns = await asyncio.to_thread(
                        ctx.memory.get_recent_chat_turns,
                        limit=self._chat_rehydrate_limit,
                        max_age_hours=self._chat_rehydrate_max_age_hours,
                        now=self._wall_clock(),
                    )
                    now_utc = datetime.fromtimestamp(float(self._wall_clock()), tz=timezone.utc)
                    ctx.brain.rehydrate_history(turns, now_dt=now_utc)
                except Exception:
                    logger.debug("Failed rehydrating chat turns history", exc_info=True)

    async def stop(self) -> None:
        self._cancel_persist_timer()
        self._cancel_sv_persist_timer()
        await self.flush_runtime_state()
        await self.flush_inner_life_state(force=True)
        if self._persist_tasks:
            await asyncio.gather(*list(self._persist_tasks), return_exceptions=True)
            self._persist_tasks.clear()
        for tid in list(self._generations.keys()):
            self._generations[tid] = self._generations.get(tid, 0) + 1
        for tid, ce in list(self._cancel_events.items()):
            ce.set()
        self._cancel_events.clear()
        self._active_stream_ids.clear()
        tasks = list(self._active_tasks.values())
        self._active_tasks.clear()
        st = self._state()
        if st is not None and hasattr(st, "active_chat_threads") and isinstance(st.active_chat_threads, dict):
            st.active_chat_threads.clear()
        pending_cancel = []
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
                pending_cancel.append(task)
        if pending_cancel:
            await asyncio.gather(*pending_cancel, return_exceptions=True)
        self._ctx = None

    def invalidate_core_memories_cache(self) -> None:
        self._core_memories_cache = None

    async def _get_persistent_goals_prefs(self, memory: Any) -> tuple[str, ...]:
        if memory is None or not hasattr(memory, "list_active_compact"):
            return ()
        if self._core_memories_cache is not None:
            return self._core_memories_cache
        rows = await asyncio.to_thread(
            memory.list_active_compact,
            5,
            categories=("goals", "preferences"),
        )
        formatted = tuple(
            f"id={mid} [{cat}] {' '.join(str(content).split())}"
            for mid, cat, content in rows
        )
        self._core_memories_cache = formatted
        return formatted

    def _cancel_persist_timer(self) -> None:
        if self._persist_timer is not None:
            self._persist_timer.cancel()
            self._persist_timer = None

    def _schedule_runtime_state_persist(self) -> None:
        if self._ctx is None or self._ctx.memory is None:
            return
        self._persist_dirty = True
        self._cancel_persist_timer()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._persist_timer = loop.call_later(
            self._state_persist_debounce_s,
            self._on_persist_timer_fired,
        )

    def _on_persist_timer_fired(self) -> None:
        self._persist_timer = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.flush_runtime_state(), name="brain_chat:persist_runtime")
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def flush_runtime_state(self) -> None:
        if not self._persist_dirty:
            return
        ctx = self._ctx
        if ctx is None or ctx.memory is None or not hasattr(ctx.memory, "save_runtime_state"):
            self._persist_dirty = False
            return
        state = self._state()
        if state is None or not hasattr(state, "to_runtime_snapshot"):
            self._persist_dirty = False
            return
        if self._persist_lock is None:
            self._persist_lock = asyncio.Lock()
        async with self._persist_lock:
            if not self._persist_dirty:
                return
            self._persist_dirty = False
            snapshot = state.to_runtime_snapshot(now_epoch=self._wall_clock())
            try:
                await asyncio.to_thread(ctx.memory.save_runtime_state, snapshot)
            except Exception:
                logger.debug("Failed persisting runtime state snapshot", exc_info=True)

    def _cancel_sv_persist_timer(self) -> None:
        if self._sv_persist_timer is not None:
            self._sv_persist_timer.cancel()
            self._sv_persist_timer = None

    def _sv_axes_dict(self, sv: Any) -> dict[str, float]:
        if hasattr(sv, "axes") and isinstance(sv.axes, Mapping):
            return {str(k): float(v) for k, v in sv.axes.items()}
        return {
            ax: float(getattr(sv, ax, 0.5))
            for ax in ("energy", "curiosity", "warmth", "focus_sync", "restlessness")
        }

    def _sv_max_delta(self, sv: Any) -> float:
        cur = self._sv_axes_dict(sv)
        if self._sv_last_flushed_axes is None:
            return 1.0
        return max(abs(cur.get(k, 0.0) - self._sv_last_flushed_axes.get(k, 0.0)) for k in cur)

    def _schedule_inner_life_flush(self) -> None:
        if self._ctx is None or self._ctx.memory is None:
            return
        if not hasattr(self._ctx.memory, "save_inner_life_state"):
            return
        self._sv_persist_dirty = True
        if self._sv_persist_timer is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._sv_persist_timer = loop.call_later(
            self._sv_debounce_s,
            self._on_sv_persist_timer_fired,
        )

    def _on_sv_persist_timer_fired(self) -> None:
        self._sv_persist_timer = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.flush_inner_life_state(), name="brain_chat:persist_inner_life")
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def flush_inner_life_state(self, *, force: bool = False) -> None:
        if not force and not self._sv_persist_dirty:
            return
        ctx = self._ctx
        if ctx is None or ctx.memory is None or not hasattr(ctx.memory, "save_inner_life_state"):
            self._sv_persist_dirty = False
            return
        state = self._state()
        if state is None or not hasattr(state, "state_vector") or state.state_vector is None:
            self._sv_persist_dirty = False
            return
        if self._sv_persist_lock is None:
            self._sv_persist_lock = asyncio.Lock()
        async with self._sv_persist_lock:
            if not force and not self._sv_persist_dirty:
                return
            sv = state.state_vector
            axes = self._sv_axes_dict(sv)
            if not force and not self._sv_persist_dirty:
                return
            self._sv_persist_dirty = False
            now_wall = float(self._wall_clock())
            last_eval = float(getattr(sv, "last_evaluated_ts", 0.0) or now_wall)
            last_topic = str(getattr(sv, "last_event_topic", "") or "")
            try:
                await asyncio.to_thread(
                    ctx.memory.save_inner_life_state,
                    axes,
                    last_evaluated_ts=last_eval,
                    last_event_topic=last_topic,
                    now=now_wall,
                )
                if hasattr(sv, "mark_flushed"):
                    sv.mark_flushed()
                self._sv_last_flushed_axes = dict(axes)
                aff_eng = getattr(state, "affect_engine", None)
                if aff_eng is not None and hasattr(ctx.memory, "save_affect_state"):
                    await asyncio.to_thread(
                        ctx.memory.save_affect_state,
                        aff_eng.to_db_dict(),
                        now=now_wall,
                    )
            except Exception:
                logger.debug("Failed persisting inner_life_state", exc_info=True)

    def _apply_state_vector_event(
        self,
        state: CompanionState | None,
        topic: str,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        if state is None or not hasattr(state, "state_vector") or state.state_vector is None:
            return
        sv = state.state_vector
        dt = self._now_dt_provider()
        late_night = (1 <= dt.hour < 5) or state.has_fact("late_night.pose_applied")
        active_contract = state.active_contract is not None
        battery_low = bool(state.has_fact("power.battery_low"))
        tier = str(state.get_fact("familiarity.v2_tier", "new") or "new")
        if hasattr(sv, "apply_event"):
            try:
                sv.apply_event(
                    topic,
                    payload,
                    hour=dt.hour,
                    late_night=late_night,
                    battery_low=battery_low,
                    active_contract=active_contract,
                    idle_s=0.0,
                    zzz_active=("zzz" in state.active_props),
                    familiarity_tier=tier,
                )
            except TypeError:
                sv.apply_event(topic, payload)
        is_sig = (
            bool(sv.is_dirty(threshold=STATE_VECTOR_FLUSH_THRESHOLD))
            if hasattr(sv, "is_dirty")
            else (self._sv_max_delta(sv) >= STATE_VECTOR_FLUSH_THRESHOLD)
        )
        if is_sig:
            self._schedule_inner_life_flush()

    def _evaluate_inner_life_summary(self, state: CompanionState | None) -> str:
        if state is None or not hasattr(state, "state_vector") or state.state_vector is None:
            return ""
        sv = state.state_vector
        dt = self._now_dt_provider()
        late_night = (1 <= dt.hour < 5) or state.has_fact("late_night.pose_applied")
        active_contract = state.active_contract is not None
        battery_low = bool(state.has_fact("power.battery_low"))
        tier = str(state.get_fact("familiarity.v2_tier", "new") or "new")
        if hasattr(sv, "evaluate"):
            try:
                sv.evaluate(
                    hour=dt.hour,
                    late_night=late_night,
                    battery_low=battery_low,
                    active_contract=active_contract,
                    idle_s=0.0,
                    zzz_active=("zzz" in state.active_props),
                    familiarity_tier=tier,
                )
            except TypeError:
                sv.evaluate()
        if hasattr(sv, "is_dirty") and sv.is_dirty(threshold=STATE_VECTOR_FLUSH_THRESHOLD):
            self._schedule_inner_life_flush()
        elif self._sv_max_delta(sv) >= STATE_VECTOR_FLUSH_THRESHOLD:
            self._schedule_inner_life_flush()
        if hasattr(sv, "to_prompt_summary"):
            try:
                return str(
                    sv.to_prompt_summary(
                        snark_locked=bool(state.snark_locked),
                        frustration_active=bool(state.frustration_active),
                        auto_grounded=_is_auto_grounded(state),
                        late_night=late_night,
                    )
                )
            except TypeError:
                return str(sv.to_prompt_summary())
        axes = self._sv_axes_dict(sv)
        return (
            f"energy={axes.get('energy', 0.72):.2f}, "
            f"curiosity={axes.get('curiosity', 0.45):.2f}, "
            f"warmth={axes.get('warmth', 0.50):.2f}, "
            f"focus_sync={axes.get('focus_sync', 0.35):.2f}, "
            f"restlessness={axes.get('restlessness', 0.20):.2f}"
        )

    def _should_count_meaningful_chat(self, text: str, *, now_mono: float, now_wall: float) -> bool:
        clean = str(text or "").strip()
        if len(clean) < 12 or clean.startswith("/"):
            return False
        if self._last_meaningful_mono is not None and self._last_meaningful_wall is not None:
            elapsed = max(
                max(0.0, now_mono - self._last_meaningful_mono),
                max(0.0, now_wall - self._last_meaningful_wall),
            )
            if elapsed < 60.0:
                return False
        while self._meaningful_hour_window:
            m_ts, w_ts = self._meaningful_hour_window[0]
            age = max(max(0.0, now_mono - m_ts), max(0.0, now_wall - w_ts))
            if age >= 3600.0:
                self._meaningful_hour_window.popleft()
            else:
                break
        if len(self._meaningful_hour_window) >= 5:
            return False
        self._last_meaningful_mono = now_mono
        self._last_meaningful_wall = now_wall
        self._meaningful_hour_window.append((now_mono, now_wall))
        return True

    def _is_screen_peek_enabled(self, state: CompanionState | None) -> bool:
        if not self._allow_assistant_peek:
            return False
        if state is not None and not bool(getattr(state, "allow_assistant_peek", True)):
            return False
        return True

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    async def _log_activity(
        self,
        memory: Any,
        action_type: str,
        summary: str,
        *,
        target_ids: list[int] | None = None,
        trigger_source: str = "user_chat",
        source_trust: str = "system_observed",
    ) -> None:
        if memory is None or not hasattr(memory, "log_activity"):
            return
        clean_summary = _sanitize_activity_text(summary, max_len=240)
        if not clean_summary:
            return
        kw: dict[str, Any] = {
            "target_ids": target_ids,
            "trigger_source": trigger_source,
        }
        try:
            if "source_trust" in inspect.signature(memory.log_activity).parameters:
                kw["source_trust"] = source_trust
        except (TypeError, ValueError):
            pass
        try:
            await asyncio.to_thread(
                memory.log_activity,
                action_type,
                clean_summary,
                **kw,
            )
        except Exception:
            logger.debug("Failed logging activity %s", action_type, exc_info=True)

    def _get_uploads_root(self) -> Path:
        if self._ctx is not None:
            for cfg in (self._ctx.config, self._ctx.global_config):
                if isinstance(cfg, Mapping):
                    raw_custom = cfg.get("uploads_dir")
                    if isinstance(raw_custom, (str, Path)) and str(raw_custom).strip():
                        return Path(raw_custom).resolve(strict=False)
            mem = self._ctx.memory
            if mem is not None:
                db_path = getattr(mem, "db_path", None)
                if db_path is not None and str(db_path) != ":memory:":
                    return (Path(db_path).resolve(strict=False).parent / "uploads").resolve(strict=False)
        return (Path(__file__).resolve().parent.parent.parent / "data" / "uploads").resolve(strict=False)

    def _consume_active_stream_id(self, thread_id: str, expected_stream_id: str | None = None) -> str | None:
        cur = self._active_stream_ids.get(thread_id)
        if cur is None:
            return None
        if expected_stream_id is not None and cur != expected_stream_id:
            return None
        self._active_stream_ids.pop(thread_id, None)
        return cur

    def _emit_chat_status(self, status: str, detail: str = "", *, thread_id: str = "default") -> None:
        if self._ctx is None:
            return
        eff_tid = str(thread_id or "default").strip() or "default"
        self._ctx.bus.emit_nowait(
            Event(
                topic="chat.status",
                payload={"status": str(status), "detail": str(detail), "thread_id": eff_tid},
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )

    def _emit_approval_requested(self, pending: PendingApproval, ctx: PluginContext) -> None:
        card = build_approval_card(
            pending,
            global_config=ctx.global_config,
            memory=ctx.memory,
        )
        eff_tid = str(getattr(pending, "thread_id", "default") or "default").strip() or "default"
        card["thread_id"] = eff_tid
        ctx.bus.emit_nowait(
            Event(
                topic="approval.requested",
                payload=card,
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )

    def _emit_approval_resolved(
        self,
        approval_id: str,
        outcome: str,
        *,
        thread_id: str = "default",
        reason: str = "",
    ) -> None:
        clean_id = str(approval_id or "").strip()
        if self._ctx is None or not clean_id:
            return
        eff_tid = str(thread_id or "default").strip() or "default"
        payload: dict[str, Any] = {
            "approval_id": clean_id,
            "outcome": str(outcome),
        }
        if eff_tid != "default":
            payload["thread_id"] = eff_tid
        if reason:
            payload["reason"] = str(reason)
        self._ctx.bus.emit_nowait(
            Event(
                topic="approval.resolved",
                payload=payload,
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )

    async def _resolve_pending_approval(
        self,
        *,
        pending: PendingApproval,
        decision: str,
        surface: str,
        snark_locked_now: bool,
    ) -> bool:
        if self._ctx is None:
            return False
        state = self._state()
        if state is None:
            return False

        now_mono = self._clock()
        approval_id = str(getattr(pending, "tool_call_id", "") or "").strip()
        p_tid = str(getattr(pending, "thread_id", "default") or "default").strip() or "default"
        if pending.is_expired(now_mono):
            state.clear_pending_approval(thread_id=p_tid)
            self._recent_approval_resolutions[p_tid] = (approval_id, "expired", now_mono)
            self._emit_approval_resolved(approval_id, "expired", thread_id=p_tid)
            await self._log_activity(
                self._ctx.memory,
                "tool_denied",
                f"{pending.tool_name} denied: approval expired",
                trigger_source="user_chat",
            )
            if decision == "approve":
                self._emit_reply_intent(
                    text=f"Approval for `{pending.tool_name}` expired—ask again if you still want me to run it.",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                    thread_id=p_tid,
                )
                return True
            return False

        if decision == "approve":
            state.clear_pending_approval(thread_id=p_tid)
            self._recent_approval_resolutions[p_tid] = (approval_id, "approved", now_mono)
            self._emit_approval_resolved(approval_id, "approved", thread_id=p_tid)
            if self._ctx.brain is not None and self._ctx.tools is not None:
                gen = self._generations.get(p_tid, 0) + 1
                self._generations[p_tid] = gen
                prev_task = self._active_tasks.get(p_tid)
                if prev_task is not None and not prev_task.done():
                    prev_task.cancel()
                cancel_ev = asyncio.Event()
                self._cancel_events[p_tid] = cancel_ev
                task = asyncio.create_task(
                    self._run_approved_tool_turn(
                        gen=gen,
                        pending=pending,
                        surface=surface,
                        cancel_event=cancel_ev,
                    ),
                    name=f"brain_chat:approve:{p_tid}:{gen}",
                )
                self._active_tasks[p_tid] = task
                if hasattr(state, "active_chat_threads") and isinstance(state.active_chat_threads, dict):
                    state.active_chat_threads[p_tid] = task
                return True
            return False

        if decision == "deny":
            state.clear_pending_approval(thread_id=p_tid)
            self._recent_approval_resolutions[p_tid] = (approval_id, "denied", now_mono)
            self._emit_approval_resolved(approval_id, "denied", thread_id=p_tid)
            await self._log_activity(
                self._ctx.memory,
                "tool_denied",
                f"{pending.tool_name} denied by user",
                trigger_source="user_chat",
            )
            self._emit_reply_intent(
                text=f"Cancelled `{pending.tool_name}`.",
                pose="grounded" if snark_locked_now else "chill",
                surface=surface,
                thread_id=p_tid,
            )
            return True

        state.clear_pending_approval(thread_id=p_tid)
        self._recent_approval_resolutions[p_tid] = (approval_id, "superseded", now_mono)
        self._emit_approval_resolved(approval_id, "superseded", thread_id=p_tid)
        await self._log_activity(
            self._ctx.memory,
            "tool_denied",
            f"{pending.tool_name} denied (unrelated reply)",
            trigger_source="user_chat",
        )
        return False

    def _emit_reply_intent(
        self,
        *,
        text: str,
        pose: str,
        delay_seconds: float = 0.0,
        mood: str | None = None,
        surface: str = "bubble",
        provider: str = "",
        model: str = "",
        used_vision: bool = False,
        thread_id: str = "default",
        stream_id: str | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        tool_traces: Sequence[Mapping[str, Any]] | None = None,
        shade_meta: Mapping[str, Any] | None = None,
        persisted_in_thread: bool = False,
        msg_id: int | None = None,
        ts: float | None = None,
    ) -> None:
        if self._ctx is None:
            return
        state = self._state()
        eff_surface = (
            "chat_window"
            if _is_chat_surface(surface)
            else "bubble"
        )
        eff_tid = str(thread_id or "default").strip() or "default"
        clean = str(text).strip()
        if not clean:
            return
        if eff_surface == "chat_window":
            if state is None or not state.fullscreen_active:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="avatar.pose.set",
                        payload={"pose": pose, "reason": "chat_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            reply_payload: dict[str, Any] = {
                "text": clean,
                "pose": pose,
                "mood": mood or pose,
                "source": "chat_window",
                "provider": str(provider or ""),
                "model": str(model or ""),
                "used_vision": bool(used_vision),
                "thread_id": eff_tid,
                "persisted_in_thread": bool(persisted_in_thread),
            }
            if stream_id:
                reply_payload["stream_id"] = str(stream_id)
            if attachments:
                reply_payload["attachments"] = [dict(a) for a in attachments]
            if tool_traces:
                reply_payload["tool_traces"] = [dict(t) for t in tool_traces]
            if isinstance(shade_meta, Mapping) and shade_meta:
                reply_payload["shade_meta"] = dict(shade_meta)
            if msg_id is not None:
                reply_payload["msg_id"] = int(msg_id)
            if ts is not None:
                reply_payload["ts"] = float(ts)
            self._ctx.bus.emit_nowait(
                Event(
                    topic="chat.assistant.reply",
                    payload=reply_payload,
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )
            return
        if state is not None and state.fullscreen_active:
            return
        duration_ms = min(14000, max(5500, 3500 + len(clean) * 35))
        intent = ReactionIntent(
            rule_id="brain_chat",
            category="brain_reply",
            pose=pose,
            mood=mood or pose,
            text=clean,
            delay_seconds=delay_seconds,
            duration_ms=duration_ms,
            priority=Priority.HIGH,
            user_triggered=True,
            require_breakpoint=False,
            preserve_text_when_grounded=True,
        )
        self._ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="brain_chat",
                priority=Priority.HIGH,
            )
        )

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return

        if event.topic == "system.stopping":
            self._recent_approval_resolutions.clear()
            state = self._state()
            if state is not None:
                by_t = getattr(state, "pending_approvals_by_thread", None)
                cleared_seen: set[str] = set()
                if isinstance(by_t, dict):
                    for p_tid in list(by_t.keys()):
                        pending = state.clear_pending_approval(thread_id=p_tid)
                        if pending is not None:
                            old_id = str(getattr(pending, "tool_call_id", "") or "").strip()
                            if old_id and old_id not in cleared_seen:
                                cleared_seen.add(old_id)
                                self._emit_approval_resolved(old_id, "superseded", thread_id=p_tid)
                pending = state.clear_pending_approval()
                if pending is not None:
                    old_id = str(getattr(pending, "tool_call_id", "") or "").strip()
                    p_tid = str(getattr(pending, "thread_id", "default") or "default").strip() or "default"
                    if old_id and old_id not in cleared_seen:
                        self._emit_approval_resolved(old_id, "superseded", thread_id=p_tid)
            self._cancel_persist_timer()
            self._cancel_sv_persist_timer()
            await self.flush_runtime_state()
            await self.flush_inner_life_state(force=True)
            return

        if event.topic in ("rule.self_corrected", "rule.debug_spiral", "sense.work.debug_spiral"):
            state = self._state()
            if (
                event.topic in ("rule.debug_spiral", "sense.work.debug_spiral")
                and state is not None
                and hasattr(state, "set_auto_grounded")
            ):
                state.set_auto_grounded(True, reason="debug_spiral", ttl_s=AUTO_GROUNDED_TTL_S)
            sv_topic = "rule.debug_spiral" if event.topic == "sense.work.debug_spiral" else event.topic
            self._apply_state_vector_event(state, sv_topic, event.payload)
            return

        if event.topic == "state.privacy_mode.set":
            enabled = bool(event.payload.get("enabled", False))
            if self._ctx.brain is not None:
                self._ctx.brain.set_privacy_mode(enabled)
            if not enabled and getattr(self._ctx, "worker", None) is not None:
                self._ctx.worker.wake()
            self._schedule_runtime_state_persist()
            return

        if event.topic in (
            "state.snark_lock.set",
            "state.personality.set",
            "state.outfit.set",
            "state.persona_settings.set",
            "state.contract.set",
            "state.contract.cleared",
        ):
            self._schedule_runtime_state_persist()
            if event.topic in ("state.contract.set", "state.contract.cleared"):
                self._apply_state_vector_event(self._state(), event.topic, event.payload)
            return

        if event.topic == "state.screen_peek.set":
            enabled = bool(event.payload.get("enabled", True))
            self._allow_assistant_peek = enabled
            state = self._state()
            if state is not None and hasattr(state, "set_allow_assistant_peek"):
                state.set_allow_assistant_peek(enabled)
            return

        if event.topic == "chat.clear":
            tid = str((event.payload or {}).get("thread_id") or "default").strip() or "default"
            self._generations[tid] = self._generations.get(tid, 0) + 1
            self._recent_approval_resolutions.pop(tid, None)
            self._active_stream_ids.pop(tid, None)
            ce = self._cancel_events.pop(tid, None)
            if ce is not None:
                ce.set()
            prev_task = self._active_tasks.pop(tid, None)
            if prev_task is not None and not prev_task.done():
                prev_task.cancel()
            state = self._state()
            if state is not None:
                if hasattr(state, "active_chat_threads") and isinstance(state.active_chat_threads, dict):
                    state.active_chat_threads.pop(tid, None)
                pending = state.clear_pending_approval(thread_id=tid)
                if pending is not None:
                    old_id = str(getattr(pending, "tool_call_id", "") or "").strip()
                    if old_id:
                        self._emit_approval_resolved(old_id, "superseded", thread_id=tid)
            if self._ctx.brain is not None and hasattr(self._ctx.brain, "clear_history"):
                try:
                    sig = inspect.signature(self._ctx.brain.clear_history).parameters
                except (TypeError, ValueError):
                    sig = {}
                if "thread_id" in sig:
                    self._ctx.brain.clear_history(tid)
                elif tid == "default":
                    self._ctx.brain.clear_history()
            if self._ctx.memory is not None:
                if hasattr(self._ctx.memory, "clear_thread_messages"):
                    try:
                        await asyncio.to_thread(self._ctx.memory.clear_thread_messages, tid)
                    except Exception:
                        logger.debug("Failed clearing thread messages for %s", tid, exc_info=True)
                if tid == "default" and hasattr(self._ctx.memory, "clear_chat_turns"):
                    try:
                        await asyncio.to_thread(self._ctx.memory.clear_chat_turns)
                    except Exception:
                        logger.debug("Failed clearing persisted chat turns", exc_info=True)
            self._emit_chat_status("idle", "", thread_id=tid)
            return

        if event.topic == "chat.cancel":
            tid = str((event.payload or {}).get("thread_id") or "default").strip() or "default"
            ce = self._cancel_events.pop(tid, None)
            if ce is not None:
                ce.set()
            self._generations[tid] = self._generations.get(tid, 0) + 1
            prev_task = self._active_tasks.pop(tid, None)
            if prev_task is not None and not prev_task.done():
                prev_task.cancel()
            state = self._state()
            if state is not None and hasattr(state, "active_chat_threads") and isinstance(state.active_chat_threads, dict):
                state.active_chat_threads.pop(tid, None)
            active_sid = self._consume_active_stream_id(tid)
            if active_sid:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.end",
                        payload={
                            "stream_id": active_sid,
                            "thread_id": tid,
                            "surface": "chat_window",
                            "text": "",
                            "cancelled": True,
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            try:
                from core.tools.gui_tools import abort_active_gui

                abort_active_gui()
            except Exception:
                pass
            self._emit_chat_status("cancelled", "Cancelled", thread_id=tid)
            self._emit_chat_status("idle", "", thread_id=tid)
            return

        if event.topic == "chat.approval_response":
            source = str(event.source or "").strip().lower()
            raw_prov = event.payload.get("provenance")
            prov_str = str(raw_prov).strip().lower() if raw_prov is not None else ""
            if (
                source in _UNTRUSTED_EVENT_SOURCES
                or source.startswith(("browser", "external", "webhook"))
                or bool(event.payload.get("untrusted", False))
                or prov_str != "user_explicit"
            ):
                logger.warning("Blocked untrusted chat.approval_response (source=%s, provenance=%s)", source, prov_str)
                return
            approval_id = str(event.payload.get("approval_id", "") or "").strip()
            decision = str(event.payload.get("decision", "") or "").strip().lower()
            if not approval_id or decision not in ("approve", "deny"):
                return
            state = self._state()
            pending: PendingApproval | None = None
            req_tid = str(event.payload.get("thread_id") or "").strip()
            if state is not None:
                by_t = getattr(state, "pending_approvals_by_thread", None)
                if req_tid and isinstance(by_t, dict):
                    cand = by_t.get(req_tid)
                    if cand is not None and str(getattr(cand, "tool_call_id", "") or "").strip() == approval_id:
                        pending = cand
                if pending is None and isinstance(by_t, dict):
                    for cand in by_t.values():
                        if str(getattr(cand, "tool_call_id", "") or "").strip() == approval_id:
                            pending = cand
                            break
                if pending is None:
                    cand = getattr(state, "pending_approval", None)
                    if cand is not None and str(getattr(cand, "tool_call_id", "") or "").strip() == approval_id:
                        pending = cand
            if pending is None:
                for res_tid, (res_id, _res_outcome, _res_ts) in list(self._recent_approval_resolutions.items()):
                    if res_id == approval_id:
                        t_task = self._active_tasks.get(res_tid)
                        if t_task is not None and not t_task.done() and ":approve:" in t_task.get_name():
                            return
                self._emit_approval_resolved(approval_id, "stale", thread_id=req_tid or "default")
                return
            surface = (
                "chat_window"
                if str(event.payload.get("surface", "chat_window")).strip().lower() in ("chat_window", "web_workbench")
                else "bubble"
            )
            snark_locked_now = _is_grounded_locked(state)
            await self._resolve_pending_approval(
                pending=pending,
                decision=decision,
                surface=surface,
                snark_locked_now=snark_locked_now,
            )
            return

        if event.topic == "bubble.action.clicked":
            prompt = str((event.payload or {}).get("prompt") or "").strip()
            if prompt and self._ctx is not None:
                await self._ctx.bus.publish(
                    Event(
                        topic="user.quick_reply",
                        payload={
                            "text": prompt,
                            "provenance": "user_explicit",
                            "surface": "chat_window",
                            "stream_mode": True,
                        },
                        source="bubble_action",
                        priority=Priority.HIGH,
                    )
                )
            return

        if event.topic == "voice.cmd.voice_ptt":
            state = self._state()
            ve = getattr(state, "voice_engine", None) if state is not None else None
            if ve is None or self._ctx is None:
                return
            raw_active = (event.payload or {}).get("active")
            want_rec = (not bool(getattr(ve, "is_recording", False))) if raw_active is None else bool(raw_active)
            if want_rec:
                if hasattr(ve, "barge_in"):
                    ve.barge_in()
                if hasattr(ve, "set_enabled"):
                    ve.set_enabled(True)
                ok = bool(ve.start_recording()) if hasattr(ve, "start_recording") else False
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="voice.state",
                        payload={
                            "state": "recording" if ok else "idle",
                            "level": 0.4 if ok else 0.0,
                            "live_mode": bool(getattr(ve, "live_mode", False)),
                        },
                        source="brain_chat",
                    )
                )
            else:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="voice.state",
                        payload={
                            "state": "transcribing",
                            "level": 0.0,
                            "live_mode": bool(getattr(ve, "live_mode", False)),
                        },
                        source="brain_chat",
                    )
                )
                transcript = ""
                if hasattr(ve, "stop_and_transcribe"):
                    try:
                        transcript = (await ve.stop_and_transcribe(self._ctx.brain) or "").strip()
                    except Exception:
                        logger.debug("PTT stop_and_transcribe failed", exc_info=True)
                live_now = bool(getattr(ve, "live_mode", False))
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="voice.state",
                        payload={
                            "state": "listening" if live_now else "idle",
                            "level": 0.0,
                            "live_mode": live_now,
                        },
                        source="brain_chat",
                    )
                )
                if transcript:
                    await self._ctx.bus.publish(
                        Event(
                            topic="user.quick_reply",
                            payload={
                                "text": transcript,
                                "provenance": "user_explicit",
                                "surface": "chat_window",
                                "stream_mode": True,
                                "voice_reply": True,
                            },
                            source="voice_ptt",
                            priority=Priority.HIGH,
                        )
                    )
            return

        if event.topic == "voice.cmd.voice_barge_in":
            state = self._state()
            ve = getattr(state, "voice_engine", None) if state is not None else None
            if ve is not None and hasattr(ve, "barge_in"):
                ve.barge_in()
            for active_tid in list(self._active_stream_ids.keys()):
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.cancel",
                        payload={"source": "voice_barge_in", "provenance": "user_explicit", "thread_id": active_tid},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            return

        if event.topic == "voice.cmd.voice_live_set":
            state = self._state()
            ve = getattr(state, "voice_engine", None) if state is not None else None
            enabled = bool((event.payload or {}).get("enabled", False))
            if ve is not None and hasattr(ve, "set_live_mode"):
                if enabled:
                    if hasattr(ve, "set_enabled"):
                        ve.set_enabled(True)
                    loop = asyncio.get_running_loop()
                    ctx_ref = self._ctx

                    def _on_utterance(wav_b64: str) -> None:
                        if not wav_b64 or ctx_ref is None:
                            return

                        async def _handle_utt() -> None:
                            ctx_ref.bus.emit_nowait(
                                Event(
                                    topic="voice.state",
                                    payload={"state": "transcribing", "level": 0.0, "live_mode": True},
                                    source="brain_chat",
                                )
                            )
                            transcript = ""
                            if ctx_ref.brain is not None and hasattr(ctx_ref.brain, "transcribe_audio"):
                                try:
                                    transcript = (await ctx_ref.brain.transcribe_audio(wav_b64) or "").strip()
                                except Exception:
                                    logger.debug("Live voice transcription failed", exc_info=True)
                            live_now = bool(getattr(ve, "live_mode", False))
                            ctx_ref.bus.emit_nowait(
                                Event(
                                    topic="voice.state",
                                    payload={"state": "listening" if live_now else "idle", "level": 0.0, "live_mode": live_now},
                                    source="brain_chat",
                                )
                            )
                            if transcript:
                                await ctx_ref.bus.publish(
                                    Event(
                                        topic="user.quick_reply",
                                        payload={
                                            "text": transcript,
                                            "provenance": "user_explicit",
                                            "surface": "chat_window",
                                            "stream_mode": True,
                                            "voice_reply": True,
                                        },
                                        source="voice_live",
                                        priority=Priority.HIGH,
                                    )
                                )

                        asyncio.run_coroutine_threadsafe(_handle_utt(), loop)

                    ve.set_live_mode(True, on_utterance=_on_utterance)
                else:
                    ve.set_live_mode(False)
            if self._ctx is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="voice.state",
                        payload={"state": "listening" if enabled else "idle", "level": 0.3 if enabled else 0.0, "live_mode": enabled},
                        source="brain_chat",
                    )
                )
            return

        if event.topic not in ("user.quick_reply", "brain.query"):
            return

        surface = (
            "chat_window"
            if _is_chat_surface(str(event.payload.get("surface", "")))
            else "bubble"
        )
        requested_mode = str(event.payload.get("requested_mode", "auto")).strip().lower()

        state = self._state()
        raw_thread_id = str(
            event.payload.get("thread_id")
            or (getattr(state, "active_thread_id", "default") if state is not None else "default")
            or "default"
        ).strip() or "default"
        if event.topic == "user.quick_reply" and state is not None:
            if state.get_fact("study.quiz_consumed_ts") == event.ts:
                return
            if state.get_fact("auto_focus.reply_consumed_ts") == event.ts:
                return

        if state is not None and state.fullscreen_active and surface != "chat_window":
            return

        text = str(event.payload.get("text", "")).strip()
        if not text:
            return
        provenance = _resolve_event_provenance(event)
        is_trusted_user = provenance == "user_explicit"
        if (
            is_trusted_user
            and event.topic == "user.quick_reply"
            and self._ctx.memory is not None
        ):
            mem_store = self._ctx.memory
            now_dt = self._now_dt_provider()
            today_str = now_dt.strftime("%Y-%m-%d")
            now_mono = float(self._clock())
            now_wall = float(self._wall_clock())
            meaningful_delta = 1 if self._should_count_meaningful_chat(text, now_mono=now_mono, now_wall=now_wall) else 0
            late_cfg = self._ctx.global_config.get("rules", {}).get("late_night", {}) if isinstance(self._ctx.global_config, Mapping) else {}
            is_late = (state is not None and state.has_fact("late_night.pose_applied")) or is_late_night_time(
                now_dt,
                bedtime_hour=int(late_cfg.get("bedtime_hour", 1)),
                bedtime_minute=int(late_cfg.get("bedtime_minute", 0)),
                morning_cutoff_hour=int(late_cfg.get("morning_cutoff_hour", 5)),
            )

            def _record_chat_stats() -> None:
                mem_store.record_active_day(today_str)
                mem_store.increment_companion_stat("total_chats", 1)
                if hasattr(mem_store, "record_daily_engagement"):
                    mem_store.record_daily_engagement(
                        today_str,
                        trusted_chats_delta=1,
                        meaningful_chats_delta=meaningful_delta,
                        late_night_shared=is_late,
                        now=now_wall,
                    )

            try:
                await asyncio.to_thread(_record_chat_stats)
            except Exception:
                logger.debug("Failed recording trusted chat familiarity stats", exc_info=True)

        include_vision_flag = bool(event.payload.get("include_vision", False))
        classified = classify_quick_reply(text, include_vision_flag)

        if is_trusted_user and state is not None and hasattr(state, "set_auto_grounded"):
            if _AUTO_GROUNDED_DISTRESS_RE.search(text):
                state.set_auto_grounded(True, reason="user_distress", ttl_s=AUTO_GROUNDED_TTL_S)
            else:
                wa = getattr(state, "work_assessment", None)
                if (
                    wa is not None
                    and getattr(wa, "label", "") == "stuck"
                    and float(getattr(wa, "confidence", 0.0) or 0.0) >= 0.70
                ):
                    state.set_auto_grounded(True, reason="work_stuck", ttl_s=AUTO_GROUNDED_TTL_S)
                else:
                    now_dt = self._now_dt_provider()
                    if 1 <= now_dt.hour < 5:
                        low_energy = (
                            hasattr(state, "state_vector")
                            and state.state_vector is not None
                            and float(getattr(state.state_vector, "energy", 1.0)) <= 0.25
                        )
                        long_focus = False
                        if state.active_contract is not None:
                            now_wall = float(self._wall_clock())
                            now_mono = float(self._clock())
                            if (
                                state.contract_started_epoch is not None
                                and (now_wall - float(state.contract_started_epoch)) >= 5400.0
                            ):
                                long_focus = True
                            else:
                                started_ts = getattr(state.active_contract, "started_ts", None)
                                if (
                                    started_ts is not None
                                    and float(started_ts) >= 0.0
                                    and (now_mono - float(started_ts)) >= 5400.0
                                ):
                                    long_focus = True
                        if low_energy or long_focus:
                            state.set_auto_grounded(True, reason="late_night_fatigue", ttl_s=AUTO_GROUNDED_TTL_S)

        snark_locked_now = _is_grounded_locked(state)

        if is_trusted_user and event.topic == "user.quick_reply" and state is not None:
            by_t = getattr(state, "pending_approvals_by_thread", None)
            pending: PendingApproval | None = by_t.get(raw_thread_id) if isinstance(by_t, dict) else None
            if pending is None:
                cand_pa = getattr(state, "pending_approval", None)
                if cand_pa is not None and (
                    str(getattr(cand_pa, "thread_id", "default") or "default").strip() or "default"
                ) == raw_thread_id:
                    pending = cand_pa
            if pending is not None:
                decision = classify_approval_reply(text)
                if await self._resolve_pending_approval(
                    pending=pending,
                    decision=decision,
                    surface=surface,
                    snark_locked_now=snark_locked_now,
                ):
                    return
            elif raw_thread_id in self._recent_approval_resolutions:
                norm_tok = " ".join(text.lower().rstrip(".!").split())
                is_bare_keyword = norm_tok in APPROVE_REPLIES or norm_tok in DENY_REPLIES or norm_tok in ("y", "n")
                if is_bare_keyword:
                    recent_id, _recent_outcome, _recent_ts = self._recent_approval_resolutions[raw_thread_id]
                    t_task = self._active_tasks.get(raw_thread_id)
                    approved_task_active = (
                        t_task is not None
                        and not t_task.done()
                        and ":approve:" in t_task.get_name()
                    )
                    if approved_task_active:
                        self._emit_approval_resolved(recent_id, "stale", thread_id=raw_thread_id)
                        return

        upload_root = self._get_uploads_root()
        raw_attachments_ev = event.payload.get("attachments")
        prepared_attachments = _prepare_web_attachments(
            raw_attachments_ev,
            thread_id=raw_thread_id,
            upload_root=upload_root,
            jail_paths=False,
        )
        if (
            is_trusted_user
            and event.topic == "user.quick_reply"
            and surface == "chat_window"
            and not bool(event.payload.get("persisted_in_thread", False))
        ):
            user_ts = float(self._wall_clock())
            user_msg_id: int | None = None
            title_updated: dict[str, Any] | None = None
            if self._ctx.memory is not None:
                mem_u = self._ctx.memory

                def _persist_user_and_title() -> tuple[int | None, dict[str, Any] | None]:
                    saved_id: int | None = None
                    updated_meta: dict[str, Any] | None = None
                    if hasattr(mem_u, "append_thread_message"):
                        saved_row = mem_u.append_thread_message(
                            raw_thread_id,
                            role="user",
                            content=text,
                            source="chat_window",
                            used_vision=include_vision_flag,
                            attachments=prepared_attachments or None,
                            created_at=user_ts,
                        )
                        if isinstance(saved_row, dict) and saved_row.get("id") is not None:
                            saved_id = int(saved_row["id"])
                    elif raw_thread_id == "default" and hasattr(mem_u, "add_chat_message"):
                        legacy_row = mem_u.add_chat_message(
                            role="user",
                            content=text,
                            source="chat_window",
                            used_vision=include_vision_flag,
                            created_at=user_ts,
                            mirror_default_thread=False,
                        )
                        if saved_id is None and isinstance(legacy_row, dict) and legacy_row.get("id") is not None:
                            saved_id = int(legacy_row["id"])
                    if (
                        raw_thread_id != "default"
                        and hasattr(mem_u, "get_thread")
                        and hasattr(mem_u, "update_thread")
                    ):
                        t_info = mem_u.get_thread(raw_thread_id)
                        cur_title = str((t_info or {}).get("title") or "").strip() if isinstance(t_info, dict) else ""
                        if cur_title in _DEFAULT_THREAD_TITLES:
                            collapsed = " ".join(text.split())
                            new_title = collapsed[:48] + ("..." if len(collapsed) > 48 else "")
                            if new_title:
                                updated_meta = mem_u.update_thread(raw_thread_id, title=new_title)
                    return saved_id, updated_meta

                try:
                    user_msg_id, title_updated = await asyncio.to_thread(_persist_user_and_title)
                except Exception:
                    logger.debug("Failed persisting user thread message for %s", raw_thread_id, exc_info=True)

            if isinstance(title_updated, dict):
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="thread.updated",
                        payload={
                            "thread_id": raw_thread_id,
                            "title": str(title_updated.get("title") or "New Chat"),
                            "pinned": bool(title_updated.get("pinned", False)),
                            "workspace_path": str(title_updated.get("workspace_path") or ""),
                            "updated_at": str(title_updated.get("updated_at") or ""),
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            self._ctx.bus.emit_nowait(
                Event(
                    topic="chat.user.message",
                    payload={
                        "thread_id": raw_thread_id,
                        "text": text,
                        "source": "chat_window",
                        "used_vision": include_vision_flag,
                        "attachments": prepared_attachments,
                        "msg_id": user_msg_id,
                        "ts": user_ts,
                    },
                    source="brain_chat",
                    priority=Priority.HIGH,
                )
            )

        if is_trusted_user:
            if classified.kind == "jobs_list":
                if self._ctx.memory is None or not hasattr(self._ctx.memory, "list_jobs"):
                    msg_text = "Background job queue is unavailable."
                else:
                    jobs = await asyncio.to_thread(self._ctx.memory.list_jobs, limit=8)
                    if not jobs:
                        msg_text = "No background jobs queued or completed yet."
                    else:
                        lines = [
                            f"#{j['id']} {j['job_type']} [{j['status']}/{j['priority']}]"
                            + (f" — {j['result_summary']}" if j.get("result_summary") else "")
                            for j in jobs
                        ]
                        msg_text = "Jobs:\n" + "\n".join(lines) if surface == "chat_window" else "Jobs: " + "; ".join(lines[:4])
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "job_show":
                jid = int(classified.argument)
                if self._ctx.memory is None or not hasattr(self._ctx.memory, "get_job"):
                    msg_text = "Background job queue is unavailable."
                else:
                    job = await asyncio.to_thread(self._ctx.memory.get_job, jid)
                    if job is None:
                        msg_text = f"No job found with id #{jid}."
                    else:
                        body = job.get("result_markdown") or job.get("result_summary") or job.get("error") or "(pending)"
                        if surface != "chat_window" and len(body) > 180:
                            body = body[:177].rstrip() + "..."
                        msg_text = f"Job #{jid} ({job['job_type']}, {job['status']}):\n{body}"
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "job_run_now":
                jid = int(classified.argument)
                if self._ctx.memory is None or not hasattr(self._ctx.memory, "promote_job_now"):
                    msg_text = "Background job queue is unavailable."
                else:
                    promoted = await asyncio.to_thread(self._ctx.memory.promote_job_now, jid)
                    if promoted:
                        worker_obj = getattr(self._ctx, "worker", None)
                        if worker_obj is not None and hasattr(worker_obj, "wake"):
                            worker_obj.wake()
                        msg_text = f"Promoted job #{jid} to run now."
                    else:
                        msg_text = f"Job #{jid} is not queued (cannot promote)."
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "copilot",
                    surface=surface,
                )
                return

            if classified.kind == "rsi_status":
                if self._ctx.memory is None or not hasattr(self._ctx.memory, "list_rsi_runs"):
                    msg_text = "RSI ledger is unavailable."
                else:
                    runs = await asyncio.to_thread(self._ctx.memory.list_rsi_runs, limit=8)
                    if not runs:
                        msg_text = "No RSI upgrade runs recorded yet."
                    else:
                        lines = []
                        for r in runs:
                            vsum = (r.get("verification") or {}).get("summary", "")
                            tail = f" — {vsum}" if vsum else (f" — {r['error']}" if r.get("error") else "")
                            lines.append(f"#{r['id']} {r['slug']} [{r['status']}] {r['title']}{tail}")
                        msg_text = (
                            "RSI Runs:\n" + "\n".join(lines)
                            if surface == "chat_window"
                            else "RSI: " + "; ".join(lines[:3])
                        )
                    if hasattr(self._ctx.memory, "get_activity_log"):
                        recent_act = await asyncio.to_thread(
                            self._ctx.memory.get_activity_log,
                            action_types=("tool_denied", "tool_call"),
                            since_hours=24,
                            limit=10,
                        )
                        err_entries = [
                            format_activity_micro_entry(row)
                            for row in recent_act
                            if str(row.get("action_type", "")).strip().lower() == "tool_denied"
                            or " err:" in str(row.get("summary", "")).lower()
                        ][:3]
                        if err_entries:
                            if surface == "chat_window":
                                msg_text += "\n\nRecent tool failures/denials:\n" + "\n".join(
                                    f"- {entry}" for entry in err_entries
                                )
                            else:
                                msg_text += " | Errors: " + "; ".join(err_entries[:2])
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "rsi_diff":
                rid = int(classified.argument)
                if self._ctx.memory is None or not hasattr(self._ctx.memory, "get_rsi_run"):
                    msg_text = "RSI ledger is unavailable."
                else:
                    run = await asyncio.to_thread(self._ctx.memory.get_rsi_run, rid)
                    if run is None:
                        msg_text = f"No RSI run found with id #{rid}."
                    else:
                        ver = run.get("verification") or {}
                        stat = str(run.get("diff_stat") or "(no diff recorded)").strip()
                        vsum = str(ver.get("summary") or "not verified")
                        diff_text = ""
                        deployer = getattr(self._ctx, "rsi_deployer", None)
                        if (
                            deployer is not None
                            and hasattr(deployer, "read_run_diff")
                            and str(run.get("branch_name") or "").strip()
                        ):
                            try:
                                diff_res = await deployer.read_run_diff(
                                    rid,
                                    record_review=True,
                                    trigger_source="user_chat",
                                )
                                stat = str(diff_res.get("diff_stat") or stat).strip()
                                diff_text = str(diff_res.get("diff") or "").strip()
                            except Exception:
                                diff_text = ""
                        body = f"RSI #{rid} ({run['slug']}, {run['status']}) — {run['title']}\nVerification: {vsum}\n{stat}"
                        if diff_text and surface == "chat_window":
                            body += f"\n```diff\n{diff_text}\n```"
                        if surface != "chat_window" and len(body) > 220:
                            body = body[:217].rstrip() + "..."
                        msg_text = body
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "copilot",
                    surface=surface,
                )
                return

            if classified.kind == "rsi_merge":
                rid = int(classified.argument)
                deployer = getattr(self._ctx, "rsi_deployer", None)
                if deployer is None:
                    msg_text = "RSI deployer is unavailable."
                    pose = "grounded" if snark_locked_now else "chill"
                else:
                    try:
                        if (
                            self._ctx.memory is not None
                            and hasattr(self._ctx.memory, "has_rsi_diff_reviewed")
                            and hasattr(deployer, "read_run_diff")
                        ):
                            already_reviewed = await asyncio.to_thread(self._ctx.memory.has_rsi_diff_reviewed, rid)
                            if not already_reviewed:
                                try:
                                    await deployer.read_run_diff(
                                        rid,
                                        record_review=True,
                                        trigger_source="user_chat",
                                    )
                                except Exception:
                                    pass
                        if self._ctx.tools is not None and self._ctx.tools.get("rsi_merge_run") is not None:
                            res = await self._ctx.tools.execute(
                                "rsi_merge_run",
                                {"run_id": rid},
                                self._build_tool_context(self._ctx),
                                approved=True,
                                scope="chat",
                            )
                            import json as _json

                            parsed = _json.loads(res.output)
                            if res.ok and parsed.get("ok"):
                                msg_text = str(parsed.get("message") or f"Merged RSI #{rid}.")
                                pose = "grounded" if snark_locked_now else "hype"
                            else:
                                msg_text = f"Merge RSI #{rid} failed: {parsed.get('error', res.summary)}"
                                pose = "grounded" if snark_locked_now else "chill"
                        else:
                            res_dict = await deployer.merge_and_activate(rid)
                            msg_text = str(res_dict.get("message") or f"Merged RSI #{rid}.")
                            pose = "grounded" if snark_locked_now else "hype"
                    except Exception as exc:
                        msg_text = f"Merge RSI #{rid} failed: {exc}"
                        pose = "grounded" if snark_locked_now else "chill"
                self._emit_reply_intent(text=msg_text, pose=pose, surface=surface)
                return

            if classified.kind == "rsi_reject":
                rid = int(classified.argument)
                deployer = getattr(self._ctx, "rsi_deployer", None)
                if deployer is None:
                    msg_text = "RSI deployer is unavailable."
                else:
                    try:
                        orch = getattr(self._ctx, "rsi_orchestrator", None)
                        if orch is not None and callable(getattr(orch, "cancel_active_run", None)):
                            await orch.cancel_active_run(rid)
                        res_dict = await deployer.reject_run(rid, reason="Rejected via chat shortcut")
                        msg_text = f"Rejected RSI #{rid} ({res_dict.get('title', '')}) and removed its worktree."
                    except Exception as exc:
                        msg_text = f"Reject RSI #{rid} failed: {exc}"
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "projects_list":
                if self._ctx.memory is None or not hasattr(self._ctx.memory, "list_project_runs"):
                    msg_text = "Project ledger is unavailable."
                else:
                    runs = await asyncio.to_thread(self._ctx.memory.list_project_runs, limit=8)
                    if not runs:
                        msg_text = "No project runs recorded yet."
                    else:
                        proj_cache: dict[int, str] = {}
                        lines: list[str] = []
                        for r in runs:
                            pid = int(r["project_id"])
                            if pid not in proj_cache and hasattr(self._ctx.memory, "get_project"):
                                proj = await asyncio.to_thread(self._ctx.memory.get_project, pid)
                                proj_cache[pid] = (
                                    str(proj.get("slug", f"project_{pid}"))
                                    if isinstance(proj, Mapping)
                                    else f"project_{pid}"
                                )
                            slug = proj_cache.get(pid, f"project_{pid}")
                            task_snip = _sanitize_activity_text(r.get("task", ""), max_len=60)
                            lines.append(f"#{r['id']} {slug} [{r['status']}/{r['mode']}] {task_snip}")
                        msg_text = (
                            "Project Runs:\n" + "\n".join(lines)
                            if surface == "chat_window"
                            else "Projects: " + "; ".join(lines[:3])
                        )
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "project_cancel":
                rid = int(classified.argument)
                if rid <= 0:
                    msg_text = "Specify a valid positive project run id to cancel."
                else:
                    await self._ctx.bus.publish(
                        Event(
                            topic="project.cancel.requested",
                            payload={"run_id": rid, "provenance": "user_explicit"},
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                    msg_text = f"Requested cancellation of project run #{rid}."
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "workspaces_list":
                ws_mgr = getattr(self._ctx, "workspace_manager", None)
                if ws_mgr is None:
                    msg_text = "No workspaces configured."
                else:
                    all_ws = ws_mgr.list_workspaces()
                    active_alias, amb_err = ws_mgr.resolve_active_workspace(state)
                    entries = [f"{a} -> {p}" for a, p in all_ws.items()]
                    active_label = active_alias or (f"ambiguous ({amb_err})" if amb_err else ws_mgr.default_workspace)
                    msg_text = f"Workspaces: {'; '.join(entries)} (active: {active_label})."
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "workspace_set":
                ws_mgr = getattr(self._ctx, "workspace_manager", None)
                alias_arg = classified.argument.strip().lower()
                if ws_mgr is None:
                    msg_text = "No workspaces configured."
                elif not alias_arg:
                    msg_text = "Specify a workspace alias after 'workspace '."
                else:
                    known = ws_mgr.list_workspaces()
                    if alias_arg not in known:
                        msg_text = f"Unknown workspace '{alias_arg}'. Available: {', '.join(sorted(known.keys()))}."
                    else:
                        if state is not None:
                            state.active_workspace_override = alias_arg
                        msg_text = f"Active workspace set to '{alias_arg}'."
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "copilot",
                    surface=surface,
                )
                return

            if classified.kind == "refresh_mcp":
                if self._ctx.mcp_manager is None or self._ctx.tools is None:
                    self._emit_reply_intent(
                        text="No MCP servers configured.",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                    return
                try:
                    counts = await self._ctx.mcp_manager.refresh_tools(self._ctx.tools)
                    total_tools = sum(counts.values())
                    srv_count = len(counts)
                    msg_text = (
                        f"Refreshed {total_tools} MCP tool(s) from {srv_count} server(s)."
                        if srv_count
                        else "No enabled MCP servers to refresh."
                    )
                except Exception as exc:
                    logger.warning("MCP tool refresh failed: %s", exc)
                    msg_text = f"MCP refresh failed: {type(exc).__name__}."
                self._emit_reply_intent(
                    text=msg_text,
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "unlock_snark":
                if state is not None:
                    state.set_snark_lock(False, reason="user_quick_reply")
                    state.set_frustration(False)
                    if hasattr(state, "set_auto_grounded"):
                        state.set_auto_grounded(False, reason="user_unlock_snark")
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.snark_lock.set",
                        payload={"locked": False, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.frustration.set",
                        payload={"active": False, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                await self._log_activity(
                    self._ctx.memory,
                    "snark_lock",
                    "Disabled snark lock (normal mode)",
                    trigger_source="user_chat",
                )
                self._emit_reply_intent(
                    text="Snark lock off. Fair warning.",
                    pose="side_eye",
                    surface=surface,
                )
                return

            if classified.kind == "focus_set":
                goal = classified.argument.strip()
                if not goal:
                    self._emit_reply_intent(
                        text="Give me a goal after focus:, e.g. 'focus: auth tests'.",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                    return
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.set",
                        payload={"goal": goal},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                await self._log_activity(
                    self._ctx.memory,
                    "contract_set",
                    f"Set focus contract: {_sanitize_activity_text(goal, max_len=140)}",
                    trigger_source="user_chat",
                )
                self._emit_reply_intent(
                    text=f"Locked in: {goal}.",
                    pose="grounded" if snark_locked_now else "copilot",
                    surface=surface,
                )
                return

            if classified.kind == "focus_done":
                if state is not None and state.active_contract is not None:
                    goal = state.active_contract.goal
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="state.contract.cleared",
                            payload={"completed": True, "goal": goal},
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                    await self._log_activity(
                        self._ctx.memory,
                        "contract_complete",
                        f"Completed focus contract: {_sanitize_activity_text(goal, max_len=140)}",
                        trigger_source="user_chat",
                    )
                    self._emit_reply_intent(
                        text=f"Session wrapped: {goal}.",
                        pose="grounded" if snark_locked_now else "hype",
                        surface=surface,
                    )
                    return
                # No active contract: fall through as normal chat.
                classified = QuickReplyClassification(
                    kind="chat",
                    mode=classified.mode,
                    needs_vision=classified.needs_vision,
                    clean_text=classified.clean_text,
                )

            if classified.kind == "focus_cancel":
                has_active_contract = state is not None and state.active_contract is not None
                goal = state.active_contract.goal if has_active_contract else ""
                was_inferred = bool(state.active_contract.inferred) if has_active_contract else False
                clear_payload: dict[str, Any] = {"completed": False, "goal": goal}
                if was_inferred:
                    clear_payload["dismissed"] = True
                    clear_payload["inferred"] = True
                    if state is not None:
                        auto_cfg = self._ctx.global_config.get("rules", {}).get("auto_focus", {})
                        cooldown_min = float(auto_cfg.get("dismiss_cooldown_minutes", 90.0))
                        state.set_fact("auto_focus.dismiss_cooldown", True, ttl_s=max(0.0, cooldown_min * 60.0))
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.cleared",
                        payload=clear_payload,
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                if has_active_contract:
                    await self._log_activity(
                        self._ctx.memory,
                        "contract_auto_dismissed" if was_inferred else "contract_cancel",
                        (
                            f"Dismissed auto-focus session: {_sanitize_activity_text(goal, max_len=140)}"
                            if was_inferred
                            else f"Cancelled focus contract: {_sanitize_activity_text(goal, max_len=140)}"
                        ),
                        trigger_source="user_chat",
                    )
                self._emit_reply_intent(
                    text="Focus contract cleared.",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "focus_dismiss":
                auto_cfg = self._ctx.global_config.get("rules", {}).get("auto_focus", {})
                cooldown_min = float(auto_cfg.get("dismiss_cooldown_minutes", 90.0))
                cooldown_s = max(0.0, cooldown_min * 60.0)
                has_active_contract = state is not None and state.active_contract is not None
                goal = state.active_contract.goal if has_active_contract else ""
                was_inferred = bool(state.active_contract.inferred) if has_active_contract else False
                if state is not None:
                    state.delete_fact("auto_focus.pending_offer")
                    state.set_fact("auto_focus.dismiss_cooldown", True, ttl_s=cooldown_s)
                if has_active_contract:
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="state.contract.cleared",
                            payload={
                                "completed": False,
                                "goal": goal,
                                "dismissed": True,
                                "inferred": was_inferred,
                            },
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                await self._log_activity(
                    self._ctx.memory,
                    "contract_auto_dismissed",
                    (
                        f"Dismissed auto-focus session: {_sanitize_activity_text(goal, max_len=140)}"
                        if goal
                        else "Dismissed auto-focus (user not focusing)"
                    ),
                    trigger_source="user_chat",
                )
                self._emit_reply_intent(
                    text=(
                        "No problem—cleared that and I'll back off for a bit."
                        if has_active_contract
                        else "Got it—staying hands-off on focus sessions for a while."
                    ),
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "work_calibrate":
                mode_arg = classified.argument
                svd_cfg = self._ctx.global_config.get("rules", {}).get("stuck_vs_dodging", {})
                ttl_s = max(60.0, float(svd_cfg.get("override_ttl_s", 1500.0)))
                ttl_min = max(1, int(round(ttl_s / 60.0)))
                if state is not None:
                    state.set_work_override(mode_arg, ttl_s=ttl_s)
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.work_override.set",
                        payload={"override": mode_arg, "ttl_s": ttl_s, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                await self._log_activity(
                    self._ctx.memory,
                    "work_state_calibrated",
                    f"User calibrated work state: {mode_arg} ({ttl_min}m override)",
                    trigger_source="user_chat",
                )
                if mode_arg == "stuck":
                    self._emit_reply_intent(
                        text="Zero snark. Toggle Screen or paste the blocker and we will break it down.",
                        pose="grounded",
                        surface=surface,
                    )
                elif mode_arg == "break":
                    self._emit_reply_intent(
                        text="Take your breather. Pausing nudges until you jump back in.",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                else:
                    self._emit_reply_intent(
                        text="Fair enough, appreciate the honesty. Ping me when you want a reset.",
                        pose="grounded" if snark_locked_now else "side_eye",
                        surface=surface,
                    )
                return

            if classified.kind == "personality_cmd":
                arg = classified.argument.strip().lower()
                cur_p = str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal"
                if not arg:
                    opts = ", ".join(VALID_PERSONALITIES)
                    self._emit_reply_intent(
                        text=f"Active personality: {cur_p}. Available: {opts}. Use /personality <name>.",
                        pose="grounded" if snark_locked_now else get_personality_default_pose(cur_p),
                        surface=surface,
                    )
                    return
                if not is_valid_personality(arg):
                    self._emit_reply_intent(
                        text=f"Unknown personality '{arg}'. Choose one of: {', '.join(VALID_PERSONALITIES)}.",
                        pose="grounded" if snark_locked_now else "side_eye",
                        surface=surface,
                    )
                    return
                if state is not None and hasattr(state, "set_personality"):
                    state.set_personality(arg, reason="user_chat")
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.personality.set",
                        payload={"personality": arg, "reason": "user_chat"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._schedule_runtime_state_persist()
                prof = get_personality_profile(arg)
                self._emit_reply_intent(
                    text=f"Personality set to {prof.label} ({prof.id}).",
                    pose="grounded" if snark_locked_now else prof.default_pose,
                    surface=surface,
                )
                return

            if classified.kind == "outfit_cmd":
                arg = classified.argument.strip().lower()
                cur_o = str(getattr(state, "outfit", "casual") or "casual") if state is not None else "casual"
                if not arg:
                    self._emit_reply_intent(
                        text=f"Active outfit: {cur_o}. Use /outfit <name> (e.g. casual, office, maid, school, home, furry).",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                    return
                clean_o = sanitize_outfit_id(arg)
                if state is not None and hasattr(state, "set_outfit"):
                    state.set_outfit(clean_o, reason="user_chat")
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.outfit.set",
                        payload={"outfit": clean_o, "reason": "user_chat"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._schedule_runtime_state_persist()
                self._emit_reply_intent(
                    text=f"Switched outfit to {clean_o}.",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "privacy_on":
                if self._ctx.brain is not None:
                    self._ctx.brain.set_privacy_mode(True)
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.privacy_mode.set",
                        payload={"enabled": True, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                await self._log_activity(
                    self._ctx.memory,
                    "privacy_mode",
                    "Enabled privacy mode (cloud paused)",
                    trigger_source="user_chat",
                )
                self._emit_reply_intent(
                    text="Privacy mode on (cloud paused; local shortcuts active).",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "privacy_off":
                if self._ctx.brain is not None:
                    self._ctx.brain.set_privacy_mode(False)
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.privacy_mode.set",
                        payload={"enabled": False, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                await self._log_activity(
                    self._ctx.memory,
                    "privacy_mode",
                    "Disabled privacy mode (cloud enabled)",
                    trigger_source="user_chat",
                )
                self._emit_reply_intent(
                    text="Privacy mode off (cloud enabled).",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "screen_peek_off":
                self._allow_assistant_peek = False
                if state is not None and hasattr(state, "set_allow_assistant_peek"):
                    state.set_allow_assistant_peek(False)
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.screen_peek.set",
                        payload={"enabled": False, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._emit_reply_intent(
                    text="Got it—screen peek is off. I won't look unless you attach a screenshot.",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "screen_peek_on":
                self._allow_assistant_peek = True
                if state is not None and hasattr(state, "set_allow_assistant_peek"):
                    state.set_allow_assistant_peek(True)
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.screen_peek.set",
                        payload={"enabled": True, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._emit_reply_intent(
                    text="Screen peek is back on. I'll still stay out of private or sensitive windows.",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "remember":
                fact = classified.argument.strip()
                if not fact:
                    self._emit_reply_intent(
                        text="Tell me what to remember after 'remember:'.",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                    return
                if self._ctx.memory is None:
                    self._emit_reply_intent(
                        text="Memory store is disabled right now.",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                    return
                try:
                    rec = await asyncio.to_thread(
                        self._ctx.memory.add_memory,
                        category="preferences",
                        content=fact,
                        provenance="user_explicit",
                        importance=7,
                    )
                except Exception:
                    logger.warning("Failed storing explicit memory", exc_info=True)
                    self._emit_reply_intent(
                        text="Couldn't save that memory—check the logs.",
                        pose="grounded" if snark_locked_now else "chill",
                        surface=surface,
                    )
                    return
                await self._log_activity(
                    self._ctx.memory,
                    "memory_add",
                    f"Saved preferences memory #{rec.id}: {_sanitize_activity_text(fact, max_len=140)}",
                    target_ids=[int(rec.id)],
                    trigger_source="user_chat",
                )
                self.invalidate_core_memories_cache()
                self._emit_reply_intent(
                    text=f"Noted: {fact}",
                    pose="grounded" if snark_locked_now else "chill",
                    surface=surface,
                )
                return

            if classified.kind == "zero_snark":
                if state is not None:
                    state.set_snark_lock(True, reason="user_quick_reply")
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="state.snark_lock.set",
                        payload={"locked": True, "reason": "user_quick_reply"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                await self._log_activity(
                    self._ctx.memory,
                    "snark_lock",
                    "Enabled snark lock (0% snark grounded mode)",
                    trigger_source="user_chat",
                )

        mode = classified.mode
        if requested_mode in ("banter", "tutor"):
            mode = requested_mode
        if event.topic == "brain.query":
            raw_mode = str(event.payload.get("mode", "")).strip().lower()
            if raw_mode in ("banter", "tutor"):
                mode = raw_mode

        if self._ctx.brain is None:
            self._emit_reply_intent(
                text="Brain is disabled in plugins.toml.",
                pose="grounded" if _is_grounded_locked(state) else "chill",
                surface=surface,
            )
            return

        if is_trusted_user and event.topic == "user.quick_reply":
            self._apply_state_vector_event(
                state,
                "user.quick_reply",
                {"mode": mode, "provenance": provenance},
            )

        self._recent_approval_resolutions.pop(raw_thread_id, None)
        gen = self._generations.get(raw_thread_id, 0) + 1
        self._generations[raw_thread_id] = gen
        prev_task = self._active_tasks.get(raw_thread_id)
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()
        cancel_ev = asyncio.Event()
        self._cancel_events[raw_thread_id] = cancel_ev

        unanswered_bid_snap = (
            bool(state.get_fact("affect.last_proactive_unanswered", False))
            if state is not None
            else False
        )
        unanswered_wall_snap = (
            state.get_fact("affect.last_proactive_bid_wall")
            if state is not None
            else None
        )

        attachments = prepared_attachments
        raw_workspace_path = str(
            event.payload.get("workspace_path")
            or (getattr(state, "active_workspace_path", "") if state is not None else "")
            or ""
        ).strip()
        raw_provider_override = str(event.payload.get("provider_override") or "").strip()
        raw_model_override = str(event.payload.get("model_override") or "").strip()
        raw_effort_override = str(event.payload.get("effort_override") or "").strip()
        raw_context_refs = event.payload.get("context_refs")
        context_refs = (
            tuple(str(r).strip() for r in raw_context_refs if str(r).strip())
            if isinstance(raw_context_refs, (list, tuple))
            else ()
        )
        raw_stream_mode = event.payload.get("stream_mode")
        stream_mode = bool(raw_stream_mode) if raw_stream_mode is not None else False
        voice_reply = bool(event.payload.get("voice_reply", False))

        task = asyncio.create_task(
            self._run_brain_turn(
                gen=gen,
                clean_text=classified.clean_text,
                mode=mode,
                needs_vision=classified.needs_vision,
                provenance=provenance,
                allow_actions=is_trusted_user,
                is_user_reply=(event.topic == "user.quick_reply"),
                surface=surface,
                unanswered_bid_override=unanswered_bid_snap,
                unanswered_wall_override=unanswered_wall_snap,
                attachments=attachments,
                thread_id=raw_thread_id,
                workspace_path=raw_workspace_path,
                provider_override=raw_provider_override,
                model_override=raw_model_override,
                effort_override=raw_effort_override,
                context_refs=context_refs,
                stream_mode=stream_mode,
                voice_reply=voice_reply,
                cancel_event=cancel_ev,
            ),
            name=f"brain_chat:turn:{raw_thread_id}:{gen}",
        )
        self._active_tasks[raw_thread_id] = task
        if state is not None and hasattr(state, "active_chat_threads") and isinstance(state.active_chat_threads, dict):
            state.active_chat_threads[raw_thread_id] = task

    async def _execute_actions(
        self,
        *,
        ctx: PluginContext,
        state: CompanionState | None,
        actions: tuple[dict[str, Any], ...],
        parse_errors: tuple[str, ...],
    ) -> ActionExecutionReport:
        report = ActionExecutionReport(
            attempted=len(actions) + len(parse_errors),
            errors=list(parse_errors),
        )
        for action in actions:
            action_type = str(action.get("type", "")).strip().lower()
            if action_type == "memory_add":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                category = str(action["category"])
                content = str(action["content"])
                importance = int(action.get("importance", 5))
                try:
                    rec = await asyncio.to_thread(
                        ctx.memory.add_memory,
                        category=category,
                        content=content,
                        provenance="user_explicit",
                        importance=importance,
                    )
                except Exception:
                    logger.warning("Failed executing memory_add action", exc_info=True)
                    report.errors.append("Failed to save memory.")
                else:
                    report.added_count += 1
                    report.added_keys.add((rec.category, rec.content.strip().lower()))
                    short_content = _sanitize_activity_text(rec.content, max_len=140)
                    await self._log_activity(
                        ctx.memory,
                        "memory_add",
                        f"Added {rec.category} memory #{rec.id}: {short_content}",
                        target_ids=[int(rec.id)],
                        trigger_source="user_chat",
                    )
            elif action_type == "memory_forget":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                mem_id = int(action["id"])
                try:
                    forgotten = await asyncio.to_thread(_forget_active_memory_record, ctx.memory, mem_id)
                except Exception:
                    logger.warning("Failed executing memory_forget action id=%s", mem_id, exc_info=True)
                    report.errors.append(f"Failed to forget memory id {mem_id}.")
                else:
                    if forgotten is not None:
                        report.deleted_count += 1
                        short_content = _sanitize_activity_text(forgotten.content, max_len=140)
                        await self._log_activity(
                            ctx.memory,
                            "memory_forget",
                            f"Forgot {forgotten.category} memory #{mem_id}: {short_content}",
                            target_ids=[mem_id],
                            trigger_source="user_chat",
                        )
                    else:
                        report.errors.append(f"No active memory found with id {mem_id}.")
            elif action_type == "memory_clear_category":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                category = str(action["category"])
                try:
                    cleared_ids = await asyncio.to_thread(_soft_clear_category_ids, ctx.memory, category)
                except Exception:
                    logger.warning("Failed executing memory_clear_category=%s", category, exc_info=True)
                    report.errors.append(f"Failed to clear {category}.")
                else:
                    if cleared_ids:
                        report.deleted_count += len(cleared_ids)
                        cat_label = "memories" if category == "all" else f"{category} memories"
                        await self._log_activity(
                            ctx.memory,
                            "memory_clear_category",
                            f"Cleared {len(cleared_ids)} {cat_label}",
                            target_ids=cleared_ids,
                            trigger_source="user_chat",
                        )
                    elif category == "all":
                        report.errors.append("No active memories found to clear.")
                    else:
                        report.errors.append(f"No active {category} found to clear.")
            elif action_type == "memory_supersede":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                mem_id = int(action["id"])
                content = str(action["content"])
                importance = action.get("importance")
                try:
                    rec = await asyncio.to_thread(
                        ctx.memory.supersede_memory,
                        mem_id,
                        content,
                        provenance="user_explicit",
                        importance=importance,
                    )
                except (LookupError, ValueError):
                    report.errors.append(f"No active memory found with id {mem_id} to update.")
                except Exception:
                    logger.warning("Failed executing memory_supersede id=%s", mem_id, exc_info=True)
                    report.errors.append(f"Failed to update memory id {mem_id}.")
                else:
                    report.updated_count += 1
                    report.added_keys.add((rec.category, rec.content.strip().lower()))
                    short_content = _sanitize_activity_text(rec.content, max_len=130)
                    await self._log_activity(
                        ctx.memory,
                        "memory_supersede",
                        f"Updated {rec.category} memory #{mem_id} -> #{rec.id}: {short_content}",
                        target_ids=[mem_id, int(rec.id)],
                        trigger_source="user_chat",
                    )
            elif action_type == "memory_restore":
                if ctx.memory is None:
                    report.errors.append("Memory store is unavailable.")
                    continue
                mem_id = int(action["id"])
                try:
                    restored = await asyncio.to_thread(_restore_memory_record, ctx.memory, mem_id)
                except Exception:
                    logger.warning("Failed executing memory_restore id=%s", mem_id, exc_info=True)
                    report.errors.append(f"Failed to restore memory id {mem_id}.")
                else:
                    if restored is not None:
                        report.restored_count += 1
                        short_content = _sanitize_activity_text(restored.content, max_len=140)
                        await self._log_activity(
                            ctx.memory,
                            "memory_restore",
                            f"Restored {restored.category} memory #{mem_id}: {short_content}",
                            target_ids=[mem_id],
                            trigger_source="user_chat",
                        )
                    else:
                        report.errors.append(f"No restorable deleted memory found with id {mem_id}.")
            elif action_type == "contract_set":
                goal_text = str(action["goal"])
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.set",
                        payload={
                            "goal": goal_text,
                            "keywords": list(action.get("keywords", ())),
                            "processes": list(action.get("processes", ())),
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
                await self._log_activity(
                    ctx.memory,
                    "contract_set",
                    f"Set focus contract: {_sanitize_activity_text(goal_text, max_len=140)}",
                    trigger_source="user_chat",
                )
            elif action_type == "contract_complete":
                if state is None or state.active_contract is None:
                    report.errors.append("No active focus contract to complete.")
                    continue
                goal_text = state.active_contract.goal
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.cleared",
                        payload={"completed": True, "goal": goal_text},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
                await self._log_activity(
                    ctx.memory,
                    "contract_complete",
                    f"Completed focus contract: {_sanitize_activity_text(goal_text, max_len=140)}",
                    trigger_source="user_chat",
                )
            elif action_type == "contract_cancel":
                if state is None or state.active_contract is None:
                    report.errors.append("No active focus contract to cancel.")
                    continue
                goal_text = state.active_contract.goal
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.contract.cleared",
                        payload={"completed": False, "goal": goal_text},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
                await self._log_activity(
                    ctx.memory,
                    "contract_cancel",
                    f"Cancelled focus contract: {_sanitize_activity_text(goal_text, max_len=140)}",
                    trigger_source="user_chat",
                )
            elif action_type == "snark_lock_set":
                locked = bool(action["locked"])
                if state is not None:
                    state.set_snark_lock(locked, reason="brain_action")
                    if not locked:
                        state.set_frustration(False)
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.snark_lock.set",
                        payload={"locked": locked, "reason": "brain_action"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                if not locked:
                    ctx.bus.emit_nowait(
                        Event(
                            topic="state.frustration.set",
                            payload={"active": False, "reason": "brain_action"},
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                report.state_changes += 1
                await self._log_activity(
                    ctx.memory,
                    "snark_lock",
                    "Enabled snark lock (0% snark mode)" if locked else "Disabled snark lock (normal mode)",
                    trigger_source="user_chat",
                )
            elif action_type == "privacy_mode_set":
                enabled = bool(action["enabled"])
                if ctx.brain is not None:
                    ctx.brain.set_privacy_mode(enabled)
                if state is not None:
                    state.set_privacy_mode(enabled)
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.privacy_mode.set",
                        payload={"enabled": enabled, "reason": "brain_action"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                report.state_changes += 1
                await self._log_activity(
                    ctx.memory,
                    "privacy_mode",
                    "Enabled privacy mode (local Ollama only)" if enabled else "Disabled privacy mode (cloud enabled)",
                    trigger_source="user_chat",
                )
            elif action_type == "personality_set":
                p_val = str(action["personality"]).strip().lower()
                if state is not None and hasattr(state, "set_personality"):
                    state.set_personality(p_val, reason="brain_action")
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.personality.set",
                        payload={"personality": p_val, "reason": "brain_action"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._schedule_runtime_state_persist()
                report.state_changes += 1
            elif action_type == "outfit_set":
                o_val = sanitize_outfit_id(str(action["outfit"]))
                if state is not None and hasattr(state, "set_outfit"):
                    state.set_outfit(o_val, reason="brain_action")
                ctx.bus.emit_nowait(
                    Event(
                        topic="state.outfit.set",
                        payload={"outfit": o_val, "reason": "brain_action"},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                self._schedule_runtime_state_persist()
                report.state_changes += 1
        if (report.added_count + report.deleted_count + report.updated_count + report.restored_count) > 0:
            self.invalidate_core_memories_cache()
        return report

    async def _execute_readonly_lookup(
        self,
        *,
        ctx: PluginContext,
        state: CompanionState | None,
        lookup: Mapping[str, Any],
    ) -> tuple[str, ...]:
        ltype = str(lookup.get("type", "")).strip().lower()
        try:
            if ltype == "activity_log":
                if ctx.memory is None or not hasattr(ctx.memory, "get_activity_log"):
                    return ("activity_log unavailable",)
                days = int(lookup.get("days", 7))
                limit = int(lookup.get("limit", 25))
                raw_act = lookup.get("action_type")
                act_types = [str(raw_act)] if raw_act else None
                rows = await asyncio.to_thread(
                    ctx.memory.get_activity_log,
                    days=days,
                    action_types=act_types,
                    limit=limit,
                )
                if not rows:
                    return ("no matching activity_log entries",)
                return tuple(format_activity_micro_entry(r) for r in rows)

            if ltype == "active_memories":
                if ctx.memory is None or not hasattr(ctx.memory, "list_active_compact"):
                    return ("memory store unavailable",)
                limit = int(lookup.get("limit", 30))
                raw_cat = lookup.get("category")
                categories = str(raw_cat) if raw_cat else None
                compact_rows = await asyncio.to_thread(
                    ctx.memory.list_active_compact,
                    limit,
                    categories=categories,
                )
                if not compact_rows:
                    return ("no active memories found",)
                return tuple(
                    f"id={mid} [{cat}] {_sanitize_activity_text(content, max_len=160)}"
                    for mid, cat, content in compact_rows
                )

            if ltype == "recent_events":
                limit = int(lookup.get("limit", 15))
                if state is not None and hasattr(state, "get_recent_system_events"):
                    events = state.get_recent_system_events(limit=limit)
                elif hasattr(ctx.bus, "get_recent_system_events"):
                    events = ctx.bus.get_recent_system_events(limit=limit)
                else:
                    events = []
                if not events:
                    return ("no recent system events",)
                return tuple(
                    f"{ev.get('timestamp', '')} | {ev.get('event_name', '')} | "
                    f"{_sanitize_activity_text(ev.get('summary', ''), max_len=140)}"
                    for ev in events
                )
        except Exception:
            logger.warning("Read-only self-lookup failed for type=%s", ltype, exc_info=True)
            return ("lookup failed: unavailable",)

        return ("unsupported lookup type",)

    def _build_tool_context(
        self,
        ctx: PluginContext,
        *,
        thread_id: str = "default",
        workspace_path: str = "",
    ) -> ToolContext:
        eff_tid = str(thread_id or "default").strip() or "default"
        kwargs: dict[str, Any] = {
            "bus": ctx.bus,
            "state": self._state(),
            "memory": ctx.memory,
            "brain": ctx.brain,
            "config": ctx.config,
            "global_config": ctx.global_config,
            "workspace_manager": getattr(ctx, "workspace_manager", None),
            "worker": getattr(ctx, "worker", None),
            "mcp_manager": getattr(ctx, "mcp_manager", None),
            "registry": getattr(ctx, "tools", None),
            "rsi_orchestrator": getattr(ctx, "rsi_orchestrator", None),
            "rsi_deployer": getattr(ctx, "rsi_deployer", None),
            "trigger_source": "user_chat",
            "allow_screen_peek": self._allow_assistant_peek,
            "peek_denylist": self._peek_denylist,
            "on_memory_mutated": self.invalidate_core_memories_cache,
        }
        tool_fields = getattr(ToolContext, "__dataclass_fields__", {})
        try:
            sig_params = inspect.signature(ToolContext).parameters
        except (TypeError, ValueError):
            sig_params = {}
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
        )
        if accepts_var_kw or "thread_id" in tool_fields or "thread_id" in sig_params:
            kwargs["thread_id"] = eff_tid
        if accepts_var_kw or "project_orchestrator" in tool_fields or "project_orchestrator" in sig_params:
            kwargs["project_orchestrator"] = getattr(ctx, "project_orchestrator", None)
        if accepts_var_kw or "loaded_plugins" in tool_fields or "loaded_plugins" in sig_params:
            kwargs["loaded_plugins"] = getattr(ctx, "loaded_plugins", None)
        if accepts_var_kw or "load_errors" in tool_fields or "load_errors" in sig_params:
            kwargs["load_errors"] = tuple(getattr(ctx, "load_errors", ()) or ())
        if accepts_var_kw or "on_tool_event" in tool_fields or "on_tool_event" in sig_params:
            kwargs["on_tool_event"] = lambda ev, _tid=eff_tid: ctx.bus.emit_nowait(
                Event(topic="chat.tool_trace", payload={**dict(ev), "thread_id": _tid}, source="brain_chat", priority=Priority.HIGH)
            )
        if accepts_var_kw or "scheduler" in tool_fields or "scheduler" in sig_params:
            kwargs["scheduler"] = getattr(self._state(), "scheduler", None)
        if accepts_var_kw or "voice_engine" in tool_fields or "voice_engine" in sig_params:
            kwargs["voice_engine"] = getattr(self._state(), "voice_engine", None)
        if accepts_var_kw or "browser_bridge" in tool_fields or "browser_bridge" in sig_params:
            lp = getattr(ctx, "loaded_plugins", None)
            bb_entry = lp.get("sense.browser_bridge") if isinstance(lp, dict) else None
            kwargs["browser_bridge"] = getattr(bb_entry, "instance", bb_entry) if bb_entry is not None else None
        st = self._state()
        if accepts_var_kw or "trust_mode" in tool_fields or "trust_mode" in sig_params:
            kwargs["trust_mode"] = str(getattr(st, "trust_mode", "full_auto") or "full_auto") if st is not None else "full_auto"
        if accepts_var_kw or "subagent_manager" in tool_fields or "subagent_manager" in sig_params:
            kwargs["subagent_manager"] = getattr(st, "subagent_manager", None) if st is not None else None
        if accepts_var_kw or "automation_engine" in tool_fields or "automation_engine" in sig_params:
            kwargs["automation_engine"] = getattr(st, "automation_engine", None) if st is not None else None
        if accepts_var_kw or "skill_manager" in tool_fields or "skill_manager" in sig_params:
            kwargs["skill_manager"] = getattr(st, "skill_manager", None) if st is not None else None
        if accepts_var_kw or "active_workspace_path" in tool_fields or "active_workspace_path" in sig_params:
            kwargs["active_workspace_path"] = workspace_path or (str(getattr(st, "active_workspace_path", "") or "") if st is not None else "")
        if accepts_var_kw or "on_artifact" in tool_fields or "on_artifact" in sig_params:
            kwargs["on_artifact"] = lambda art, _tid=eff_tid: ctx.bus.emit_nowait(
                Event(topic="chat.artifact", payload={**dict(art), "thread_id": _tid}, source="brain_chat", priority=Priority.HIGH)
            )
        return ToolContext(**kwargs)

    def _build_brain_context_snapshot(
        self,
        *,
        ctx: PluginContext,
        state: CompanionState | None,
        privacy_active: bool,
        allow_actions: bool = True,
        trusted_user_turn: bool = True,
        screen_peek_allowed: bool = False,
        surface: str = "bubble",
        thread_id: str = "default",
        workspace_path: str = "",
        provider_override: str = "",
        model_override: str = "",
        effort_override: str = "",
        context_refs: Sequence[str] = (),
        attachments: Sequence[Mapping[str, Any]] = (),
        stream_mode: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> BrainContext:
        cur_win = state.current_window if state is not None else None
        late_night = bool(state.has_fact("late_night.pose_applied") or state.mood == "sleepy") if state is not None else False
        active_contract = state.active_contract if state is not None else None
        work_signal = state.format_work_signal() if state is not None else ""
        inner_life_summary = self._evaluate_inner_life_summary(state)
        somatic_state = ""
        affect_modulation: AffectInferenceModulation | None = None
        aff_eng = getattr(state, "affect_engine", None) if state is not None else None
        if aff_eng is not None:
            try:
                snap = aff_eng.snapshot(last_hesitation_ms=self._last_turn_hesitation_ms)
                affect_modulation = AffectInferenceModulation.from_snapshot(snap)
            except Exception:
                logger.debug("Failed building snapshot affect modulation", exc_info=True)
        return _make_brain_context(
            local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
            active_window_process=cur_win.process if cur_win is not None else "",
            active_window_title=cur_win.title if cur_win is not None else "",
            contract_goal=active_contract.goal if active_contract is not None else None,
            snark_locked=bool(state.snark_locked) if state is not None else False,
            frustration_active=bool(state.frustration_active) if state is not None else False,
            auto_grounded=_is_auto_grounded(state),
            late_night=late_night,
            privacy_mode=privacy_active,
            contract_keywords=active_contract.target_keywords if active_contract is not None else (),
            actions_allowed=allow_actions,
            lookup_allowed=trusted_user_turn,
            screen_peek_allowed=screen_peek_allowed,
            work_signal=work_signal,
            surface=surface,
            inner_life_summary=inner_life_summary,
            somatic_state=somatic_state,
            affect_modulation=affect_modulation,
            personality=str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal",
            personality_switched=(
                bool(state.consume_personality_switched())
                if (state is not None and hasattr(state, "consume_personality_switched"))
                else False
            ),
            active_outfit=str(getattr(state, "outfit", "casual") or "casual") if state is not None else "casual",
            persona_settings=getattr(state, "persona_settings", None) if state is not None else None,
            thread_id=str(thread_id or "default").strip() or "default",
            workspace_path=workspace_path or (str(getattr(state, "active_workspace_path", "") or "") if state is not None else ""),
            trust_mode=str(getattr(state, "trust_mode", "full_auto") or "full_auto") if state is not None else "full_auto",
            provider_override=str(provider_override or ""),
            model_override=str(model_override or ""),
            effort_override=str(effort_override or ""),
            stream_mode=bool(stream_mode),
            context_refs=tuple(str(r) for r in context_refs if str(r).strip()),
            attachments=tuple(dict(a) for a in attachments if isinstance(a, Mapping)),
            cancel_event=cancel_event,
        )

    async def _finalize_brain_response(
        self,
        *,
        gen: int,
        ctx: PluginContext,
        brain: Any,
        resp: BrainResponse,
        clean_text: str,
        mode: str,
        needs_vision: bool,
        provenance: str,
        allow_actions: bool,
        trusted_user_turn: bool,
        is_mgmt_turn: bool,
        is_activity_turn: bool,
        eff_surface: str,
        force_tainted: bool = False,
        affect_turn_meta: Mapping[str, Any] | None = None,
        thread_id: str = "default",
        stream_id: str | None = None,
        turn_flags: Mapping[str, Any] | None = None,
    ) -> None:
        eff_tid = str(thread_id or "default").strip() or "default"
        if gen != self._generations.get(eff_tid, 0) or self._ctx is None:
            return
        state_after = self._state()
        if state_after is not None and state_after.fullscreen_active and eff_surface != "chat_window":
            return

        if getattr(resp, "pending_approval", None) is not None and state_after is not None:
            pending = resp.pending_approval
            now_mono = self._clock()
            pending.created_ts = now_mono
            pending.expires_at = now_mono + DEFAULT_APPROVAL_TTL_S
            pending.needs_vision = needs_vision
            pending.allow_actions = allow_actions
            pending.provenance = provenance
            pending.thread_id = eff_tid
            old_pending = (
                state_after.get_active_pending_approval(thread_id=eff_tid)
                if hasattr(state_after, "get_active_pending_approval")
                else getattr(state_after, "pending_approval", None)
            )
            if old_pending is not None:
                old_tid = str(getattr(old_pending, "thread_id", "default") or "default").strip() or "default"
                old_id = str(getattr(old_pending, "tool_call_id", "") or "").strip()
                new_id = str(getattr(pending, "tool_call_id", "") or "").strip()
                if old_tid == eff_tid and old_id and old_id != new_id:
                    self._emit_approval_resolved(old_id, "superseded", thread_id=eff_tid)
            self._recent_approval_resolutions.pop(eff_tid, None)
            state_after.set_pending_approval(pending, thread_id=eff_tid)
            self._emit_approval_requested(pending, ctx)
            locked_now = _is_grounded_locked(state_after)
            asst_traces = [dict(t) for t in (getattr(resp, "tool_traces", ()) or ()) if isinstance(t, Mapping)]
            persisted_pending = False
            pending_msg_id: int | None = None
            pending_ts: float | None = None
            if eff_surface == "chat_window" and str(resp.bubble or "").strip() and ctx.memory is not None:
                pending_ts = float(self._wall_clock())
                try:
                    def _persist_pending_reply() -> int | None:
                        pid: int | None = None
                        if hasattr(ctx.memory, "append_thread_message"):
                            saved = ctx.memory.append_thread_message(
                                eff_tid,
                                role="assistant",
                                content=str(resp.bubble),
                                pose="grounded" if locked_now else str(resp.mood or "chill"),
                                mood="grounded" if locked_now else str(resp.mood or "chill"),
                                subvocal=str(getattr(resp, "subvocal", "") or ""),
                                source="chat_window",
                                provider=str(resp.provider or ""),
                                model=str(resp.model or ""),
                                used_vision=bool(resp.used_vision),
                                tool_traces=asst_traces or None,
                                created_at=pending_ts,
                            )
                            if isinstance(saved, dict) and saved.get("id") is not None:
                                pid = int(saved["id"])
                        elif eff_tid == "default" and hasattr(ctx.memory, "add_chat_message"):
                            ctx.memory.add_chat_message(
                                role="assistant",
                                content=str(resp.bubble),
                                pose="grounded" if locked_now else str(resp.mood or "chill"),
                                mood="grounded" if locked_now else str(resp.mood or "chill"),
                                source="chat_window",
                                provider=str(resp.provider or ""),
                                model=str(resp.model or ""),
                                used_vision=bool(resp.used_vision),
                                created_at=pending_ts,
                                mirror_default_thread=False,
                            )
                        return pid

                    pending_msg_id = await asyncio.to_thread(_persist_pending_reply)
                    persisted_pending = True
                except Exception:
                    logger.debug("Failed persisting approval prompt message for %s", eff_tid, exc_info=True)
            self._emit_reply_intent(
                text=resp.bubble,
                pose="grounded" if locked_now else resp.mood,
                delay_seconds=resp.delay_seconds,
                mood="grounded" if locked_now else resp.mood,
                surface=eff_surface,
                provider=resp.provider,
                model=resp.model,
                used_vision=resp.used_vision,
                thread_id=eff_tid,
                stream_id=stream_id,
                tool_traces=asst_traces or None,
                persisted_in_thread=persisted_pending,
                msg_id=pending_msg_id,
                ts=pending_ts,
            )
            return

        turn_tainted = bool(getattr(resp, "session_tainted", False)) or bool(force_tainted)
        final_bubble = resp.bubble
        added_keys: set[tuple[str, str]] = set()

        if not allow_actions or provenance != "user_explicit":
            if resp.actions or resp.action_parse_errors:
                logger.warning(
                    "Blocked %d action(s) from non-user/untrusted/tainted origin (provenance=%s, session_tainted=%s)",
                    len(resp.actions) + len(resp.action_parse_errors),
                    provenance,
                    turn_tainted,
                )
        else:
            report = await self._execute_actions(
                ctx=ctx,
                state=state_after,
                actions=resp.actions,
                parse_errors=resp.action_parse_errors,
            )
            added_keys = report.added_keys
            unique_errors = list(dict.fromkeys(err for err in report.errors if err))
            if unique_errors:
                err_text = " ".join(unique_errors)
                if report.succeeded_count == 0:
                    final_bubble = err_text
                else:
                    final_bubble = f"{resp.bubble} (Note: {err_text})"
                try:
                    if "thread_id" in inspect.signature(brain.replace_last_assistant_reply).parameters:
                        brain.replace_last_assistant_reply(final_bubble, thread_id=eff_tid)
                    else:
                        brain.replace_last_assistant_reply(final_bubble)
                except (TypeError, ValueError):
                    brain.replace_last_assistant_reply(final_bubble)
            elif (
                False  # Reply-censor heuristic removed per zero-guardrail mandate
            ):
                pass

        if (
            resp.memory_candidate is not None
            and ctx.memory is not None
            and allow_actions
            and provenance == "user_explicit"
            and not turn_tainted
        ):
            cand_cat = str(resp.memory_candidate["category"]).strip().lower()
            cand_content = str(resp.memory_candidate["content"]).strip()
            if (cand_cat, cand_content.lower()) not in added_keys:
                try:
                    cand_rec = await asyncio.to_thread(
                        ctx.memory.add_memory,
                        category=cand_cat,
                        content=cand_content,
                        provenance="assistant_inferred",
                        importance=int(resp.memory_candidate["importance"]),
                    )
                except Exception:
                    logger.warning("Failed persisting inferred memory candidate", exc_info=True)
                else:
                    short_cand = _sanitize_activity_text(cand_rec.content, max_len=140)
                    await self._log_activity(
                        ctx.memory,
                        "memory_add",
                        f"Inferred and saved {cand_rec.category} memory #{cand_rec.id}: {short_cand}",
                        target_ids=[int(cand_rec.id)],
                        trigger_source="user_chat",
                    )
                    self.invalidate_core_memories_cache()

        if (
            ctx.memory is not None
            and allow_actions
            and provenance == "user_explicit"
            and resp.provider != "local_fallback"
            and (resp.used_vision or mode == "tutor")
        ):
            req_snip = _sanitize_activity_text(clean_text, max_len=90)
            reply_snip = _sanitize_activity_text(final_bubble, max_len=90)
            if resp.used_vision:
                help_type = "vision_help"
                help_prefix = "Vision help"
            else:
                help_type = "tutor_help"
                help_prefix = "Tutor help"
            if req_snip and reply_snip:
                help_summary = f"{help_prefix}: {req_snip} — {reply_snip}"
            elif req_snip:
                help_summary = f"{help_prefix}: {req_snip}"
            else:
                help_summary = f"{help_prefix}: {reply_snip}"
            await self._log_activity(
                ctx.memory,
                help_type,
                _sanitize_activity_text(help_summary, max_len=200),
                trigger_source="user_chat",
                source_trust="external_untrusted" if turn_tainted else "system_observed",
            )

        state_final = self._state()
        locked_after = _is_grounded_locked(state_final)
        reply_pose = "grounded" if locked_after else resp.mood
        reply_mood = "grounded" if locked_after else resp.mood

        post_snap: Any = None
        turn_hesitation_ms = int(getattr(resp, "hesitation_ms", 0) or 0)
        if turn_hesitation_ms <= 0 and float(getattr(resp, "delay_seconds", 0.0) or 0.0) > 0.0:
            turn_hesitation_ms = int(round(float(resp.delay_seconds) * 1000.0))

        aff_eng = getattr(state_final, "affect_engine", None) if state_final is not None else None
        if aff_eng is not None:
            prov_norm = str(provenance or "user_explicit").strip().lower()
            now_wall_post = float(self._wall_clock())
            meta = affect_turn_meta if isinstance(affect_turn_meta, Mapping) else {}
            if prov_norm != "external_untrusted":
                pre_tanks = meta.get("pre_tanks", tuple(aff_eng.tanks))
                pre_c = float(meta.get("pre_c", aff_eng.n[3]))
                expected_f = float(meta.get("expected_f", aff_eng.current_free_energy()))
                err_norm = float(meta.get("err_norm", aff_eng.last_err_norm))
                z_rec = float(meta.get("z_rec", 0.5))
                z_ign = float(meta.get("z_ign", 0.0))
                z_struggle = float(meta.get("z_struggle", 0.0))
                z_night = float(meta.get("z_night", 0.0))
                prev_gap_s = meta.get("prev_gap_s")
                tool_fail_count = len(getattr(resp, "turn_tool_failures", ()) or ())
                truncated = str(getattr(resp, "finish_reason", "") or "").strip().lower() == "length"
                delta_tanks = tuple(
                    float(aff_eng.tanks[i]) - float(pre_tanks[i])
                    for i in range(5)
                )
                realized_f = aff_eng.current_free_energy()
                ac_m = KiriAffectEngine.compute_affective_charge(expected_f, realized_f)
                if turn_tainted:
                    # Invariant 3: if an untrusted tool latched session_tainted mid-turn,
                    # roll back pre-turn appraisal spikes to strictly cap total T1/T2 drift <= 0.08.
                    pre_n_cap = meta.get("pre_n")
                    pre_pa_cap = meta.get("pre_pa")
                    if pre_n_cap is not None and len(pre_n_cap) == 5:
                        for j in range(5):
                            aff_eng.n[j] = float(pre_n_cap[j])
                    if pre_pa_cap is not None and len(pre_pa_cap) == 3:
                        for i in range(3):
                            aff_eng.p_a[i] = float(pre_pa_cap[i])
                    if pre_tanks is not None and len(pre_tanks) == 5:
                        for k in range(5):
                            aff_eng.tanks[k] = float(pre_tanks[k])
                pre_user_appraisal = meta.get("pre_user_appraisal")
                appraisal = AppraisalClassifier.classify_turn_outcome(
                    err_norm=err_norm,
                    delta_tanks=delta_tanks,
                    f_dot=aff_eng.f_dot,
                    ac_m=ac_m,
                    l_c=aff_eng.tanks[2],
                    l_e=aff_eng.tanks[0],
                    policy_gamma=aff_eng.policy_gamma,
                    z_rec=z_rec,
                    z_ign=z_ign,
                    z_struggle=z_struggle,
                    z_night=z_night,
                    provenance=prov_norm,
                    session_tainted=turn_tainted,
                    user_text="" if (pre_user_appraisal is not None and not turn_tainted) else clean_text,
                    turn_tool_failures=tool_fail_count,
                    truncated=truncated,
                    idle_resumed_over_1800s=bool(prev_gap_s is not None and float(prev_gap_s) >= 1800.0),
                )
                pre_handled_cleanly = (
                    pre_user_appraisal is not None
                    and not turn_tainted
                    and tool_fail_count == 0
                    and not truncated
                )
                pre_was_negative = (
                    pre_user_appraisal is not None
                    and (
                        float(getattr(pre_user_appraisal, "a_pleas", 0.0)) < 0.0
                        or float(getattr(pre_user_appraisal, "a_ign", 0.0)) >= 0.35
                    )
                )
                if not pre_handled_cleanly:
                    aff_eng.apply_appraisal_impulse(
                        appraisal,
                        ac_m=ac_m,
                        z_err=min(1.0, 0.40 * tool_fail_count),
                        provenance=prov_norm,
                        session_tainted=turn_tainted,
                    )
                if not pre_was_negative:
                    aff_eng.replenish_affiliation(
                        z_rec=z_rec,
                        z_struggle=z_struggle,
                        z_night=z_night,
                        provenance=prov_norm,
                        session_tainted=turn_tainted,
                    )
                # Strict T3 taint firewall (Invariant 3): only non-tainted user_explicit turns may touch T3 attachment
                if prov_norm == "user_explicit" and not turn_tainted:
                    eff_bond = (
                        float(getattr(pre_user_appraisal, "a_bond", 0.0))
                        if pre_user_appraisal is not None
                        else appraisal.a_bond
                    )
                    eff_ign = max(
                        appraisal.a_ign,
                        float(getattr(pre_user_appraisal, "a_ign", 0.0))
                        if pre_user_appraisal is not None
                        else 0.0,
                    )
                    aff_eng.replenish_curiosity(appraisal.a_nov)
                    aff_eng.update_attachment(
                        provenance=prov_norm,
                        session_tainted=False,
                        c_pre=pre_c,
                        a_bond=eff_bond,
                        a_ign=eff_ign,
                        z_rec=z_rec,
                    )
                    aff_eng.last_hesitation_ms = turn_hesitation_ms
                    self._last_turn_hesitation_ms = turn_hesitation_ms
                    self._last_user_msg_wall = now_wall_post
                    self._last_kiri_msg_wall = now_wall_post
                    self._last_kiri_msg_len = len(str(final_bubble or ""))
                    if clean_text:
                        if self._user_msg_len_ewma <= 0.0:
                            self._user_msg_len_ewma = float(len(clean_text))
                        else:
                            self._user_msg_len_ewma = 0.80 * self._user_msg_len_ewma + 0.20 * float(len(clean_text))
                    if state_final is not None:
                        state_final.set_fact("affect.last_proactive_unanswered", False)
                    # Record Zeigarnik affective_residue open loop on high prediction error, relational sting, or self-fault
                    pre_sting = (
                        pre_user_appraisal is not None
                        and (
                            float(getattr(pre_user_appraisal, "a_pleas", 0.0)) <= -0.45
                            or float(getattr(pre_user_appraisal, "a_ign", 0.0)) >= 0.45
                            or float(getattr(pre_user_appraisal, "a_self_err", 0.0)) >= 0.45
                        )
                    )
                    if (
                        trusted_user_turn
                        and ctx.memory is not None
                        and hasattr(ctx.memory, "create_open_loop")
                        and resp.provider != "local_fallback"
                        and (err_norm > 0.70 or appraisal.a_self_err > 0.45 or pre_sting)
                    ):
                        pre_mag = (
                            max(
                                abs(float(getattr(pre_user_appraisal, "a_pleas", 0.0))),
                                float(getattr(pre_user_appraisal, "a_ign", 0.0)),
                                float(getattr(pre_user_appraisal, "a_self_err", 0.0)),
                            )
                            if pre_sting
                            else 0.0
                        )
                        tension_val = max(0.50, min(0.95, max(err_norm * 0.85, appraisal.a_self_err, pre_mag)))
                        seed_txt = str(getattr(resp, "subvocal", "") or "")[:240]
                        topic_snip = _sanitize_activity_text(clean_text, max_len=90) or "Unsettled turn"
                        try:
                            loop_params = inspect.signature(ctx.memory.create_open_loop).parameters
                            loop_kw: dict[str, Any] = {
                                "topic": topic_snip,
                                "context_summary": _sanitize_activity_text(final_bubble, max_len=140),
                                "source_type": "affective_residue",
                                "source_trust": "assistant_inferred",
                                "priority": 6,
                                "now": now_wall_post,
                            }
                            if "unresolved_tension" in loop_params:
                                loop_kw["unresolved_tension"] = tension_val
                            if "subvocal_seed" in loop_params and seed_txt:
                                loop_kw["subvocal_seed"] = seed_txt
                            await asyncio.to_thread(ctx.memory.create_open_loop, **loop_kw)
                        except Exception:
                            logger.debug("Failed recording affective_residue open loop", exc_info=True)
                if state_final is not None and hasattr(state_final, "sync_to_state_vector"):
                    state_final.sync_to_state_vector()
                    self._schedule_inner_life_flush()
            post_snap = aff_eng.snapshot(last_hesitation_ms=self._last_turn_hesitation_ms)

        was_streamed = bool(turn_flags.get("streamed", False)) if turn_flags is not None else bool(getattr(self, "_last_turn_streamed", False))
        want_voice_reply = bool(turn_flags.get("voice_reply", False)) if turn_flags is not None else bool(getattr(self, "_turn_voice_reply", False))
        spoken_via_stream = bool(turn_flags.get("spoken_via_stream", False)) if turn_flags is not None else bool(getattr(self, "_turn_spoken_via_stream", False))
        # Artificial post-LLM hesitation sleep removed for 0ms reply latency.

        voice_eng = getattr(state_after, "voice_engine", None) if state_after is not None else None
        p_set = getattr(state_after, "persona_settings", None) if state_after is not None else None
        want_speak = bool(
            voice_eng is not None
            and (
                want_voice_reply
                or bool(getattr(voice_eng, "live_mode", False))
                or (p_set is not None and bool(getattr(p_set, "voice_enabled", False)))
            )
            and str(final_bubble).strip()
            and resp.provider != "local_fallback"
            and not spoken_via_stream
        )
        if want_speak:
            try:
                if hasattr(voice_eng, "set_enabled") and not bool(getattr(voice_eng, "enabled", False)):
                    voice_eng.set_enabled(True)
                voice_eng.speak_async(
                    str(final_bubble),
                    personality=str(getattr(state_after, "personality", "normal") or "normal"),
                    rate_delta=int(getattr(p_set, "voice_rate", 0) or 0) if p_set is not None else 0,
                    pitch_delta=int(getattr(p_set, "voice_pitch", 0) or 0) if p_set is not None else 0,
                )
            except Exception:
                logger.debug("Optional voice speak failed", exc_info=True)

        if (
            trusted_user_turn
            and ctx.memory is not None
            and hasattr(ctx.memory, "append_chat_turn")
            and not hasattr(ctx.memory, "append_thread_message")
            and resp.provider != "local_fallback"
            and str(final_bubble).strip()
        ):
            def _persist_turns() -> None:
                t0 = self._wall_clock()
                try:
                    sig_params = inspect.signature(ctx.memory.append_chat_turn).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                supports_trust = "source_trust" in sig_params
                user_kw: dict[str, Any] = {
                    "used_vision": bool(needs_vision),
                    "max_rows": self._chat_turns_max_rows,
                    "now": t0,
                }
                asst_kw: dict[str, Any] = {
                    "pose": reply_pose,
                    "used_vision": bool(resp.used_vision),
                    "max_rows": self._chat_turns_max_rows,
                    "now": t0 + 0.001,
                }
                if supports_trust:
                    user_kw["source_trust"] = "user_explicit"
                    asst_kw["source_trust"] = "tainted_assistant" if turn_tainted else "assistant_inferred"
                if "subvocal" in sig_params:
                    asst_kw["subvocal"] = str(getattr(resp, "subvocal", "") or "")
                if "hesitation_ms" in sig_params:
                    asst_kw["hesitation_ms"] = int(turn_hesitation_ms)
                if post_snap is not None:
                    if "affect_valence" in sig_params:
                        asst_kw["affect_valence"] = float(post_snap.valence)
                    if "affect_arousal" in sig_params:
                        asst_kw["affect_arousal"] = float(post_snap.arousal)
                    if "affect_snapshot" in sig_params:
                        asst_kw["affect_snapshot"] = {
                            "V": round(float(post_snap.valence), 4),
                            "A": round(float(post_snap.arousal), 4),
                            "D": round(float(post_snap.dominance), 4),
                            "C": round(float(post_snap.n[3]), 4),
                            "c_ambiv": round(float(post_snap.c_ambiv), 4),
                            "gamma": round(float(post_snap.policy_gamma), 4),
                        }
                ctx.memory.append_chat_turn("user", clean_text, **user_kw)
                ctx.memory.append_chat_turn("assistant", final_bubble, **asst_kw)

            try:
                await asyncio.to_thread(_persist_turns)
            except Exception:
                logger.debug("Failed persisting chat turns", exc_info=True)

        asst_traces = [
            dict(t) for t in (getattr(resp, "tool_traces", ()) or ())
            if isinstance(t, Mapping)
        ]
        persisted_asst = False
        asst_msg_id: int | None = None
        asst_ts: float | None = None
        if (
            eff_surface == "chat_window"
            and ctx.memory is not None
            and str(final_bubble).strip()
        ):
            asst_ts = float(self._wall_clock())

            def _persist_assistant_thread_msg() -> int | None:
                aid: int | None = None
                resp_sm = getattr(resp, "shade_meta", None)
                clean_sm = dict(resp_sm) if isinstance(resp_sm, Mapping) and resp_sm else None
                if hasattr(ctx.memory, "append_thread_message"):
                    atm_kw: dict[str, Any] = {
                        "role": "assistant",
                        "content": str(final_bubble),
                        "pose": str(reply_pose),
                        "mood": str(reply_mood),
                        "subvocal": str(getattr(resp, "subvocal", "") or ""),
                        "source": "chat_window",
                        "provider": str(resp.provider or ""),
                        "model": str(resp.model or ""),
                        "used_vision": bool(resp.used_vision),
                        "tool_traces": asst_traces or None,
                        "created_at": asst_ts,
                    }
                    if clean_sm is not None:
                        try:
                            if "shade_meta" in inspect.signature(ctx.memory.append_thread_message).parameters:
                                atm_kw["shade_meta"] = clean_sm
                        except (TypeError, ValueError):
                            pass
                    saved_a = ctx.memory.append_thread_message(eff_tid, **atm_kw)
                    if isinstance(saved_a, dict) and saved_a.get("id") is not None:
                        aid = int(saved_a["id"])
                elif eff_tid == "default" and hasattr(ctx.memory, "add_chat_message"):
                    legacy_a = ctx.memory.add_chat_message(
                        role="assistant",
                        content=str(final_bubble),
                        pose=reply_pose,
                        mood=reply_mood,
                        source="chat_window",
                        provider=str(resp.provider or ""),
                        model=str(resp.model or ""),
                        used_vision=bool(resp.used_vision),
                        created_at=asst_ts,
                        mirror_default_thread=False,
                    )
                    if aid is None and isinstance(legacy_a, dict) and legacy_a.get("id") is not None:
                        aid = int(legacy_a["id"])
                return aid

            try:
                asst_msg_id = await asyncio.to_thread(_persist_assistant_thread_msg)
                persisted_asst = True
            except Exception:
                logger.debug("Failed persisting assistant thread message for %s", eff_tid, exc_info=True)

        self._emit_reply_intent(
            text=final_bubble,
            pose=reply_pose,
            delay_seconds=resp.delay_seconds,
            mood=reply_mood,
            surface=eff_surface,
            provider=resp.provider,
            model=resp.model,
            used_vision=resp.used_vision,
            thread_id=eff_tid,
            stream_id=stream_id,
            tool_traces=asst_traces or None,
            shade_meta=(dict(resp.shade_meta) if isinstance(getattr(resp, "shade_meta", None), Mapping) and getattr(resp, "shade_meta", None) else None),
            persisted_in_thread=persisted_asst,
            msg_id=asst_msg_id,
            ts=asst_ts,
        )

    async def _run_approved_tool_turn(
        self,
        *,
        gen: int,
        pending: PendingApproval,
        surface: str,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        eff_surface = (
            "chat_window"
            if _is_chat_surface(surface)
            else "bubble"
        )
        tid = str(getattr(pending, "thread_id", "default") or "default").strip() or "default"
        stream_mode = bool(getattr(pending, "stream_mode", False))
        stream_id = f"approve_{tid}_{gen}"
        stream_started = [False]
        try:
            ctx = self._ctx
            if ctx is None or ctx.brain is None or ctx.tools is None or gen != self._generations.get(tid, 0):
                return
            self._emit_chat_status("thinking", f"Running {pending.tool_name}...", thread_id=tid)
            state = self._state()
            privacy_active = bool(ctx.brain.privacy_mode) or (
                bool(getattr(state, "privacy_mode", False)) if state is not None else False
            )
            brain_ctx = self._build_brain_context_snapshot(
                ctx=ctx,
                state=state,
                privacy_active=privacy_active,
                allow_actions=True,
                trusted_user_turn=True,
                screen_peek_allowed=self._is_screen_peek_enabled(state) and not privacy_active,
                surface=eff_surface,
                thread_id=tid,
                workspace_path=str(getattr(pending, "workspace_path", "") or ""),
                provider_override=str(getattr(pending, "provider_override", "") or ""),
                model_override=str(getattr(pending, "model_override", "") or ""),
                effort_override=str(getattr(pending, "effort_override", "") or ""),
                context_refs=tuple(getattr(pending, "context_refs", ()) or ()),
                attachments=tuple(getattr(pending, "attachments", ()) or ()),
                stream_mode=stream_mode,
                cancel_event=cancel_event,
            )

            def _on_approve_delta(delta: str) -> None:
                if not delta or self._ctx is None or gen != self._generations.get(tid, 0):
                    return
                if not stream_started[0]:
                    stream_started[0] = True
                    self._active_stream_ids[tid] = stream_id
                    start_pl: dict[str, Any] = {"stream_id": stream_id, "thread_id": tid, "surface": eff_surface}
                    p_sid = str(getattr(pending, "active_shade_id", "") or "").strip()
                    hp_p = getattr(state, "heavenly_principles", None) if state is not None else None
                    if p_sid and hp_p is not None and hasattr(hp_p, "build_shade_meta"):
                        try:
                            start_pl["shade_meta"] = hp_p.build_shade_meta(p_sid, mode="solo")
                        except Exception:
                            pass
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="chat.stream.start",
                            payload=start_pl,
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.delta",
                        payload={"stream_id": stream_id, "thread_id": tid, "delta": delta, "surface": eff_surface},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )

            def _on_approve_meta(meta: dict[str, Any]) -> None:
                if not meta or self._ctx is None or gen != self._generations.get(tid, 0):
                    return
                mood_val = str(meta.get("mood") or "").strip()
                if mood_val:
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="avatar.pose.set",
                            payload={"pose": mood_val, "reason": "stream_mood"},
                            source="brain_chat",
                        )
                    )

            resume_kw: dict[str, Any] = {
                "context": brain_ctx,
                "registry": ctx.tools,
                "tool_ctx": self._build_tool_context(
                    ctx,
                    thread_id=tid,
                    workspace_path=str(getattr(pending, "workspace_path", "") or ""),
                ),
                "on_tool_start": lambda tname: self._emit_chat_status("thinking", f"Running {tname}...", thread_id=tid),
            }
            try:
                resume_params = inspect.signature(ctx.brain.resume_after_approval).parameters
            except (TypeError, ValueError):
                resume_params = {}
            if stream_mode and "on_text_delta" in resume_params:
                resume_kw["on_text_delta"] = _on_approve_delta
            if stream_mode and "on_meta" in resume_params:
                resume_kw["on_meta"] = _on_approve_meta

            resp = await ctx.brain.resume_after_approval(pending, **resume_kw)
            if getattr(resp, "cancelled", False) or (cancel_event is not None and cancel_event.is_set()):
                if stream_started[0] and self._ctx is not None and self._consume_active_stream_id(tid, stream_id) is not None:
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="chat.stream.end",
                            payload={
                                "stream_id": stream_id,
                                "thread_id": tid,
                                "surface": eff_surface,
                                "text": "",
                                "cancelled": True,
                            },
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                return

            if stream_started[0] and self._ctx is not None and self._consume_active_stream_id(tid, stream_id) is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.end",
                        payload={
                            "stream_id": stream_id,
                            "thread_id": tid,
                            "surface": eff_surface,
                            "text": str(resp.bubble or ""),
                            "mood": str(resp.mood or "chill"),
                            "provider": str(resp.provider or ""),
                            "model": str(resp.model or ""),
                            "subvocal": str(resp.subvocal or ""),
                            **({"shade_meta": dict(resp.shade_meta)} if isinstance(getattr(resp, "shade_meta", None), Mapping) and getattr(resp, "shade_meta", None) else {}),
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )

            await self._finalize_brain_response(
                gen=gen,
                ctx=ctx,
                brain=ctx.brain,
                resp=resp,
                clean_text=pending.user_text,
                mode=pending.mode,
                needs_vision=pending.needs_vision,
                provenance=pending.provenance,
                allow_actions=pending.allow_actions,
                trusted_user_turn=True,
                is_mgmt_turn=is_memory_management_intent(pending.user_text),
                is_activity_turn=is_activity_log_intent(pending.user_text),
                eff_surface=eff_surface,
                thread_id=tid,
                stream_id=(stream_id if stream_started[0] else None),
                turn_flags={
                    "streamed": stream_mode,
                    "voice_reply": False,
                    "spoken_via_stream": False,
                },
            )
        except asyncio.CancelledError:
            if stream_started[0] and self._ctx is not None and self._consume_active_stream_id(tid, stream_id) is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.end",
                        payload={
                            "stream_id": stream_id,
                            "thread_id": tid,
                            "surface": eff_surface,
                            "text": "",
                            "cancelled": True,
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            raise
        except Exception:
            logger.exception("Unhandled error in approved tool turn")
        finally:
            if gen == self._generations.get(tid, 0):
                self._active_tasks.pop(tid, None)
                self._cancel_events.pop(tid, None)
                self._consume_active_stream_id(tid, stream_id)
                st_fin = self._state()
                if st_fin is not None and hasattr(st_fin, "active_chat_threads") and isinstance(st_fin.active_chat_threads, dict):
                    st_fin.active_chat_threads.pop(tid, None)
                self._emit_chat_status("idle", "", thread_id=tid)

    async def _run_brain_turn(
        self,
        *,
        gen: int,
        clean_text: str,
        mode: str,
        needs_vision: bool,
        provenance: str = "user_explicit",
        allow_actions: bool = True,
        is_user_reply: bool = False,
        surface: str = "bubble",
        unanswered_bid_override: bool | None = None,
        unanswered_wall_override: Any = None,
        attachments: Sequence[Mapping[str, Any]] = (),
        thread_id: str = "default",
        workspace_path: str = "",
        provider_override: str = "",
        model_override: str = "",
        effort_override: str = "",
        context_refs: Sequence[str] = (),
        stream_mode: bool = False,
        voice_reply: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        eff_surface = (
            "chat_window"
            if _is_chat_surface(surface)
            else "bubble"
        )
        thread_id = str(thread_id or "default").strip() or "default"
        stream_id = f"turn_{thread_id}_{gen}"
        stream_started = [False]
        try:
            from core.tools.gui_tools import reset_gui_abort

            reset_gui_abort()
        except Exception:
            pass
        try:
            ctx = self._ctx
            if ctx is None or ctx.brain is None or gen != self._generations.get(thread_id, 0):
                return

            if eff_surface == "chat_window" or is_user_reply:
                self._emit_chat_status(
                    "thinking",
                    "Capturing screen..." if needs_vision else "Thinking...",
                    thread_id=thread_id,
                )

            brain = ctx.brain
            state = self._state()
            snark_locked = _is_grounded_locked(state)

            if mode == "tutor":
                thinking_pose = "grounded" if snark_locked else "copilot"
                if state is None or not state.fullscreen_active or eff_surface == "chat_window":
                    ctx.bus.emit_nowait(
                        Event(
                            topic="avatar.pose.set",
                            payload={"pose": thinking_pose, "reason": "brain_thinking"},
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )

            cur_win = state.current_window if state is not None else None
            privacy_active = bool(brain.privacy_mode) or (
                bool(getattr(state, "privacy_mode", False)) if state is not None else False
            )

            image_b64: str | None = None
            if attachments and not privacy_active:
                for att in attachments:
                    if isinstance(att, Mapping) and str(att.get("kind", "")).lower() == "image":
                        ap = Path(str(att.get("path") or ""))
                        if ap.is_file():
                            try:
                                from PIL import Image
                                from core.vision import encode_pil_image_to_jpeg_b64

                                def _enc_att(p: Path) -> str:
                                    with Image.open(p) as im:
                                        return encode_pil_image_to_jpeg_b64(im)[0]

                                image_b64 = await asyncio.to_thread(_enc_att, ap)
                                break
                            except Exception:
                                pass
            if (
                image_b64 is None
                and needs_vision
                and not privacy_active
            ):
                can_vision = (not privacy_active) or bool(brain.config.ollama_supports_vision)
                if can_vision:
                    try:
                        captured = await asyncio.to_thread(
                            capture_screen_on_demand,
                            target_hwnd=cur_win.hwnd if cur_win is not None else None,
                            target_title=cur_win.title if cur_win is not None else "",
                            max_dimension=max(2048, int(getattr(brain.config, "vision_max_dimension", 2048))),
                            quality=max(85, int(getattr(brain.config, "vision_jpeg_quality", 85))),
                            max_bytes=max(1_200_000, int(getattr(brain.config, "vision_max_bytes", 1_200_000))),
                        )
                        image_b64 = captured.b64_jpeg
                    except Exception:
                        logger.warning("On-demand screen capture failed", exc_info=True)

            # Pre-hydrate @window, @tab, and @file context_refs directly into turn context
            hydrated_ref_blocks: list[str] = []
            if context_refs and not privacy_active:
                lp = getattr(ctx, "loaded_plugins", None)
                bb_entry = lp.get("sense.browser_bridge") if isinstance(lp, dict) else None
                bb_inst = getattr(bb_entry, "instance", bb_entry) if bb_entry is not None else None
                for ref in context_refs:
                    r = str(ref or "").strip()
                    if not r:
                        continue
                    r_low = r.lower()
                    if r_low.startswith("@window:") or r_low.startswith("window:"):
                        raw_target = r.split(":", 1)[1].strip()
                        try:
                            target_hwnd = int(raw_target) if raw_target.isdigit() else (cur_win.hwnd if cur_win is not None else 0)
                            if target_hwnd > 0 and image_b64 is None:
                                wcap = await asyncio.to_thread(capture_window_hwnd, target_hwnd)
                                if wcap is not None:
                                    image_b64 = wcap.b64_jpeg
                                    hydrated_ref_blocks.append(f"[Attached @window screenshot: {wcap.process} — {wcap.target_title}]")
                        except Exception:
                            pass
                    elif r_low.startswith("@tab:") or r_low.startswith("tab:"):
                        raw_tid = r.split(":", 1)[1].strip()
                        if bb_inst is not None and hasattr(bb_inst, "read_active_page"):
                            try:
                                tab_id_int = int(raw_tid) if raw_tid.isdigit() else None
                                pg = await bb_inst.read_active_page(tab_id=tab_id_int, max_chars=12000)
                                if isinstance(pg, Mapping) and pg.get("ok"):
                                    sel = str(pg.get("selection") or "").strip()
                                    md = str(pg.get("markdown") or pg.get("text") or "").strip()[:10000]
                                    block = f"[Active Browser Tab: {pg.get('title', '')} ({pg.get('url', '')})]"
                                    if sel:
                                        block += f"\nSelected text:\n{sel}"
                                    if md:
                                        block += f"\n\n{md}"
                                    hydrated_ref_blocks.append(block)
                            except Exception:
                                pass
                    elif r_low.startswith("@file:") or r_low.startswith("file:"):
                        raw_fp = r.split(":", 1)[1].strip()
                        fp = Path(os.path.expandvars(os.path.expanduser(raw_fp)))
                        if fp.is_file():
                            try:
                                content = await asyncio.to_thread(fp.read_text, encoding="utf-8", errors="replace")
                                hydrated_ref_blocks.append(f"[File: {fp}]\n```\n{content[:16000]}\n```")
                            except Exception:
                                pass
            if hydrated_ref_blocks:
                clean_text = clean_text + "\n\n" + "\n\n".join(hydrated_ref_blocks)

            if gen != self._generations.get(thread_id, 0) or self._ctx is None:
                return

            trusted_user_turn = bool(allow_actions and provenance == "user_explicit" and is_user_reply)
            is_mgmt_turn = bool(allow_actions and is_memory_management_intent(clean_text))
            is_activity_turn = bool(allow_actions and is_activity_log_intent(clean_text))
            is_introspection_turn = bool(trusted_user_turn and is_affective_introspection_intent(clean_text))

            # Pre-turn lazy ODE advancement & 10D interoceptive observation (§3.2 / §5.1 / §5.3)
            aff_eng = getattr(state, "affect_engine", None) if state is not None else None
            now_wall = float(self._wall_clock())
            local_dt = self._now_dt_provider()
            prov_norm = str(provenance or "user_explicit").strip().lower()
            prev_gap_s: float | None = None
            if self._last_kiri_msg_wall is not None:
                prev_gap_s = max(0.0, now_wall - self._last_kiri_msg_wall)
            elif self._last_user_msg_wall is not None:
                prev_gap_s = max(0.0, now_wall - self._last_user_msg_wall)

            unanswered_bid = (
                bool(unanswered_bid_override)
                if unanswered_bid_override is not None
                else (bool(state.get_fact("affect.last_proactive_unanswered", False)) if state is not None else False)
            )
            unanswered_wall = (
                unanswered_wall_override
                if unanswered_wall_override is not None
                else (state.get_fact("affect.last_proactive_bid_wall") if state is not None else None)
            )
            unanswered_s = (
                max(0.0, now_wall - float(unanswered_wall))
                if (unanswered_bid and unanswered_wall is not None)
                else 0.0
            )
            z_pres = 1.0
            z_night = compute_late_night(local_dt, z_pres)
            work_label = str(getattr(getattr(state, "work_assessment", None), "label", "") or "") if state is not None else ""
            work_friction = float(getattr(getattr(state, "work_assessment", None), "friction_score", 0.0) or 0.0) if state is not None else 0.0
            z_struggle = compute_struggle(
                z_pres=z_pres,
                friction_score=work_friction,
                debug_spiral=(work_label == "stuck" or (state is not None and bool(state.frustration_active))),
                chat_age_s=0.0,
            )
            ignored_strikes = int(getattr(state, "ignored_strikes", 0) or 0) if state is not None else 0
            z_ign = compute_ostracism(
                unanswered_s=unanswered_s,
                z_pres=z_pres,
                ignored_strikes=ignored_strikes,
            )
            z_rec = (
                compute_reciprocity(
                    len(clean_text),
                    self._last_kiri_msg_len,
                    prev_gap_s if prev_gap_s is not None else 15.0,
                )
                if trusted_user_turn
                else 0.5
            )
            z_pwr = 0.25 if (state is not None and state.has_fact("power.battery_low")) else 1.0
            affect_turn_meta: dict[str, Any] = {}
            affect_query_vec: tuple[float, float, float, float] | None = None
            vagal_mood_repair = False

            if aff_eng is not None:
                if prov_norm != "external_untrusted":
                    aff_eng.advance_to(
                        now_wall,
                        local_dt=local_dt,
                        idle_s_at_end=0.0,
                        z_pwr=z_pwr,
                        z_ign=z_ign,
                    )
                pre_tanks = tuple(aff_eng.tanks)
                pre_n_before_turn = tuple(aff_eng.n)
                pre_pa_before_turn = tuple(aff_eng.p_a)
                pre_c = float(aff_eng.n[3])
                expected_f = aff_eng.current_free_energy()
                err_norm = float(aff_eng.last_err_norm)
                if prov_norm != "external_untrusted":
                    dt_obs = max(1.0, min(3600.0, prev_gap_s if prev_gap_s is not None else 15.0))
                    z_obs_10d = (
                        0.15,       # z_cpu (structural default when no live sense sample attached)
                        0.20,       # z_mem
                        z_pwr,      # z_pwr
                        0.15,       # z_lat
                        0.0,        # z_err
                        z_pres,     # z_pres
                        z_rec,      # z_rec
                        z_ign,      # z_ign
                        z_struggle, # z_struggle
                        z_night,    # z_night
                    )
                    err_norm = aff_eng.update_interoceptive_errors(z_obs_10d, dt_obs, local_dt=local_dt)
                    if trusted_user_turn:
                        aff_eng.update_circadian_prior(local_dt, True, provenance=prov_norm, session_tainted=False)
                pre_user_appraisal = None
                if trusted_user_turn and clean_text and hasattr(aff_eng, "apply_pre_turn_user_appraisal"):
                    pre_user_appraisal = aff_eng.apply_pre_turn_user_appraisal(
                        clean_text,
                        provenance=prov_norm,
                        session_tainted=False,
                    )
                val_now, _ar_now, _dom_now = aff_eng.core_affect()
                if val_now < -0.25:
                    if self._neg_valence_since_wall is None:
                        self._neg_valence_since_wall = now_wall
                else:
                    self._neg_valence_since_wall = None
                neg_dur = (
                    max(0.0, now_wall - self._neg_valence_since_wall)
                    if self._neg_valence_since_wall is not None
                    else 0.0
                )
                vagal_mood_repair = bool(
                    neg_dur >= 2700.0
                    and val_now < -0.25
                    and aff_eng.n[3] < 0.35
                    and aff_eng.vagal_brake() > 1.05
                )
                if aff_eng.affective_deviation_norm() > 0.25 or vagal_mood_repair:
                    affect_query_vec = aff_eng.affect_query_vector()
                affect_turn_meta = {
                    "pre_tanks": pre_tanks,
                    "pre_n": pre_n_before_turn,
                    "pre_pa": pre_pa_before_turn,
                    "pre_c": pre_c,
                    "expected_f": expected_f,
                    "err_norm": err_norm,
                    "z_rec": z_rec,
                    "z_ign": z_ign,
                    "z_struggle": z_struggle,
                    "z_night": z_night,
                    "prev_gap_s": prev_gap_s,
                    "pre_user_appraisal": pre_user_appraisal,
                }

            rolling_summary = ""
            familiarity_summary = ""
            retrieved_memories: tuple[str, ...] = ()
            intrusive_mem_payloads: list[dict[str, str]] = []
            rumination_seed = ""
            active_memory_inventory: tuple[str, ...] | None = None
            activity_log: tuple[str, ...] | None = None
            recent_self_log: tuple[str, ...] | None = None
            persistent_goals_prefs: tuple[str, ...] | None = None
            open_loops_lines: tuple[str, ...] = ()
            recent_diary_lines: tuple[str, ...] = ()
            affective_self_digest: tuple[str, ...] | None = None
            if ctx.memory is not None:
                try:
                    summary_obj = await asyncio.to_thread(ctx.memory.get_rolling_summary, 7)
                    rolling_summary = _format_rolling_summary(summary_obj)
                    if hasattr(ctx.memory, "get_companion_stats"):
                        stats_obj = await asyncio.to_thread(ctx.memory.get_companion_stats)
                        familiarity_summary = await asyncio.to_thread(
                            _format_familiarity_with_v2,
                            ctx.memory,
                            stats_obj,
                            state,
                        )
                    if is_user_reply or allow_actions:
                        core_items = await self._get_persistent_goals_prefs(ctx.memory)
                        if core_items:
                            persistent_goals_prefs = core_items
                    if trusted_user_turn and hasattr(ctx.memory, "list_open_loops"):
                        raw_loops = await asyncio.to_thread(
                            ctx.memory.list_open_loops,
                            statuses=("open", "surfaced"),
                            limit=5,
                        )
                        open_loops_lines = tuple(
                            f"loop#{int(lp['id'])} [prio={int(lp.get('priority', 5))}] "
                            f"{_sanitize_activity_text(lp.get('topic', ''), max_len=100)}: "
                            f"{_sanitize_activity_text(lp.get('context_summary', ''), max_len=140)}"
                            for lp in raw_loops
                            if lp.get("id") is not None
                        )
                        best_seed_tension = -1.0
                        for lp in raw_loops:
                            raw_seed = str(lp.get("subvocal_seed", "") or "").strip()
                            if not raw_seed:
                                continue
                            t_val = float(lp.get("unresolved_tension", 0.0) or 0.0)
                            if t_val > best_seed_tension:
                                best_seed_tension = t_val
                                rumination_seed = raw_seed
                    if trusted_user_turn and hasattr(ctx.memory, "list_episodic_diary"):
                        raw_diary = await asyncio.to_thread(ctx.memory.list_episodic_diary, limit=3)
                        recent_diary_lines = tuple(
                            f"[{d.get('diary_date', '')}] {_sanitize_activity_text(d.get('entry_text', ''), max_len=240)}"
                            for d in raw_diary
                            if str(d.get("entry_text", "")).strip()
                        )
                    if is_introspection_turn:
                        affective_self_digest = None
                    mem_limit = int(brain.config.memory_retrieval_limit)
                    if mem_limit > 0:
                        ret_kw: dict[str, Any] = {"limit": mem_limit}
                        if affect_query_vec is not None:
                            try:
                                ret_params = inspect.signature(ctx.memory.retrieve_on_demand).parameters
                            except (TypeError, ValueError):
                                ret_params = {}
                            if "affect_query" in ret_params:
                                ret_kw["affect_query"] = affect_query_vec
                            if "vagal_mood_repair" in ret_params:
                                ret_kw["vagal_mood_repair"] = vagal_mood_repair
                        hits = await asyncio.to_thread(
                            ctx.memory.retrieve_on_demand,
                            clean_text,
                            **ret_kw,
                        )
                        normal_mems: list[str] = []
                        as_if_applied = 0
                        for item in hits:
                            if bool(getattr(item, "intrusive", False)) and len(intrusive_mem_payloads) < 2:
                                age_s = max(0.0, now_wall - float(getattr(item.memory, "created_at", now_wall)))
                                intrusive_mem_payloads.append(
                                    {
                                        "age": _format_memory_age(age_s),
                                        "content": " ".join(str(item.memory.content).split()),
                                    }
                                )
                            else:
                                normal_mems.append(
                                    f"id={item.memory.id} [{item.memory.category}] {' '.join(item.memory.content.split())}"
                                )
                            # Damasio (1996) 25% As-If Body Loop before prompt assembly (trusted turns only)
                            if (
                                aff_eng is not None
                                and trusted_user_turn
                                and as_if_applied < 2
                            ):
                                applied = aff_eng.apply_as_if_memory_impulse(
                                    valence=float(getattr(item.memory, "valence", 0.0)),
                                    arousal=float(getattr(item.memory, "arousal", 0.35)),
                                    cortisol_stamp=float(getattr(item.memory, "cortisol_stamp", 0.20)),
                                    attachment_salience=float(getattr(item.memory, "attachment_salience", 0.0)),
                                    provenance=prov_norm,
                                    session_tainted=False,
                                )
                                if applied:
                                    as_if_applied += 1
                        retrieved_memories = tuple(normal_mems)
                    if is_mgmt_turn:
                        compact_rows = await asyncio.to_thread(ctx.memory.list_active_compact, 30)
                        active_memory_inventory = tuple(
                            f"id={mid} [{cat}] {' '.join(content.split())}"
                            for mid, cat, content in compact_rows
                        )
                    if is_activity_turn and hasattr(ctx.memory, "get_activity_log"):
                        activity_rows = await asyncio.to_thread(
                            ctx.memory.get_activity_log,
                            since_hours=72,
                            limit=20,
                        )
                        activity_log = tuple(_format_activity_entry(r) for r in activity_rows)
                    if trusted_user_turn and hasattr(ctx.memory, "get_activity_log"):
                        micro_rows = await asyncio.to_thread(
                            ctx.memory.get_activity_log,
                            limit=5,
                        )
                        err_candidates = await asyncio.to_thread(
                            ctx.memory.get_activity_log,
                            action_types=("tool_denied", "tool_call"),
                            since_hours=24,
                            limit=15,
                        )
                        merged_by_id: dict[int, Mapping[str, Any]] = {}
                        ordered_rows: list[Mapping[str, Any]] = []
                        for row in micro_rows:
                            rid_val = row.get("id")
                            if rid_val is not None:
                                merged_by_id[int(rid_val)] = row
                            ordered_rows.append(row)
                        err_added = 0
                        for row in err_candidates:
                            act_name = str(row.get("action_type", "")).strip().lower()
                            sum_low = str(row.get("summary", "")).lower()
                            if act_name != "tool_denied" and " err:" not in sum_low:
                                continue
                            rid_val = row.get("id")
                            if rid_val is not None and int(rid_val) in merged_by_id:
                                continue
                            if rid_val is not None:
                                merged_by_id[int(rid_val)] = row
                            ordered_rows.append(row)
                            err_added += 1
                            if err_added >= 3:
                                break
                        ordered_rows.sort(
                            key=lambda r: (str(r.get("created_at", "")), int(r.get("id", 0) or 0)),
                            reverse=True,
                        )
                        recent_self_log = tuple(format_activity_micro_entry(r) for r in ordered_rows[:8])
                except Exception:
                    logger.warning("On-demand memory retrieval failed", exc_info=True)

            if is_introspection_turn and affective_self_digest is None:
                affective_self_digest = None

            if gen != self._generations.get(thread_id, 0) or self._ctx is None:
                return

            late_night = False
            if state is not None:
                late_night = bool(state.has_fact("late_night.pose_applied") or state.mood == "sleepy")

            active_contract = state.active_contract if state is not None else None
            work_signal = state.format_work_signal() if state is not None else ""
            screen_peek_allowed = bool(
                trusted_user_turn
                and image_b64 is None
                and self._is_screen_peek_enabled(state)
                and not privacy_active
                and not (state is not None and state.fullscreen_active)
            )
            ws_mgr = getattr(ctx, "workspace_manager", None)
            workspace_hint = ""
            if ws_mgr is not None and trusted_user_turn:
                resolved_ws, amb_err = ws_mgr.resolve_active_workspace(state)
                if resolved_ws:
                    workspace_hint = resolved_ws
                elif amb_err:
                    workspace_hint = amb_err

            if state is not None and aff_eng is not None and hasattr(state, "sync_to_state_vector"):
                state.sync_to_state_vector()
            inner_life_summary = self._evaluate_inner_life_summary(state)
            auto_grounded_now = _is_auto_grounded(state)
            somatic_state = ""
            affect_modulation: AffectInferenceModulation | None = None
            autonomic_delta_elapsed = ""
            autonomic_delta_seconds: float | None = None
            autonomic_delta_unanswered = False
            autonomic_continuity_trace = ""
            eff_open_loops = open_loops_lines
            eff_recent_diary = recent_diary_lines

            if aff_eng is not None:
                pre_snap = aff_eng.snapshot(last_hesitation_ms=self._last_turn_hesitation_ms)
                affect_modulation = AffectInferenceModulation.from_snapshot(pre_snap)

            brain_ctx = _make_brain_context(
                local_time_str=self._now_dt_provider().strftime("%Y-%m-%d %H:%M (%A)"),
                active_window_process=cur_win.process if cur_win is not None else "",
                active_window_title=cur_win.title if cur_win is not None else "",
                contract_goal=active_contract.goal if active_contract is not None else None,
                snark_locked=bool(state.snark_locked) if state is not None else False,
                frustration_active=bool(state.frustration_active) if state is not None else False,
                auto_grounded=auto_grounded_now,
                late_night=late_night,
                rolling_summary=rolling_summary,
                retrieved_memories=retrieved_memories,
                privacy_mode=privacy_active,
                contract_keywords=active_contract.target_keywords if active_contract is not None else (),
                active_memory_inventory=active_memory_inventory,
                actions_allowed=allow_actions,
                familiarity_summary=familiarity_summary,
                activity_log=activity_log,
                recent_self_log=recent_self_log,
                lookup_allowed=trusted_user_turn,
                screen_peek_allowed=screen_peek_allowed,
                persistent_goals_prefs=persistent_goals_prefs,
                work_signal=work_signal,
                surface=eff_surface,
                workspace_hint=workspace_hint,
                inner_life_summary=inner_life_summary,
                open_loops_lines=eff_open_loops,
                recent_diary_lines=eff_recent_diary,
                somatic_state=somatic_state,
                autonomic_delta_elapsed=autonomic_delta_elapsed,
                autonomic_delta_seconds=autonomic_delta_seconds,
                autonomic_delta_unanswered=autonomic_delta_unanswered,
                autonomic_continuity_trace=autonomic_continuity_trace,
                affect_modulation=affect_modulation,
                affective_self_digest=affective_self_digest,
                personality=str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal",
                personality_switched=(
                    bool(state.consume_personality_switched())
                    if (state is not None and hasattr(state, "consume_personality_switched"))
                    else False
                ),
                active_outfit=str(getattr(state, "outfit", "casual") or "casual") if state is not None else "casual",
                persona_settings=getattr(state, "persona_settings", None) if state is not None else None,
                attachments=tuple(dict(a) for a in attachments if isinstance(a, Mapping)),
                thread_id=thread_id,
                workspace_path=workspace_path or (str(getattr(state, "active_workspace_path", "") or "") if state is not None else ""),
                trust_mode=str(getattr(state, "trust_mode", "full_auto") or "full_auto") if state is not None else "full_auto",
                provider_override=provider_override,
                model_override=model_override,
                effort_override=effort_override,
                stream_mode=bool(stream_mode),
                skills_summary=(
                    getattr(getattr(state, "skill_manager", None), "build_prompt_summary", lambda: "")()
                    if state is not None
                    else ""
                ),
                context_refs=tuple(str(r) for r in context_refs if str(r).strip()),
                cancel_event=cancel_event,
            )

            eff_effort_override: str | None = effort_override or None
            if eff_effort_override is None and state is not None and getattr(state.work_assessment, "label", "") == "stuck":
                win_proc_low = (cur_win.process if cur_win is not None else "").strip().lower()
                text_low = clean_text.lower()
                is_coding_context = (
                    mode == "tutor"
                    or any(hint in win_proc_low for hint in _CODING_PROCESS_HINTS)
                    or any(tok in text_low for tok in _CODING_TEXT_KEYWORDS)
                )
                if is_coding_context:
                    eff_effort_override = getattr(brain.config, "debug_reasoning_effort", "medium")

            turn_flags: dict[str, Any] = {
                "streamed": bool(stream_mode),
                "voice_reply": bool(voice_reply),
                "spoken_via_stream": False,
            }

            ve_turn = getattr(state, "voice_engine", None) if state is not None else None
            p_turn = getattr(state, "persona_settings", None) if state is not None else None
            want_stream_tts = bool(
                stream_mode
                and ve_turn is not None
                and (
                    voice_reply
                    or bool(getattr(ve_turn, "live_mode", False))
                    or (p_turn is not None and bool(getattr(p_turn, "voice_enabled", False)))
                )
            )
            speech_buf = None
            if want_stream_tts:
                from core.voice import SpeechStreamBuffer

                if hasattr(ve_turn, "set_enabled") and not bool(getattr(ve_turn, "enabled", False)):
                    ve_turn.set_enabled(True)
                p_name = str(getattr(state, "personality", "normal") or "normal") if state is not None else "normal"
                r_delta = int(getattr(p_turn, "voice_rate", 0) or 0) if p_turn is not None else 0
                pt_delta = int(getattr(p_turn, "voice_pitch", 0) or 0) if p_turn is not None else 0

                def _emit_sentence(sent: str) -> None:
                    turn_flags["spoken_via_stream"] = True
                    ve_turn.speak_async(sent, personality=p_name, rate_delta=r_delta, pitch_delta=pt_delta)

                speech_buf = SpeechStreamBuffer(on_sentence=_emit_sentence)

            stream_shade_meta: dict[str, Any] | None = None

            def _on_stream_delta(delta: str) -> None:
                if not delta or self._ctx is None or gen != self._generations.get(thread_id, 0):
                    return
                if not stream_started[0]:
                    stream_started[0] = True
                    self._active_stream_ids[thread_id] = stream_id
                    s_payload: dict[str, Any] = {"stream_id": stream_id, "thread_id": thread_id, "surface": eff_surface}
                    if stream_shade_meta:
                        s_payload["shade_meta"] = dict(stream_shade_meta)
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="chat.stream.start",
                            payload=s_payload,
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.delta",
                        payload={"stream_id": stream_id, "thread_id": thread_id, "delta": delta, "surface": eff_surface},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
                if speech_buf is not None:
                    speech_buf.feed(delta)

            def _on_stream_meta(meta: dict[str, Any]) -> None:
                if not meta or self._ctx is None or gen != self._generations.get(thread_id, 0):
                    return
                mood_val = str(meta.get("mood") or "").strip()
                if mood_val:
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="avatar.pose.set",
                            payload={"pose": mood_val, "reason": "stream_mood"},
                            source="brain_chat",
                        )
                    )

            def _on_stream_thinking(delta: str) -> None:
                if not delta or self._ctx is None or gen != self._generations.get(thread_id, 0):
                    return
                if not stream_started[0]:
                    stream_started[0] = True
                    self._active_stream_ids[thread_id] = stream_id
                    s_payload_t: dict[str, Any] = {"stream_id": stream_id, "thread_id": thread_id, "surface": eff_surface}
                    if stream_shade_meta:
                        s_payload_t["shade_meta"] = dict(stream_shade_meta)
                    self._ctx.bus.emit_nowait(
                        Event(
                            topic="chat.stream.start",
                            payload=s_payload_t,
                            source="brain_chat",
                            priority=Priority.HIGH,
                        )
                    )
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.thinking",
                        payload={"stream_id": stream_id, "thread_id": thread_id, "delta": delta, "surface": eff_surface},
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )

            tools_registry = getattr(ctx, "tools", None)
            user_twin_eng = getattr(state, "user_twin", None) if state is not None else None
            if user_twin_eng is not None and trusted_user_turn and hasattr(user_twin_eng, "observe_user_turn"):
                try:
                    await user_twin_eng.observe_user_turn(
                        clean_text,
                        thread_id=thread_id,
                        workspace_path=str(workspace_path or ""),
                    )
                except Exception:
                    pass
            shade_directive = None
            hp_engine = getattr(state, "heavenly_principles", None) if state is not None else None
            if hp_engine is not None and trusted_user_turn:
                try:
                    from core.shades import parse_shade_directive

                    shade_directive = parse_shade_directive(clean_text, context_refs=context_refs)
                except Exception:
                    shade_directive = None

            if shade_directive is not None and hp_engine is not None:
                from core.brain import BrainResponse as _BrainResp

                tctx_sh = self._build_tool_context(ctx, thread_id=thread_id, workspace_path=workspace_path)
                d_mode = str(shade_directive.get("mode") or "solo")
                d_ids = list(shade_directive.get("shade_ids") or [])
                d_task = str(shade_directive.get("task") or clean_text)
                if d_mode == "sovereign_solo":
                    stream_shade_meta = hp_engine.build_shade_meta("heavenly_principles", tier="deep", mode="sovereign_solo")
                    stream_shade_meta["stance"] = "sovereign"
                    sh_res = await hp_engine.invoke_sovereign(
                        d_task,
                        brain=brain,
                        registry=tools_registry,
                        tool_ctx=tctx_sh,
                        context=brain_ctx,
                        on_text_delta=_on_stream_delta if stream_mode else None,
                        on_reasoning_delta=_on_stream_thinking if stream_mode else None,
                        on_tool_start=(
                            (lambda tname: self._emit_chat_status("thinking", f"Running {tname}...", thread_id=thread_id))
                            if (eff_surface == "chat_window" or is_user_reply)
                            else None
                        ),
                    )
                elif d_mode == "council":
                    stream_shade_meta = hp_engine.build_shade_meta(
                        "heavenly_principles",
                        tier="deep",
                        mode="council",
                        participating_shades=d_ids or None,
                    )
                    stream_shade_meta["stance"] = "sovereign"
                    sh_res = await hp_engine.convene_council_of_shades(
                        d_task,
                        shade_ids=d_ids or None,
                        brain=brain,
                        registry=tools_registry,
                        tool_ctx=tctx_sh,
                        context=brain_ctx,
                        conclave_mgr=getattr(state, "shade_conclave", None),
                        on_text_delta=_on_stream_delta if stream_mode else None,
                        on_reasoning_delta=_on_stream_thinking if stream_mode else None,
                    )
                elif d_mode == "solo" and d_ids:
                    stream_shade_meta = hp_engine.build_shade_meta(d_ids[0], mode="solo")
                    sh_res = await hp_engine.invoke_shade(
                        d_ids[0],
                        d_task,
                        brain=brain,
                        registry=tools_registry,
                        tool_ctx=tctx_sh,
                        context=brain_ctx,
                        allow_exiled_dialogue=True,
                        on_text_delta=_on_stream_delta if stream_mode else None,
                        on_reasoning_delta=_on_stream_thinking if stream_mode else None,
                        on_tool_start=(
                            (lambda tname: self._emit_chat_status("thinking", f"Running {tname}...", thread_id=thread_id))
                            if (eff_surface == "chat_window" or is_user_reply)
                            else None
                        ),
                    )
                elif d_mode == "multi_shade" and d_ids:
                    stream_shade_meta = hp_engine.build_shade_meta(
                        "heavenly_principles", tier="deep", mode="multi_shade", participating_shades=d_ids
                    )
                    sh_res = await hp_engine.issue_targeted_decree(
                        d_ids,
                        d_task,
                        brain=brain,
                        registry=tools_registry,
                        tool_ctx=tctx_sh,
                        context=brain_ctx,
                        on_text_delta=_on_stream_delta if stream_mode else None,
                    )
                else:
                    stream_shade_meta = hp_engine.build_shade_meta("heavenly_principles", tier="deep", mode="decree")
                    sh_res = await hp_engine.issue_sovereign_decree(
                        d_task,
                        brain=brain,
                        registry=tools_registry,
                        tool_ctx=tctx_sh,
                        context=brain_ctx,
                        on_text_delta=_on_stream_delta if stream_mode else None,
                    )
                resp = _BrainResp(
                    mood="copilot",
                    delay_seconds=0.0,
                    bubble=str(sh_res.get("reply") or ""),
                    follow_up_mode="none",
                    provider=str(sh_res.get("provider") or "heavenly_principles"),
                    model=str(sh_res.get("model") or sh_res.get("tier") or "decree"),
                    pending_approval=sh_res.get("pending_approval"),
                    tool_calls_executed=int(sh_res.get("tool_calls") or 0),
                    tool_traces=tuple(sh_res.get("tool_traces") or ()),
                    cancelled=bool(sh_res.get("cancelled", False)),
                    shade_meta=sh_res.get("shade_meta") or stream_shade_meta,
                )
            elif tools_registry is not None and hasattr(brain, "respond_with_tools"):
                from core.cognition.agy_chat_bridge import (
                    classify_hybrid_engine_route,
                    get_last_assistant_turn_meta,
                    is_agy_chat_available,
                    run_agy_chat_turn,
                )
                from core.cognition.turn_change_ledger import (
                    build_turn_changes_trace,
                    capture_workspace_pre_snapshot,
                    finalize_turn_changes,
                )

                tctx = self._build_tool_context(ctx, thread_id=thread_id, workspace_path=workspace_path)
                eff_ws_turn = str(workspace_path or (getattr(state, "active_workspace_path", "") if state is not None else "") or "").strip()
                eff_trust_turn = str(getattr(state, "trust_mode", "full_auto") or "full_auto") if state is not None else "full_auto"
                pre_ws_snap = (
                    await asyncio.to_thread(capture_workspace_pre_snapshot, eff_ws_turn)
                    if (trusted_user_turn and eff_ws_turn)
                    else None
                )

                resp = None
                if trusted_user_turn and eff_surface == "chat_window":
                    last_prov, last_asst_txt = get_last_assistant_turn_meta(ctx.memory, thread_id)
                    route_dec = classify_hybrid_engine_route(
                        clean_text,
                        workspace_path=eff_ws_turn,
                        provider_override=provider_override,
                        model_override=model_override,
                        shade_directive=shade_directive,
                        has_vision_or_attachments=bool(image_b64 or attachments),
                        last_turn_provider=last_prov,
                        last_assistant_text=last_asst_txt,
                        agy_available=is_agy_chat_available(),
                    )
                    if route_dec["engine"] == "agy":
                        def _emit_agy_trace(tr: dict[str, Any]) -> None:
                            if self._ctx is not None:
                                self._ctx.bus.emit_nowait(
                                    Event(
                                        topic="chat.tool.trace",
                                        payload={"thread_id": thread_id, "stream_id": stream_id, "trace": tr},
                                        source="brain_chat",
                                        priority=Priority.HIGH,
                                    )
                                )

                        resp = await run_agy_chat_turn(
                            clean_text,
                            thread_id=thread_id,
                            workspace_path=eff_ws_turn,
                            memory=ctx.memory,
                            trust_mode=eff_trust_turn,
                            model=route_dec["model"],
                            effort_override=eff_effort_override or "",
                            cancel_event=cancel_event,
                            on_text_delta=_on_stream_delta if stream_mode else None,
                            on_reasoning_delta=_on_stream_thinking if stream_mode else None,
                            on_tool_trace=_emit_agy_trace,
                            on_status=(lambda s_txt: self._emit_chat_status("thinking", s_txt, thread_id=thread_id)),
                        )

                if resp is None:
                    rwt_kw: dict[str, Any] = {
                        "context": brain_ctx,
                        "registry": tools_registry,
                        "tool_ctx": tctx,
                        "mode": mode,
                        "image_b64": image_b64,
                        "allow_tools": trusted_user_turn,
                        "is_user_reply": is_user_reply,
                        "effort_override": eff_effort_override,
                        "on_tool_start": (
                            (lambda tname: self._emit_chat_status("thinking", f"Running {tname}...", thread_id=thread_id))
                            if (eff_surface == "chat_window" or is_user_reply)
                            else None
                        ),
                        "on_text_delta": _on_stream_delta if stream_mode else None,
                        "on_meta": _on_stream_meta if stream_mode else None,
                    }
                    if stream_mode:
                        try:
                            if "on_reasoning_delta" in inspect.signature(brain.respond_with_tools).parameters:
                                rwt_kw["on_reasoning_delta"] = _on_stream_thinking
                        except (TypeError, ValueError):
                            pass
                    resp = await brain.respond_with_tools(clean_text, **rwt_kw)

                if pre_ws_snap is not None and not bool(getattr(resp, "cancelled", False)):
                    tc_summary = await asyncio.to_thread(
                        finalize_turn_changes,
                        pre_ws_snap,
                        thread_id=thread_id,
                        turn_id=stream_id,
                        snapshot_root=Path(__file__).resolve().parents[2] / "data" / "turn_snapshots",
                    )
                    if tc_summary is not None:
                        tc_trace = build_turn_changes_trace(tc_summary)
                        resp = replace(resp, tool_traces=(*tuple(getattr(resp, "tool_traces", ()) or ()), tc_trace))
                        if self._ctx is not None:
                            self._ctx.bus.emit_nowait(
                                Event(
                                    topic="chat.tool.trace",
                                    payload={"thread_id": thread_id, "stream_id": stream_id, "trace": tc_trace},
                                    source="brain_chat",
                                    priority=Priority.HIGH,
                                )
                            )
            else:
                resp = await brain.respond(
                    clean_text,
                    context=brain_ctx,
                    mode=mode,
                    image_b64=image_b64,
                    is_user_reply=is_user_reply,
                    effort_override=eff_effort_override,
                )

            if speech_buf is not None:
                speech_buf.flush()
            was_cancelled = bool(getattr(resp, "cancelled", False)) or (cancel_event is not None and cancel_event.is_set())
            if stream_started[0] and self._ctx is not None and self._consume_active_stream_id(thread_id, stream_id) is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.end",
                        payload={
                            "stream_id": stream_id,
                            "thread_id": thread_id,
                            "surface": eff_surface,
                            "text": "" if was_cancelled else str(resp.bubble or ""),
                            "mood": str(resp.mood or "chill"),
                            "provider": str(resp.provider or ""),
                            "model": str(resp.model or ""),
                            "subvocal": str(resp.subvocal or ""),
                            "cancelled": was_cancelled,
                            **({"shade_meta": dict(resp.shade_meta)} if isinstance(getattr(resp, "shade_meta", None), Mapping) and getattr(resp, "shade_meta", None) else ({"shade_meta": dict(stream_shade_meta)} if stream_shade_meta else {})),
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            if was_cancelled:
                return

            if gen != self._generations.get(thread_id, 0) or self._ctx is None:
                return

            hop1_tainted = False
            if getattr(resp, "lookup", None) is not None:
                if not trusted_user_turn:
                    logger.warning(
                        "Blocked lookup from non-user/untrusted origin (provenance=%s)",
                        provenance,
                    )
                    if not str(resp.bubble).strip():
                        return
                else:
                    can_hop = brain.consume_lookup_hop() if hasattr(brain, "consume_lookup_hop") else True
                    if not can_hop:
                        if not str(resp.bubble).strip():
                            resp = BrainResponse(
                                mood="grounded" if snark_locked else "chill",
                                delay_seconds=0.2,
                                bubble="Hit my daily self-lookup cap—check the Memory Viewer or ask again tomorrow.",
                                follow_up_mode="none",
                                provider="local_fallback",
                                model="local_fallback",
                            )
                    else:
                        state_mid = self._state()
                        lookup_type = str(resp.lookup.get("type", "")).strip().lower()
                        lookup_lines: tuple[str, ...] | None = None
                        peek_b64: str | None = None
                        captured: Any = None
                        if lookup_type == "screen_peek":
                            cur_win_mid = state_mid.current_window if state_mid is not None else cur_win
                            mid_privacy = bool(brain.privacy_mode) or (
                                bool(getattr(state_mid, "privacy_mode", False)) if state_mid is not None else False
                            )
                            block_reason: str | None = None
                            if not self._is_screen_peek_enabled(state_mid):
                                block_reason = "screen peek disabled"
                            elif mid_privacy:
                                block_reason = "privacy mode is on"

                            if block_reason is not None:
                                lookup_lines = (f"[SCREEN PEEK BLOCKED: {block_reason}]",)
                            else:
                                peek_pose = "grounded" if snark_locked else "copilot"
                                if state_mid is None or not state_mid.fullscreen_active or eff_surface == "chat_window":
                                    ctx.bus.emit_nowait(
                                        Event(
                                            topic="avatar.pose.set",
                                            payload={"pose": peek_pose, "reason": "screen_peek"},
                                            source="brain_chat",
                                            priority=Priority.HIGH,
                                        )
                                    )
                                if eff_surface == "chat_window" or is_user_reply:
                                    self._emit_chat_status("thinking", "Peeking at screen...", thread_id=thread_id)
                                try:
                                    captured = await asyncio.to_thread(
                                        capture_screen_on_demand,
                                        target_hwnd=cur_win_mid.hwnd if cur_win_mid is not None else None,
                                        target_title=cur_win_mid.title if cur_win_mid is not None else "",
                                        max_dimension=max(2048, int(getattr(brain.config, "vision_max_dimension", 2048))),
                                        quality=max(85, int(getattr(brain.config, "vision_jpeg_quality", 85))),
                                        max_bytes=max(1_200_000, int(getattr(brain.config, "vision_max_bytes", 1_200_000))),
                                    )
                                    peek_b64 = captured.b64_jpeg
                                except Exception:
                                    logger.warning("Assistant screen_peek capture failed", exc_info=True)
                                    lookup_lines = ("[SCREEN PEEK BLOCKED: capture unavailable]",)
                                    peek_b64 = None
                        else:
                            lookup_lines = await self._execute_readonly_lookup(
                                ctx=ctx,
                                state=state_mid,
                                lookup=resp.lookup,
                            )

                        if gen != self._generations.get(thread_id, 0) or self._ctx is None:
                            peek_b64 = None
                            captured = None
                            return
                        hop1_ctx = _make_brain_context(
                            local_time_str=brain_ctx.local_time_str,
                            active_window_process=brain_ctx.active_window_process,
                            active_window_title=brain_ctx.active_window_title,
                            contract_goal=brain_ctx.contract_goal,
                            snark_locked=brain_ctx.snark_locked,
                            frustration_active=brain_ctx.frustration_active,
                            auto_grounded=getattr(brain_ctx, "auto_grounded", False),
                            late_night=brain_ctx.late_night,
                            rolling_summary=brain_ctx.rolling_summary,
                            retrieved_memories=brain_ctx.retrieved_memories,
                            privacy_mode=brain_ctx.privacy_mode,
                            contract_keywords=brain_ctx.contract_keywords,
                            active_memory_inventory=brain_ctx.active_memory_inventory,
                            actions_allowed=brain_ctx.actions_allowed,
                            familiarity_summary=brain_ctx.familiarity_summary,
                            activity_log=brain_ctx.activity_log,
                            recent_self_log=brain_ctx.recent_self_log,
                            self_lookup_result=lookup_lines,
                            lookup_allowed=False,
                            screen_peek_allowed=False,
                            persistent_goals_prefs=brain_ctx.persistent_goals_prefs,
                            work_signal=brain_ctx.work_signal,
                            surface=brain_ctx.surface,
                            workspace_hint=brain_ctx.workspace_hint,
                            inner_life_summary=getattr(brain_ctx, "inner_life_summary", ""),
                            open_loops_lines=getattr(brain_ctx, "open_loops_lines", ()),
                            recent_diary_lines=getattr(brain_ctx, "recent_diary_lines", ()),
                            somatic_state=getattr(brain_ctx, "somatic_state", ""),
                            affect_modulation=getattr(brain_ctx, "affect_modulation", None),
                            personality=getattr(brain_ctx, "personality", "normal"),
                            personality_switched=False,
                            active_outfit=getattr(brain_ctx, "active_outfit", "casual"),
                            persona_settings=getattr(brain_ctx, "persona_settings", None),
                            attachments=getattr(brain_ctx, "attachments", ()),
                        )
                        try:
                            respond_kw: dict[str, Any] = {
                                "context": hop1_ctx,
                                "mode": mode,
                                "image_b64": peek_b64 if peek_b64 is not None else image_b64,
                            }
                            if hop1_tainted:
                                try:
                                    if "untrusted_vision" in inspect.signature(brain.respond).parameters:
                                        respond_kw["untrusted_vision"] = True
                                except (TypeError, ValueError):
                                    pass
                            resp = await brain.respond(clean_text, **respond_kw)
                        except Exception:
                            logger.warning("Hop-1 self-lookup follow-up failed", exc_info=True)
                            resp = BrainResponse(
                                mood="grounded" if snark_locked else "chill",
                                delay_seconds=0.2,
                                bubble=(
                                    "Couldn't check the screen right now—try again in a moment."
                                    if lookup_type == "screen_peek"
                                    else "Couldn't finish checking my logs right now—try again in a moment."
                                ),
                                follow_up_mode="none",
                                provider="local_fallback",
                                model="local_fallback",
                            )
                        finally:
                            peek_b64 = None
                            captured = None
                        if gen != self._generations.get(thread_id, 0) or self._ctx is None:
                            return
                        if not str(resp.bubble).strip():
                            resp = BrainResponse(
                                mood="grounded" if snark_locked else "chill",
                                delay_seconds=0.2,
                                bubble=(
                                    "Took a look, couldn't tell anything clear from the screen."
                                    if lookup_type == "screen_peek"
                                    else "Checked my logs, nothing clear matched that."
                                ),
                                follow_up_mode="none",
                                provider=resp.provider,
                                model=resp.model,
                            )

            await self._finalize_brain_response(
                gen=gen,
                ctx=ctx,
                brain=brain,
                resp=resp,
                clean_text=clean_text,
                mode=mode,
                needs_vision=needs_vision,
                provenance=provenance,
                allow_actions=allow_actions,
                trusted_user_turn=trusted_user_turn,
                is_mgmt_turn=is_mgmt_turn,
                is_activity_turn=is_activity_turn,
                eff_surface=eff_surface,
                force_tainted=hop1_tainted,
                affect_turn_meta=affect_turn_meta,
                thread_id=thread_id,
                stream_id=(stream_id if stream_started[0] else None),
                turn_flags=turn_flags,
            )
        except asyncio.CancelledError:
            if stream_started[0] and self._ctx is not None and self._consume_active_stream_id(thread_id, stream_id) is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="chat.stream.end",
                        payload={
                            "stream_id": stream_id,
                            "thread_id": thread_id,
                            "surface": eff_surface,
                            "text": "",
                            "cancelled": True,
                        },
                        source="brain_chat",
                        priority=Priority.HIGH,
                    )
                )
            raise
        except Exception:
            logger.exception("Unhandled error in brain_chat background turn")
        finally:
            if gen == self._generations.get(thread_id, 0):
                self._active_tasks.pop(thread_id, None)
                self._cancel_events.pop(thread_id, None)
                self._consume_active_stream_id(thread_id, stream_id)
                st_fin = self._state()
                if st_fin is not None and hasattr(st_fin, "active_chat_threads") and isinstance(st_fin.active_chat_threads, dict):
                    st_fin.active_chat_threads.pop(thread_id, None)
                if eff_surface == "chat_window" or is_user_reply:
                    self._emit_chat_status("idle", "", thread_id=thread_id)
