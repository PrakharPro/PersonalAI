from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import sqlite_vec

logger = logging.getLogger(__name__)

MEMORY_CATEGORIES: tuple[str, ...] = (
    "facts",
    "preferences",
    "goals",
    "projects",
    "entities",
    "decisions",
    "workflows",
    "habits",
    "running_jokes",
    "session_logs",
)
_DURABLE_CATEGORIES: frozenset[str] = frozenset(c for c in MEMORY_CATEGORIES if c != "session_logs")
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_TRACEBACK_LINE_RE = re.compile(
    r"^\s*(?:Traceback \(most recent call last\):|File \".+?\", line \d+|at \S+ \(.+?:\d+:\d+\))\s*$",
    flags=re.MULTILINE,
)
_TECH_TOKEN_RE = re.compile(r"[A-Za-z0-9_+#]+(?:[-./][A-Za-z0-9_+#]+)*")
_RETRIEVAL_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
        "can", "could", "did", "do", "does", "for", "from", "get", "got", "had",
        "has", "have", "he", "her", "here", "him", "his", "how", "i", "if", "in",
        "into", "is", "it", "its", "just", "know", "like", "me", "more", "my",
        "need", "no", "not", "now", "of", "on", "one", "or", "our", "out", "please",
        "remember", "say", "see", "she", "should", "so", "some", "tell", "than",
        "that", "the", "their", "them", "then", "there", "these", "they", "thing",
        "this", "those", "to", "too", "up", "us", "very", "want", "was", "we",
        "were", "what", "when", "where", "which", "who", "why", "will", "with",
        "would", "you", "your",
    }
)


def extract_retrieval_query(text: str, *, max_terms: int = 16) -> tuple[str, list[str]]:
    """Strip code fences, traceback noise, and stopwords while preserving technical identifiers."""
    raw = str(text or "")
    cleaned = _CODE_FENCE_RE.sub(" ", raw)
    cleaned = _TRACEBACK_LINE_RE.sub(" ", cleaned)
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TECH_TOKEN_RE.findall(cleaned):
        tok = match.strip("._-/")
        if len(tok) < 2 and tok.lower() not in ("c", "r", "go"):
            continue
        low = tok.casefold()
        if low in _RETRIEVAL_STOPWORDS or low in seen:
            continue
        # Drop pure numeric line-number noise longer than 5 digits
        if tok.isdigit() and len(tok) > 5:
            continue
        seen.add(low)
        tokens.append(tok)
        if len(tokens) >= max_terms:
            break
    if not tokens:
        # Fallback to plain word extraction so short single-word queries never disappear
        for tok in _WORD_RE.findall(raw):
            low = tok.casefold()
            if low and low not in seen:
                seen.add(low)
                tokens.append(tok)
                if len(tokens) >= max_terms:
                    break
    return " ".join(tokens), tokens


def _normalize_scope(scope: str | None) -> str:
    clean = str(scope or "global").strip()
    if not clean:
        return "global"
    if clean.lower() == "global":
        return "global"
    if clean.lower().startswith("workspace:"):
        ws_part = clean[len("workspace:"):].strip().replace("\\", "/").rstrip("/")
        return f"workspace:{ws_part.lower()}" if ws_part else "global"
    return clean.replace("\\", "/").rstrip("/").lower()


def _normalize_entity_tags(tags: Sequence[str] | str | None) -> tuple[str, ...]:
    if tags is None:
        return ()
    raw_items: Iterable[Any]
    if isinstance(tags, str):
        stripped = tags.strip()
        if not stripped:
            return ()
        try:
            parsed = json.loads(stripped)
            raw_items = parsed if isinstance(parsed, list) else stripped.split(",")
        except (json.JSONDecodeError, TypeError, ValueError):
            raw_items = stripped.split(",")
    elif isinstance(tags, Sequence) and not isinstance(tags, (bytes, bytearray)):
        raw_items = tags
    else:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        clean = " ".join(str(item or "").split()).strip()[:64]
        if clean and clean.casefold() not in seen:
            seen.add(clean.casefold())
            out.append(clean)
            if len(out) >= 20:
                break
    return tuple(out)
MEMORY_PROVENANCES: tuple[str, ...] = (
    "user_explicit",
    "system_observed",
    "assistant_inferred",
    "external_untrusted",
)
DEFAULT_UNTRUSTED_BLOCKED_CATEGORIES: tuple[str, ...] = (
    "preferences",
    "goals",
    "habits",
    "persona",
    "rules",
)
DEFAULT_MAX_VEC_DISTANCE: float = 0.88
FAMILIARITY_TIERS: tuple[str, ...] = ("new", "settled", "old_roommate")
COMPANION_STAT_KEYS: tuple[str, ...] = (
    "days_active",
    "sessions_completed",
    "distractions_caught",
    "late_nights_shared",
    "total_chats",
)
_HARD_PROTECTED_CATEGORIES: frozenset[str] = frozenset({"preferences", "goals", "habits"})
_VALID_FOCUS_STATUSES: frozenset[str] = frozenset({"completed", "cancelled"})
_SQLITE_VEC_MAX_K = 4096
_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)

ACTIVITY_ACTION_TYPES: tuple[str, ...] = (
    "memory_add",
    "memory_forget",
    "memory_clear_category",
    "memory_supersede",
    "memory_restore",
    "contract_set",
    "contract_complete",
    "contract_cancel",
    "contract_auto_set",
    "contract_auto_dismissed",
    "tutor_help",
    "vision_help",
    "quiz_asked",
    "snark_lock",
    "privacy_mode",
    "autonomous_quip",
    "work_state_calibrated",
    "tool_call",
    "tool_denied",
    "background_job_completed",
    "rsi_proposed",
    "rsi_ready_to_merge",
    "rsi_diff_reviewed",
    "rsi_build_failed",
    "rsi_merged",
    "rsi_rejected",
    "rsi_rollback",
)
ACTIVITY_TRIGGER_SOURCES: tuple[str, ...] = (
    "user_chat",
    "study_copilot",
    "proactive_rule",
    "system",
    "worker",
    "rsi",
)
VALID_RSI_TRIGGER_SOURCES: tuple[str, ...] = ("self_diagnosis", "user_request")
VALID_RSI_STATUSES: tuple[str, ...] = (
    "queued",
    "diagnosing",
    "planning",
    "building",
    "verifying",
    "queued_for_merge",
    "merging",
    "ready_to_merge",
    "merged",
    "rejected",
    "failed",
    "rolled_back",
    "cancelled",
)
VALID_RSI_CAMPAIGN_STATUSES: tuple[str, ...] = (
    "scouting",
    "running",
    "merging",
    "completed",
    "partial",
    "failed",
    "cancelled",
)
VALID_RSI_BACKLOG_STATUSES: tuple[str, ...] = (
    "open",
    "in_progress",
    "blocked",
    "resolved",
    "dismissed",
)
_RSI_UNSET: Any = object()
_RSI_QUOTA_ELIGIBLE_SQL: str = (
    "NOT ("
    "status IN ('failed', 'cancelled') "
    "AND (agy_conversation_id IS NULL OR TRIM(agy_conversation_id) = '') "
    "AND (worktree_path IS NULL OR TRIM(worktree_path) = '') "
    "AND (transcript_json IS NULL OR TRIM(transcript_json) IN ('', '[]'))"
    ")"
)
VALID_PROJECT_ORIGINS: tuple[str, ...] = ("created", "adopted")
VALID_PROJECT_MODES: tuple[str, ...] = ("plan", "accept-edits", "auto")
VALID_PROJECT_RUN_STATUSES: tuple[str, ...] = (
    "queued",
    "starting",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "quota_exhausted",
    "interrupted",
)
VALID_PROJECT_STATUSES: tuple[str, ...] = ("active", "archived", "missing")
VALID_PROJECT_TRANSPORTS: tuple[str, ...] = ("stream", "acp")
VALID_PROJECT_TRIGGER_SOURCES: tuple[str, ...] = ("user_chat", "system")
_PROJECT_UNSET: Any = object()
DEFAULT_ACTIVITY_LOG_MAX_ROWS: int = 500
DEFAULT_CHAT_HISTORY_MAX_ROWS: int = 200
VALID_CHAT_ROLES: tuple[str, ...] = ("user", "assistant", "system")
DEFAULT_CHAT_TURNS_MAX_ROWS: int = 120
VALID_CHAT_TURN_ROLES: tuple[str, ...] = ("user", "assistant")
VALID_JOB_TYPES: tuple[str, ...] = (
    "repo_diff_audit",
    "study_notes_quiz",
    "episodic_digest",
    "custom_research_brief",
    "agent_task",
)
VALID_JOB_PRIORITIES: tuple[str, ...] = ("now", "offpeak")
VALID_JOB_STATUSES: tuple[str, ...] = ("queued", "running", "completed", "failed", "cancelled")
VALID_CHAT_TURN_TRUSTS: tuple[str, ...] = (
    "user_explicit",
    "assistant_inferred",
    "tainted_assistant",
    "external_untrusted",
)
VALID_ACTIVITY_TRUSTS: tuple[str, ...] = (
    "user_explicit",
    "system_observed",
    "assistant_inferred",
    "external_untrusted",
)
VALID_FOCUS_TRUSTS: tuple[str, ...] = (
    "user_explicit",
    "system_observed",
    "assistant_inferred",
)
VALID_OPEN_LOOP_SOURCE_TYPES: tuple[str, ...] = (
    "user_chat",
    "focus_session",
    "tutor_help",
    "diary",
    "curiosity",
    "affective_residue",
)
VALID_OPEN_LOOP_TRUSTS: tuple[str, ...] = (
    "user_explicit",
    "system_observed",
    "assistant_inferred",
)
VALID_OPEN_LOOP_STATUSES: tuple[str, ...] = (
    "open",
    "surfaced",
    "resolved",
    "expired",
    "dismissed",
)
VALID_APP_USAGE_BUCKETS: tuple[str, ...] = (
    "work",
    "reference",
    "distraction",
    "media",
    "other",
)
_INNER_LIFE_AXIS_DEFAULTS: dict[str, float] = {
    "energy": 0.72,
    "curiosity": 0.45,
    "warmth": 0.50,
    "focus_sync": 0.35,
    "restlessness": 0.20,
}
_V2_BASE_PROPS: tuple[str, ...] = ("coffee", "notebook", "zzz")
_V2_SETTLED_PROPS: tuple[str, ...] = ("coffee", "notebook", "zzz", "headphones", "rsi_wrench")
RUNTIME_STATE_META_KEY: str = "runtime_state_v1"
_ACTIVITY_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_LOG_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LOG_DATA_URI_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+", flags=re.IGNORECASE)
_LOG_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{64,}={0,2}")
_JOB_LEADING_FENCE_RE = re.compile(r"^\s*```(?:[A-Za-z0-9_-]+)?[ \t]*(?:\r?\n)?", flags=re.IGNORECASE)
_JOB_BUBBLE_KEY_RE = re.compile(r'"(bubble|text|response|markdown|result|summary)"\s*:\s*"')
_JOB_JSON_ESC_MAP: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _to_utc_datetime(
    value: float | int | datetime | str | None,
    clock: Callable[[], float],
) -> datetime:
    if value is None:
        return datetime.fromtimestamp(float(clock()), tz=timezone.utc)
    if isinstance(value, bool):
        raise ValueError(f"Invalid timestamp value: {value!r}")
    if isinstance(value, (int, float)):
        val = float(value)
        if not math.isfinite(val):
            raise ValueError(f"Timestamp must be finite, got {value!r}")
        return datetime.fromtimestamp(val, tz=timezone.utc)
    if isinstance(value, datetime):
        return datetime.fromtimestamp(value.timestamp(), tz=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Timestamp string must not be empty.")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise ValueError(f"Unsupported timestamp value: {value!r}")


def _to_unix_ts(value: Any, clock: Callable[[], float]) -> float:
    if value is None:
        return float(clock())
    if isinstance(value, bool):
        raise ValueError(f"Invalid timestamp value: {value!r}")
    if isinstance(value, (int, float)):
        val = float(value)
        if not math.isfinite(val):
            raise ValueError(f"Timestamp must be finite, got {value!r}")
        return val
    return _to_utc_datetime(value, clock).timestamp()


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _normalize_iso_ts(raw_val: Any, clock: Callable[[], float]) -> str:
    if raw_val is None:
        return _format_utc_iso(_to_utc_datetime(None, clock))
    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        return _format_utc_iso(_to_utc_datetime(float(raw_val), clock))
    text = str(raw_val).strip()
    if not text:
        return _format_utc_iso(_to_utc_datetime(None, clock))
    try:
        numeric = float(text)
        if math.isfinite(numeric):
            return _format_utc_iso(_to_utc_datetime(numeric, clock))
    except (TypeError, ValueError):
        pass
    try:
        return _format_utc_iso(_to_utc_datetime(text, clock))
    except (TypeError, ValueError):
        return text


def _sanitize_thread_attachments(attachments: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if not attachments:
        return []
    out: list[dict[str, Any]] = []
    allowed_keys = ("id", "name", "kind", "mime", "size", "path", "url", "preview_url", "source")
    for item in attachments:
        if not isinstance(item, Mapping):
            continue
        clean: dict[str, Any] = {}
        for k in allowed_keys:
            if k in item and item[k] is not None:
                clean[k] = item[k]
        if clean:
            out.append(clean)
    return out


def _sanitize_thread_tool_traces(tool_traces: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if not tool_traces:
        return []
    out: list[dict[str, Any]] = []
    for item in tool_traces:
        if not isinstance(item, Mapping):
            continue
        raw_dur = item.get("duration_ms", 0)
        try:
            dur = max(0, int(raw_dur or 0))
        except (TypeError, ValueError):
            dur = 0
        out.append(
            {
                "trace_id": str(item.get("trace_id") or ""),
                "tool_name": str(item.get("tool_name") or ""),
                "status": str(item.get("status") or ""),
                "args_preview": str(item.get("args_preview") or ""),
                "summary": str(item.get("summary") or ""),
                "output_preview": str(item.get("output_preview") or "")[:2000],
                "duration_ms": dur,
            }
        )
    return out


def _salvage_job_markdown_and_summary(raw_text: str) -> tuple[str, str] | None:
    """Extract clean markdown and <=160 char summary from a legacy JSON-wrapped job row."""
    raw = str(raw_text or "").strip()
    if not raw:
        return None
    extracted = ""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        parsed = None

    if isinstance(parsed, Mapping):
        for key in ("bubble", "text", "response", "markdown", "result", "summary"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                extracted = val.strip()
                break
    else:
        text = raw
        if text.startswith("```"):
            text = _JOB_LEADING_FENCE_RE.sub("", text, count=1).strip()
        match = _JOB_BUBBLE_KEY_RE.search(text)
        if match is not None:
            idx = match.end()
            chars: list[str] = []
            n = len(text)
            while idx < n:
                ch = text[idx]
                if ch == '"':
                    break
                if ch == "\\":
                    idx += 1
                    if idx >= n:
                        break
                    esc = text[idx]
                    if esc in _JOB_JSON_ESC_MAP:
                        chars.append(_JOB_JSON_ESC_MAP[esc])
                        idx += 1
                        continue
                    if esc == "u":
                        hex_part = text[idx + 1 : idx + 5]
                        if len(hex_part) == 4 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                            chars.append(chr(int(hex_part, 16)))
                            idx += 5
                            continue
                        break
                    chars.append(esc)
                    idx += 1
                    continue
                chars.append(ch)
                idx += 1
            extracted = "".join(chars).strip()

    if not extracted or extracted in ("{", "}", "{}", "[", "]", "[]"):
        return None

    summary_line = ""
    for raw_ln in extracted.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        bare = ln.lstrip("#*` ").strip()
        if not bare or bare in ("{", "}", "{}", "[", "]", "[]", "```", "```json", "---", "==="):
            continue
        summary_line = bare
        break
    if not summary_line:
        return None
    summary = _normalize_activity_summary(summary_line, max_len=160)
    if not summary or summary in ("{", "}", "{}"):
        return None
    return extracted, summary


def _normalize_activity_summary(summary: str, *, max_len: int = 240) -> str:
    cleaned = " ".join(_ACTIVITY_CTRL_RE.sub(" ", str(summary or "")).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _normalize_target_ids(target_ids: Sequence[int] | Iterable[int] | None) -> list[int] | None:
    if target_ids is None:
        return None
    if isinstance(target_ids, (str, bytes, Mapping)):
        raise ValueError(f"target_ids must be a sequence of positive integers, got {target_ids!r}")
    seen: set[int] = set()
    normalized: list[int] = []
    for raw_id in target_ids:
        if isinstance(raw_id, bool):
            raise ValueError(f"target_ids must contain positive integers, got {raw_id!r}")
        try:
            int_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"target_ids must contain positive integers, got {raw_id!r}") from exc
        if int_id <= 0:
            raise ValueError(f"target_ids must contain positive integers, got {raw_id!r}")
        if int_id not in seen:
            seen.add(int_id)
            normalized.append(int_id)
    return normalized or None


def _row_to_activity_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_targets = row["target_ids"]
    parsed_ids: list[int] = []
    if raw_targets:
        try:
            loaded = json.loads(str(raw_targets))
            if isinstance(loaded, list):
                parsed_ids = [
                    int(item)
                    for item in loaded
                    if not isinstance(item, bool) and int(item) > 0
                ]
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed_ids = []
    keys = row.keys()
    source_trust = (
        str(row["source_trust"])
        if "source_trust" in keys and row["source_trust"] is not None
        else "system_observed"
    )
    return {
        "id": int(row["id"]),
        "created_at": str(row["created_at"]),
        "action_type": str(row["action_type"]),
        "summary": str(row["summary"]),
        "target_ids": parsed_ids,
        "trigger_source": str(row["trigger_source"]),
        "source_trust": source_trust,
    }


def _sanitize_log_line(value: Any, *, max_len: int = 160) -> str:
    raw = str(value or "")
    raw = _LOG_DATA_URI_RE.sub("[image]", raw)
    raw = _LOG_BASE64_RE.sub("[omitted]", raw)
    raw = _LOG_HTML_TAG_RE.sub(" ", raw)
    cleaned = " ".join(_ACTIVITY_CTRL_RE.sub(" ", raw).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _format_local_hhmm(raw_ts: Any) -> str:
    text = str(raw_ts or "").strip()
    if not text:
        return "unknown"
    try:
        iso_norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text


def format_activity_micro_entry(entry: Mapping[str, Any], *, max_summary_len: int = 160) -> str:
    """Format an activity log row into compact `timestamp | action_type | summary | ids` form."""
    ts_str = _format_local_hhmm(entry.get("created_at", ""))
    act = str(entry.get("action_type", "")).strip() or "unknown"
    summary = _sanitize_log_line(entry.get("summary", ""), max_len=max_summary_len) or "(empty)"
    raw_ids = entry.get("target_ids")
    ids = (
        [int(x) for x in raw_ids if not isinstance(x, bool) and int(x) > 0]
        if isinstance(raw_ids, list)
        else []
    )
    return f"{ts_str} | {act} | {summary} | ids={ids}"


def fetch_unprompted_self_log(
    memory: Any,
    *,
    hours: float = 48.0,
    activity_limit: int = 10,
    session_limit: int = 5,
    now: float | None = None,
) -> tuple[str, ...]:
    """Read-only helper returning recent activity log rows and focus sessions within `hours`."""
    if memory is None:
        return ()
    eff_hours = max(1.0, float(hours))
    if now is None:
        mem_clock = getattr(memory, "_clock", None)
        eff_now = float(mem_clock()) if callable(mem_clock) else float(time.time())
    else:
        eff_now = float(now)
    cutoff = eff_now - eff_hours * 3600.0
    lines: list[str] = []

    if hasattr(memory, "get_activity_log"):
        try:
            rows = memory.get_activity_log(
                since_hours=eff_hours,
                limit=max(0, int(activity_limit)),
                now=eff_now,
            )
            for row in rows:
                line = f"activity: {format_activity_micro_entry(row, max_summary_len=140)}"
                lines.append(_sanitize_log_line(line, max_len=220))
        except Exception:
            logger.debug("Failed reading activity log for unprompted self-log", exc_info=True)

    if hasattr(memory, "list_focus_sessions"):
        try:
            days_arg = max(1, int(math.ceil(eff_hours / 24.0)))
            sessions = memory.list_focus_sessions(
                days=days_arg,
                limit=max(0, int(session_limit)),
                now=eff_now,
            )
            for sess in sessions:
                ref_ts = float(sess.ended_at if sess.ended_at is not None else sess.started_at)
                if ref_ts < cutoff:
                    continue
                ts_str = datetime.fromtimestamp(ref_ts).strftime("%Y-%m-%d %H:%M")
                end_ts = float(sess.ended_at if sess.ended_at is not None else eff_now)
                mins = max(0.0, (end_ts - float(sess.started_at)) / 60.0)
                goal = _sanitize_log_line(sess.goal, max_len=80) or "Focus Session"
                line = (
                    f"focus_session: {ts_str} | {sess.status} | {goal} "
                    f"({mins:.0f}m, {int(sess.distraction_count)} distractions)"
                )
                lines.append(_sanitize_log_line(line, max_len=220))
        except Exception:
            logger.debug("Failed reading focus sessions for unprompted self-log", exc_info=True)

    return tuple(lines)


def compute_familiarity_tier(days_active: int) -> str:
    """Compute familiarity tier from cumulative active days (never resets on missed days)."""
    days = max(0, int(days_active))
    if days < 7:
        return "new"
    if days < 30:
        return "settled"
    return "old_roommate"


def compute_v2_familiarity_tier(summary: Mapping[str, Any]) -> str:
    """Compute multi-factor v2 familiarity tier from qualified engagement metrics."""
    qualified_days = max(0, int(summary.get("qualified_days", 0) or 0))
    total_meaningful_chats = max(0, int(summary.get("total_meaningful_chats", 0) or 0))
    sessions_completed = max(0, int(summary.get("sessions_completed", 0) or 0))
    total_focus_minutes = max(0.0, float(summary.get("total_focus_minutes", 0.0) or 0.0))
    diary_entries = max(0, int(summary.get("diary_entries", 0) or 0))

    if (
        qualified_days >= 28
        and total_meaningful_chats >= 100
        and (sessions_completed >= 10 or total_focus_minutes >= 600.0)
        and diary_entries >= 5
    ):
        return "old_roommate"
    if (
        qualified_days >= 7
        and total_meaningful_chats >= 25
        and (sessions_completed >= 3 or total_focus_minutes >= 120.0)
    ):
        return "settled"
    return "new"


def _serialize_metadata(metadata: Mapping[str, Any] | str | None) -> str:
    if metadata is None:
        return "{}"
    if isinstance(metadata, Mapping):
        return json.dumps(dict(metadata), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    stripped = str(metadata).strip()
    if not stripped:
        return "{}"
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, Mapping):
            return json.dumps(dict(parsed), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return json.dumps({"raw": stripped}, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _validate_max_vec_distance(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"max_vec_distance must be a finite float in [0.0, 2.0], got {value!r}")
    val = float(value)
    if not math.isfinite(val) or not (0.0 <= val <= 2.0):
        raise ValueError(f"max_vec_distance must be a finite float in [0.0, 2.0], got {value!r}")
    return val


class ProvenanceError(ValueError):
    """Raised when an untrusted provenance attempts to write into a protected category."""


@dataclass(frozen=True, slots=True)
class MemoryRecord:
    id: int
    category: str
    content: str
    provenance: str
    importance: int
    created_at: float
    last_accessed_at: float
    valid_from: float
    valid_to: float | None
    superseded_by: int | None
    is_deleted: bool
    pending_followup: int = 0
    metadata: str = "{}"
    valence: float = 0.0
    arousal: float = 0.35
    cortisol_stamp: float = 0.20
    attachment_salience: float = 0.0
    unresolved_tension: float = 0.0
    pinned: bool = False
    scope: str = "global"
    entity_tags: tuple[str, ...] = ()
    updated_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        try:
            meta_dict = json.loads(self.metadata) if self.metadata else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            meta_dict = {}
        return {
            "id": self.id,
            "category": self.category,
            "content": self.content,
            "provenance": self.provenance,
            "importance": self.importance,
            "pinned": bool(self.pinned),
            "scope": self.scope,
            "entity_tags": list(self.entity_tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at if self.updated_at is not None else self.created_at,
            "last_accessed_at": self.last_accessed_at,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "superseded_by": self.superseded_by,
            "is_deleted": bool(self.is_deleted),
            "pending_followup": int(self.pending_followup),
            "metadata": meta_dict if isinstance(meta_dict, dict) else {},
        }


@dataclass(frozen=True, slots=True)
class CompanionStats:
    """Cumulative non-punitive familiarity counters persisted in memory_meta."""

    days_active: int = 0
    sessions_completed: int = 0
    distractions_caught: int = 0
    late_nights_shared: int = 0
    total_chats: int = 0

    @property
    def familiarity_tier(self) -> str:
        return compute_familiarity_tier(self.days_active)

    def to_context_line(self) -> str:
        return format_familiarity_context(self)


def format_familiarity_context(
    stats: CompanionStats,
    *,
    v2_summary: Mapping[str, Any] | None = None,
) -> str:
    """Format a compact single-line familiarity cue with zero streak/guilt framing."""
    tier = stats.familiarity_tier
    if tier == "new":
        tone_cue = "polite_dry_understated"
    elif tier == "settled":
        tone_cue = "familiar_dry_rapport"
    else:
        tone_cue = "comfortable_shared_history_banter"
    if v2_summary is None:
        return (
            f"tier={tier} (days_active={stats.days_active}, "
            f"sessions_completed={stats.sessions_completed}, "
            f"distractions_caught={stats.distractions_caught}, "
            f"late_nights_shared={stats.late_nights_shared}, "
            f"total_chats={stats.total_chats}; "
            f"tone={tone_cue}, zero_streak_guilt)"
        )
    v2_tier = str(v2_summary.get("v2_tier") or compute_v2_familiarity_tier(v2_summary))
    qualified_days = max(0, int(v2_summary.get("qualified_days", 0) or 0))
    if v2_tier == "old_roommate":
        perks = "callbacks,loop_checkin,light_shorthand,curiosity"
    elif v2_tier == "settled":
        perks = "callbacks,loop_checkin,light_shorthand"
    else:
        perks = "base"
    return (
        f"tier={tier} (days_active={stats.days_active}, "
        f"sessions_completed={stats.sessions_completed}, "
        f"distractions_caught={stats.distractions_caught}, "
        f"late_nights_shared={stats.late_nights_shared}, "
        f"total_chats={stats.total_chats}; "
        f"v2_tier={v2_tier}, qualified_days={qualified_days}, perks={perks}; "
        f"tone={tone_cue}, zero_streak_guilt)"
    )


@dataclass(frozen=True, slots=True)
class MemorySearchResult:
    memory: MemoryRecord
    score: float
    rrf_score: float
    recency_score: float
    importance_score: float
    fts_rank: int | None = None
    vec_rank: int | None = None
    affective_resonance: float = 0.0
    intrusive: bool = False


@dataclass(frozen=True, slots=True)
class FocusSessionRecord:
    id: int
    goal: str
    started_at: float
    ended_at: float | None
    status: str
    distraction_count: int
    notes: str
    source_trust: str = "system_observed"


@dataclass(frozen=True, slots=True)
class RollingSummary:
    days: int
    completed_sessions: int
    cancelled_sessions: int
    total_focus_minutes: float
    total_distractions: int


@runtime_checkable
class Embedder(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed(self, text: str) -> list[float]: ...

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]: ...


def _l2_normalize(values: Iterable[float], dim: int) -> list[float]:
    vec = [float(v) for v in values]
    if len(vec) != dim:
        raise ValueError(f"Expected vector of length {dim}, got {len(vec)}")
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * dim
    inv = 1.0 / norm
    return [v * inv for v in vec]


class HashingEmbedder:
    """Deterministic stdlib-only signed char-3gram + word projection embedder."""

    def __init__(self, dim: int = 256) -> None:
        dim_int = int(dim)
        if dim_int <= 0:
            raise ValueError(f"dim must be positive, got {dim}")
        self._dim = dim_int

    @property
    def name(self) -> str:
        return "hashing"

    @property
    def dim(self) -> int:
        return self._dim

    def _project_feature(self, vec: list[float], feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "little", signed=False)
        idx = h % self._dim
        sign = 1.0 if ((h >> 63) & 1) == 0 else -1.0
        vec[idx] += sign * weight

    def embed(self, text: str) -> list[float]:
        normalized = " ".join(str(text).lower().split())
        if not normalized:
            return [0.0] * self._dim

        vec = [0.0] * self._dim
        words = _WORD_RE.findall(normalized)
        for word in words:
            self._project_feature(vec, f"w:{word}", 1.5)
            padded = f" {word} "
            for i in range(len(padded) - 2):
                self._project_feature(vec, f"wc3:{padded[i : i + 3]}", 0.75)

        stream = f" {normalized} "
        for i in range(len(stream) - 2):
            self._project_feature(vec, f"c3:{stream[i : i + 3]}", 1.0)

        return _l2_normalize(vec, self._dim)

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]


class Model2VecEmbedder:
    """CPU-only Model2Vec static embedder with eager loading and L2 normalization."""

    def __init__(
        self,
        model_name: str = "minishlab/potion-base-8M",
        dim: int = 256,
        *,
        local_files_only: bool = False,
    ) -> None:
        dim_int = int(dim)
        if dim_int <= 0:
            raise ValueError(f"dim must be positive, got {dim}")
        self._model_name = str(model_name).strip() or "minishlab/potion-base-8M"
        self._dim = dim_int
        self._local_files_only = bool(local_files_only)
        self._lock = threading.Lock()
        self._model: Any = None
        self.warm_up()

    @property
    def name(self) -> str:
        return f"model2vec:{self._model_name}"

    @property
    def dim(self) -> int:
        return self._dim

    def _load_static_model(self) -> Any:
        from model2vec import StaticModel

        local_candidate = Path(self._model_name)
        if local_candidate.exists():
            return StaticModel.from_pretrained(str(local_candidate))

        try:
            params = inspect.signature(StaticModel.from_pretrained).parameters
        except (TypeError, ValueError):
            params = {}

        if "local_files_only" in params:
            try:
                return StaticModel.from_pretrained(self._model_name, local_files_only=True)
            except Exception:
                if self._local_files_only:
                    raise
                os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
                return StaticModel.from_pretrained(self._model_name)

        cached_path: Path | None = None
        try:
            from model2vec.persistence.persistence import maybe_get_cached_model_path

            cached_path = maybe_get_cached_model_path(self._model_name)
        except Exception:
            cached_path = None

        if cached_path is not None and cached_path.exists():
            try:
                return StaticModel.from_pretrained(str(cached_path))
            except Exception:
                if self._local_files_only:
                    raise

        if self._local_files_only:
            raise FileNotFoundError(
                f"Model {self._model_name!r} is not cached locally and local_files_only=True."
            )

        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        if "force_download" in params:
            return StaticModel.from_pretrained(self._model_name, force_download=False)
        return StaticModel.from_pretrained(self._model_name)

    def warm_up(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            model = self._load_static_model()
            sample = model.encode(["warmup"])
            rows = sample.tolist() if hasattr(sample, "tolist") else [list(r) for r in sample]
            if not rows:
                raise RuntimeError(f"Model {self._model_name!r} returned empty embedding output.")
            actual_dim = len(rows[0])
            if actual_dim != self._dim:
                raise ValueError(
                    f"Model {self._model_name!r} returned dimension {actual_dim}, expected {self._dim}."
                )
            self._model = model

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        items = [str(t) for t in texts]
        if not items:
            return []
        with self._lock:
            if self._model is None:
                self.warm_up()
            encoded = self._model.encode(items)
        rows = encoded.tolist() if hasattr(encoded, "tolist") else [list(r) for r in encoded]
        return [_l2_normalize(row, self._dim) for row in rows]


def create_embedder(
    backend: str = "auto",
    *,
    model_name: str = "minishlab/potion-base-8M",
    dim: int = 256,
    local_files_only: bool = False,
) -> Embedder:
    mode = str(backend).strip().lower()
    if mode == "hash":
        return HashingEmbedder(dim=dim)
    if mode == "model2vec":
        return Model2VecEmbedder(model_name=model_name, dim=dim, local_files_only=local_files_only)
    if mode == "auto":
        try:
            return Model2VecEmbedder(model_name=model_name, dim=dim, local_files_only=local_files_only)
        except Exception as exc:
            logger.warning(
                "Model2Vec embedder unavailable (%s); falling back to HashingEmbedder(dim=%d).",
                exc,
                dim,
            )
            return HashingEmbedder(dim=dim)
    raise ValueError(f"Unknown embedder backend: {backend!r}")


def _normalize_category(category: str) -> str:
    return str(category).strip().lower()


def _normalize_categories_filter(categories: Sequence[str] | str | None) -> list[str] | None:
    if categories is None:
        return None
    if isinstance(categories, str):
        norm = _normalize_category(categories)
        return [norm] if norm else []
    return [norm for norm in (_normalize_category(c) for c in categories) if norm]


def _row_to_memory_record(row: sqlite3.Row) -> MemoryRecord:
    keys = row.keys()
    return MemoryRecord(
        id=int(row["id"]),
        category=str(row["category"]),
        content=str(row["content"]),
        provenance=str(row["provenance"]),
        importance=int(row["importance"]),
        created_at=float(row["created_at"]),
        last_accessed_at=float(row["last_accessed_at"]),
        valid_from=float(row["valid_from"]),
        valid_to=float(row["valid_to"]) if row["valid_to"] is not None else None,
        superseded_by=int(row["superseded_by"]) if row["superseded_by"] is not None else None,
        is_deleted=bool(row["is_deleted"]),
        pending_followup=(
            int(row["pending_followup"])
            if "pending_followup" in keys and row["pending_followup"] is not None
            else 0
        ),
        metadata=(
            str(row["metadata"])
            if "metadata" in keys and row["metadata"] is not None
            else "{}"
        ),
        valence=(
            float(row["valence"])
            if "valence" in keys and row["valence"] is not None
            else 0.0
        ),
        arousal=(
            float(row["arousal"])
            if "arousal" in keys and row["arousal"] is not None
            else 0.35
        ),
        cortisol_stamp=(
            float(row["cortisol_stamp"])
            if "cortisol_stamp" in keys and row["cortisol_stamp"] is not None
            else 0.20
        ),
        attachment_salience=(
            float(row["attachment_salience"])
            if "attachment_salience" in keys and row["attachment_salience"] is not None
            else 0.0
        ),
        unresolved_tension=(
            float(row["unresolved_tension"])
            if "unresolved_tension" in keys and row["unresolved_tension"] is not None
            else 0.0
        ),
        pinned=(
            bool(row["pinned"])
            if "pinned" in keys and row["pinned"] is not None
            else False
        ),
        scope=(
            _normalize_scope(str(row["scope"]))
            if "scope" in keys and row["scope"] is not None
            else "global"
        ),
        entity_tags=(
            _normalize_entity_tags(str(row["entity_tags"]))
            if "entity_tags" in keys and row["entity_tags"] is not None
            else ()
        ),
        updated_at=(
            float(row["updated_at"])
            if "updated_at" in keys and row["updated_at"] is not None
            else float(row["created_at"])
        ),
    )


def _row_to_focus_session(row: sqlite3.Row) -> FocusSessionRecord:
    keys = row.keys()
    source_trust = (
        str(row["source_trust"])
        if "source_trust" in keys and row["source_trust"] is not None
        else "system_observed"
    )
    return FocusSessionRecord(
        id=int(row["id"]),
        goal=str(row["goal"]),
        started_at=float(row["started_at"]),
        ended_at=float(row["ended_at"]) if row["ended_at"] is not None else None,
        status=str(row["status"]),
        distraction_count=int(row["distraction_count"]),
        notes=str(row["notes"]),
        source_trust=source_trust,
    )


class MemoryStore:
    """Thread-safe, WAL SQLite + FTS5 + sqlite-vec hybrid memory store."""

    def __init__(
        self,
        db_path: Path | str = "data/memory.db",
        *,
        embedder: Embedder | None = None,
        config: Mapping[str, Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path: Path | str = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
        self._clock = clock
        cfg = dict(config or {})

        self._rrf_k = max(1, int(cfg.get("rrf_k", 60)))
        self._recency_decay = float(cfg.get("recency_decay", 0.995))
        self._weight_rrf = float(cfg.get("weight_rrf", 0.6))
        self._weight_recency = float(cfg.get("weight_recency", 0.2))
        self._weight_importance = float(cfg.get("weight_importance", 0.2))
        self._default_limit = max(1, int(cfg.get("default_limit", 8)))
        self._max_vec_distance = _validate_max_vec_distance(
            cfg.get("max_vec_distance", DEFAULT_MAX_VEC_DISTANCE)
        )
        raw_max_rows = cfg.get("activity_log_max_rows", DEFAULT_ACTIVITY_LOG_MAX_ROWS)
        if isinstance(raw_max_rows, bool):
            raise ValueError(f"activity_log_max_rows must be a positive integer, got {raw_max_rows!r}")
        self._activity_log_max_rows = max(1, int(raw_max_rows))

        raw_chat_rows = cfg.get("chat_history_max_rows", DEFAULT_CHAT_HISTORY_MAX_ROWS)
        if isinstance(raw_chat_rows, bool):
            raise ValueError(f"chat_history_max_rows must be a positive integer, got {raw_chat_rows!r}")
        self._chat_history_max_rows = max(1, int(raw_chat_rows))

        raw_blocked = cfg.get("untrusted_blocked_categories", DEFAULT_UNTRUSTED_BLOCKED_CATEGORIES)
        if isinstance(raw_blocked, str):
            configured_blocked = {_normalize_category(raw_blocked)}
        else:
            configured_blocked = {_normalize_category(c) for c in raw_blocked if _normalize_category(c)}
        self.untrusted_blocked_categories: frozenset[str] = frozenset(
            configured_blocked | _HARD_PROTECTED_CATEGORIES
        )

        if embedder is not None:
            self._embedder: Embedder = embedder
        else:
            self._embedder = create_embedder(
                backend=str(cfg.get("embedder_backend", "auto")),
                model_name=str(cfg.get("embedder_model", "minishlab/potion-base-8M")),
                dim=int(cfg.get("embedder_dim", 256)),
                local_files_only=bool(cfg.get("local_files_only", False)),
            )

        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._read_local = threading.local()
        self._read_conns: set[sqlite3.Connection] = set()
        self._read_conns_lock = threading.Lock()

    @property
    def embedder(self) -> Embedder:
        return self._embedder

    @property
    def max_vec_distance(self) -> float:
        return self._max_vec_distance

    @property
    def activity_log_max_rows(self) -> int:
        return self._activity_log_max_rows

    @property
    def chat_history_max_rows(self) -> int:
        return self._chat_history_max_rows

    def _is_untrusted_blocked(self, category: str) -> bool:
        return (
            category in self.untrusted_blocked_categories
            or category in _HARD_PROTECTED_CATEGORIES
            or category.startswith(("persona", "rule"))
        )

    def _validate_provenance_and_category(self, category: str, provenance: str) -> tuple[str, str]:
        cat = _normalize_category(category)
        prov = str(provenance).strip().lower()
        if prov not in MEMORY_PROVENANCES:
            raise ValueError(f"Invalid memory provenance: {provenance!r}")
        if prov == "external_untrusted":
            raise ProvenanceError(
                f"Provenance 'external_untrusted' is blocked from writing to durable memories (category {cat!r})."
            )
        if cat not in MEMORY_CATEGORIES:
            raise ValueError(f"Unknown memory category: {category!r}")
        return cat, prov

    def _open_connection(self) -> sqlite3.Connection:
        if isinstance(self.db_path, Path):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)

        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _open_read_connection(self) -> sqlite3.Connection:
        assert isinstance(self.db_path, Path)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _read_conn(self) -> sqlite3.Connection:
        """Return a thread-local read-only WAL connection (or writer conn for :memory:)."""
        if self._conn is None:
            raise RuntimeError("MemoryStore is not initialized; call initialize() first.")
        if not isinstance(self.db_path, Path):
            return self._conn
        conn: sqlite3.Connection | None = getattr(self._read_local, "conn", None)
        if conn is None:
            conn = self._open_read_connection()
            self._read_local.conn = conn
            with self._read_conns_lock:
                self._read_conns.add(conn)
        return conn

    @contextmanager
    def _read_ctx(self) -> Iterator[sqlite3.Connection]:
        """Concurrent WAL read context; serializes only for :memory: databases."""
        if not isinstance(self.db_path, Path):
            with self._lock:
                yield self._require_conn()
        else:
            yield self._read_conn()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("MemoryStore is not initialized; call initialize() first.")
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                conn.execute("COMMIT")

    def initialize(self) -> None:
        with self._lock:
            opened_here = self._conn is None
            if opened_here:
                self._conn = self._open_connection()

            dim = int(self._embedder.dim)
            ddl_statements = (
                """
                CREATE TABLE IF NOT EXISTS memory_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    category         TEXT NOT NULL,
                    content          TEXT NOT NULL,
                    provenance       TEXT NOT NULL CHECK (provenance IN ('user_explicit', 'system_observed', 'assistant_inferred', 'external_untrusted')),
                    importance       INTEGER NOT NULL DEFAULT 5 CHECK (importance BETWEEN 1 AND 10),
                    created_at       REAL NOT NULL,
                    last_accessed_at REAL NOT NULL,
                    valid_from       REAL NOT NULL,
                    valid_to         REAL NULL,
                    superseded_by    INTEGER NULL REFERENCES memories(id) ON DELETE SET NULL,
                    is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
                    pending_followup INTEGER NOT NULL DEFAULT 0 CHECK (pending_followup IN (0, 1)),
                    metadata         TEXT NOT NULL DEFAULT '{}',
                    pinned           INTEGER NOT NULL DEFAULT 0,
                    scope            TEXT NOT NULL DEFAULT 'global',
                    entity_tags      TEXT NOT NULL DEFAULT '[]',
                    updated_at       REAL NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_memories_active
                    ON memories(is_deleted, valid_to, category)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_memories_created
                    ON memories(created_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS focus_sessions (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal              TEXT NOT NULL,
                    started_at        REAL NOT NULL,
                    ended_at          REAL NULL,
                    status            TEXT NOT NULL CHECK (status IN ('completed', 'cancelled')),
                    distraction_count INTEGER NOT NULL DEFAULT 0 CHECK (distraction_count >= 0),
                    notes             TEXT NOT NULL DEFAULT ''
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_focus_sessions_status_ended
                    ON focus_sessions(status, ended_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS assistant_activity_log (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at     TEXT NOT NULL,
                    action_type    TEXT NOT NULL CHECK (action_type IN (
                        'memory_add', 'memory_forget', 'memory_clear_category',
                        'memory_supersede', 'memory_restore',
                        'contract_set', 'contract_complete', 'contract_cancel',
                        'contract_auto_set', 'contract_auto_dismissed',
                        'tutor_help', 'vision_help', 'quiz_asked',
                        'snark_lock', 'privacy_mode', 'autonomous_quip',
                        'work_state_calibrated',
                        'tool_call', 'tool_denied', 'background_job_completed',
                        'rsi_proposed', 'rsi_ready_to_merge', 'rsi_diff_reviewed', 'rsi_build_failed',
                        'rsi_merged', 'rsi_rejected', 'rsi_rollback'
                    )),
                    summary        TEXT NOT NULL,
                    target_ids     TEXT NULL,
                    trigger_source TEXT NOT NULL CHECK (trigger_source IN (
                        'user_chat', 'study_copilot', 'proactive_rule', 'system', 'worker', 'rsi'
                    ))
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_activity_log_created
                    ON assistant_activity_log(created_at DESC)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_activity_log_action_type
                    ON assistant_activity_log(action_type, created_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
                    content     TEXT NOT NULL,
                    pose        TEXT NOT NULL DEFAULT '',
                    mood        TEXT NOT NULL DEFAULT '',
                    source      TEXT NOT NULL DEFAULT 'chat',
                    provider    TEXT NOT NULL DEFAULT '',
                    model       TEXT NOT NULL DEFAULT '',
                    used_vision INTEGER NOT NULL DEFAULT 0 CHECK (used_vision IN (0, 1)),
                    created_at  REAL NOT NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_chat_messages_created
                    ON chat_messages(created_at DESC, id DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS chat_turns (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at  TEXT NOT NULL,
                    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content     TEXT NOT NULL,
                    pose        TEXT NULL,
                    used_vision INTEGER NOT NULL DEFAULT 0 CHECK (used_vision IN (0, 1))
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_chat_turns_created
                    ON chat_turns(created_at DESC, id DESC)
                """,
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    content,
                    category UNINDEXED,
                    entity_tags,
                    content='memories',
                    content_rowid='id',
                    tokenize="porter unicode61 tokenchars '_-./'"
                )
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(rowid, content, category, entity_tags)
                    VALUES (new.id, new.content, new.category, COALESCE(new.entity_tags, '[]'));
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, content, category, entity_tags)
                    VALUES ('delete', old.id, old.content, old.category, COALESCE(old.entity_tags, '[]'));
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content, category, entity_tags ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, content, category, entity_tags)
                    VALUES ('delete', old.id, old.content, old.category, COALESCE(old.entity_tags, '[]'));
                    INSERT INTO memories_fts(rowid, content, category, entity_tags)
                    VALUES (new.id, new.content, new.category, COALESCE(new.entity_tags, '[]'));
                END
                """,
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS vec_memories USING vec0(
                    memory_id INTEGER PRIMARY KEY,
                    embedding float[{dim}] distance_metric=cosine
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS background_jobs (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at       TEXT NOT NULL,
                    updated_at       TEXT NOT NULL,
                    run_after        TEXT NOT NULL,
                    job_type         TEXT NOT NULL CHECK (job_type IN (
                        'repo_diff_audit', 'study_notes_quiz', 'episodic_digest', 'custom_research_brief', 'agent_task'
                    )),
                    priority         TEXT NOT NULL DEFAULT 'offpeak' CHECK (priority IN ('now', 'offpeak')),
                    status           TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                        'queued', 'running', 'completed', 'failed', 'cancelled'
                    )),
                    payload_json     TEXT NOT NULL DEFAULT '{}',
                    result_summary   TEXT NOT NULL DEFAULT '',
                    result_markdown  TEXT NOT NULL DEFAULT '',
                    error            TEXT NOT NULL DEFAULT '',
                    token_usage_json TEXT NOT NULL DEFAULT '{}',
                    notified         INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1)),
                    retry_count      INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0)
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_background_jobs_status_run_after
                    ON background_jobs(status, run_after ASC, id ASC)
                """,
                """
                CREATE TABLE IF NOT EXISTS rsi_campaigns (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL,
                    goal            TEXT NOT NULL DEFAULT '',
                    trigger_source  TEXT NOT NULL CHECK (trigger_source IN ('self_diagnosis', 'user_request')),
                    status          TEXT NOT NULL DEFAULT 'scouting' CHECK (status IN (
                        'scouting', 'running', 'merging', 'completed', 'partial', 'failed', 'cancelled'
                    )),
                    requested_count INTEGER NOT NULL DEFAULT 1,
                    total_runs      INTEGER NOT NULL DEFAULT 0,
                    merged_runs     INTEGER NOT NULL DEFAULT 0,
                    failed_runs     INTEGER NOT NULL DEFAULT 0,
                    pre_batch_sha   TEXT NULL,
                    thread_id       TEXT NOT NULL DEFAULT 'default',
                    summary         TEXT NOT NULL DEFAULT ''
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_rsi_campaigns_created
                    ON rsi_campaigns(created_at DESC, id DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS rsi_backlog (
                    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at           TEXT NOT NULL,
                    updated_at           TEXT NOT NULL,
                    fingerprint          TEXT NOT NULL UNIQUE,
                    source               TEXT NOT NULL DEFAULT 'code_audit',
                    priority             INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
                    status               TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                        'open', 'in_progress', 'blocked', 'resolved', 'dismissed'
                    )),
                    title                TEXT NOT NULL,
                    problem_statement    TEXT NOT NULL DEFAULT '',
                    suggested_files_json TEXT NOT NULL DEFAULT '[]',
                    evidence_json        TEXT NOT NULL DEFAULT '{}',
                    occurrence_count     INTEGER NOT NULL DEFAULT 1,
                    linked_run_id        INTEGER NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_rsi_backlog_status_prio
                    ON rsi_backlog(status, priority DESC, updated_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS rsi_runs (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at          TEXT NOT NULL,
                    updated_at          TEXT NOT NULL,
                    slug                TEXT NOT NULL,
                    title               TEXT NOT NULL,
                    trigger_source      TEXT NOT NULL CHECK (trigger_source IN ('self_diagnosis', 'user_request')),
                    status              TEXT NOT NULL CHECK (status IN (
                        'queued', 'diagnosing', 'planning', 'building', 'verifying',
                        'queued_for_merge', 'merging',
                        'ready_to_merge', 'merged', 'rejected', 'failed', 'rolled_back', 'cancelled'
                    )),
                    proposal_json       TEXT NOT NULL,
                    agy_conversation_id TEXT NULL,
                    transcript_json     TEXT NULL,
                    worktree_path       TEXT NULL,
                    branch_name         TEXT NULL,
                    base_sha            TEXT NULL,
                    diff_stat           TEXT NULL,
                    verification_json   TEXT NULL,
                    error               TEXT NULL,
                    campaign_id         INTEGER NULL,
                    builder_backend     TEXT NOT NULL DEFAULT 'agy',
                    merge_commit_sha    TEXT NULL,
                    thread_id           TEXT NOT NULL DEFAULT 'default'
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_rsi_runs_created
                    ON rsi_runs(created_at DESC, id DESC)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_rsi_runs_status
                    ON rsi_runs(status, updated_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL,
                    root_alias      TEXT NOT NULL,
                    slug            TEXT NOT NULL,
                    abs_path        TEXT NOT NULL,
                    description     TEXT NOT NULL DEFAULT '',
                    origin          TEXT NOT NULL CHECK (origin IN ('created', 'adopted')),
                    git_initialized INTEGER NOT NULL DEFAULT 0 CHECK (git_initialized IN (0, 1)),
                    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived', 'missing')),
                    UNIQUE (root_alias, slug)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS project_runs (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id          INTEGER NOT NULL REFERENCES projects(id),
                    parent_run_id       INTEGER NULL REFERENCES project_runs(id),
                    created_at          TEXT NOT NULL,
                    updated_at          TEXT NOT NULL,
                    started_at          TEXT NULL,
                    finished_at         TEXT NULL,
                    trigger_source      TEXT NOT NULL CHECK (trigger_source IN ('user_chat', 'system')),
                    mode                TEXT NOT NULL CHECK (mode IN ('plan', 'accept-edits', 'auto')),
                    transport           TEXT NOT NULL DEFAULT 'stream' CHECK (transport IN ('stream', 'acp')),
                    status              TEXT NOT NULL CHECK (status IN (
                                            'queued', 'starting', 'running', 'succeeded', 'failed',
                                            'cancelled', 'timed_out', 'quota_exhausted', 'interrupted')),
                    task                TEXT NOT NULL,
                    agy_conversation_id TEXT NULL,
                    agy_version         TEXT NULL,
                    settings_json       TEXT NOT NULL DEFAULT '{}',
                    steps_json          TEXT NOT NULL DEFAULT '[]',
                    soft_denials_json   TEXT NOT NULL DEFAULT '[]',
                    response            TEXT NOT NULL DEFAULT '',
                    error               TEXT NULL,
                    exit_code           INTEGER NULL,
                    duration_s          REAL NULL,
                    num_turns           INTEGER NULL,
                    pre_snapshot_json   TEXT NULL,
                    changed_files_json  TEXT NULL,
                    notified            INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1))
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_project_runs_status
                    ON project_runs(status, updated_at DESC)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_project_runs_project
                    ON project_runs(project_id, created_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS inner_life_state (
                    id                 INTEGER PRIMARY KEY CHECK (id = 1),
                    energy             REAL NOT NULL DEFAULT 0.72 CHECK (energy BETWEEN 0.0 AND 1.0),
                    curiosity          REAL NOT NULL DEFAULT 0.45 CHECK (curiosity BETWEEN 0.0 AND 1.0),
                    warmth             REAL NOT NULL DEFAULT 0.50 CHECK (warmth BETWEEN 0.0 AND 1.0),
                    focus_sync         REAL NOT NULL DEFAULT 0.35 CHECK (focus_sync BETWEEN 0.0 AND 1.0),
                    restlessness       REAL NOT NULL DEFAULT 0.20 CHECK (restlessness BETWEEN 0.0 AND 1.0),
                    last_evaluated_ts  REAL NOT NULL,
                    last_event_topic   TEXT NOT NULL DEFAULT '',
                    updated_at         TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS affect_state (
                    id                    INTEGER PRIMARY KEY CHECK (id = 1),
                    serotonin             REAL NOT NULL DEFAULT 0.55 CHECK (serotonin BETWEEN 0.0 AND 1.0),
                    dopamine              REAL NOT NULL DEFAULT 0.50 CHECK (dopamine BETWEEN 0.0 AND 1.0),
                    noradrenaline         REAL NOT NULL DEFAULT 0.35 CHECK (noradrenaline BETWEEN 0.0 AND 1.0),
                    cortisol              REAL NOT NULL DEFAULT 0.20 CHECK (cortisol BETWEEN 0.0 AND 1.0),
                    oxytocin              REAL NOT NULL DEFAULT 0.50 CHECK (oxytocin BETWEEN 0.0 AND 1.0),
                    allostatic_load       REAL NOT NULL DEFAULT 0.05 CHECK (allostatic_load BETWEEN 0.0 AND 1.0),
                    mu_neuro_json         TEXT NOT NULL DEFAULT '[0.55,0.50,0.35,0.20,0.50]',
                    q_vesicle_json        TEXT NOT NULL DEFAULT '[1.0,1.0,1.0,1.0,1.0]',
                    tanks_json            TEXT NOT NULL DEFAULT '[0.78,0.75,0.72,0.72,0.60]',
                    z_hat_json            TEXT NOT NULL DEFAULT '[0.10,0.10,1.00,0.15,0.00,0.50,0.50,0.00,0.00,0.00]',
                    last_err_norm         REAL NOT NULL DEFAULT 0.0,
                    r_reflex_json         TEXT NOT NULL DEFAULT '[0.0,0.0]',
                    p_a_json              TEXT NOT NULL DEFAULT '[0.0,0.0,0.0]',
                    p_b_json              TEXT NOT NULL DEFAULT '[0.0,0.0,0.0]',
                    f_bar                 REAL NOT NULL DEFAULT 0.08,
                    f_dot                 REAL NOT NULL DEFAULT 0.0,
                    f_dot_bar             REAL NOT NULL DEFAULT 0.0,
                    f_ddot                REAL NOT NULL DEFAULT 0.0,
                    policy_gamma          REAL NOT NULL DEFAULT 1.0 CHECK (policy_gamma BETWEEN 0.2 AND 2.0),
                    s_att                 REAL NOT NULL DEFAULT 0.55 CHECK (s_att BETWEEN 0.0 AND 1.0),
                    a_att                 REAL NOT NULL DEFAULT 0.30 CHECK (a_att BETWEEN 0.0 AND 1.0),
                    rec_var_ewma          REAL NOT NULL DEFAULT 0.04,
                    circadian_prior_json  TEXT NOT NULL DEFAULT '{}',
                    autobiographical_json TEXT NOT NULL DEFAULT '[]',
                    last_wall_ts          REAL NOT NULL,
                    updated_at            TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS episodic_diary (
                    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                    diary_date             TEXT NOT NULL UNIQUE,
                    entry_text             TEXT NOT NULL,
                    mood_snapshot_json     TEXT NOT NULL DEFAULT '{}',
                    highlights_json        TEXT NOT NULL DEFAULT '[]',
                    source_turn_ids_json   TEXT NOT NULL DEFAULT '[]',
                    source_trust           TEXT NOT NULL DEFAULT 'trusted_only'
                                           CHECK (source_trust = 'trusted_only'),
                    surfaced_at            TEXT NULL,
                    created_at             TEXT NOT NULL,
                    valence                REAL NOT NULL DEFAULT 0.0,
                    arousal                REAL NOT NULL DEFAULT 0.35,
                    unresolved_tension     REAL NOT NULL DEFAULT 0.0,
                    self_belief_delta_json TEXT NOT NULL DEFAULT '[]'
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_episodic_diary_date
                    ON episodic_diary(diary_date DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS open_loops (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic              TEXT NOT NULL,
                    context_summary    TEXT NOT NULL,
                    source_type        TEXT NOT NULL CHECK (source_type IN (
                        'user_chat', 'focus_session', 'tutor_help', 'diary',
                        'curiosity', 'affective_residue'
                    )),
                    source_ref_id      INTEGER NULL,
                    source_trust       TEXT NOT NULL CHECK (source_trust IN (
                        'user_explicit', 'system_observed', 'assistant_inferred'
                    )),
                    status             TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                        'open', 'surfaced', 'resolved', 'expired', 'dismissed'
                    )),
                    priority           INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
                    surface_count      INTEGER NOT NULL DEFAULT 0 CHECK (surface_count >= 0),
                    valence            REAL NOT NULL DEFAULT 0.0 CHECK (valence BETWEEN -1.0 AND 1.0),
                    unresolved_tension REAL NOT NULL DEFAULT 0.0 CHECK (unresolved_tension BETWEEN 0.0 AND 1.0),
                    rumination_count   INTEGER NOT NULL DEFAULT 0 CHECK (rumination_count >= 0),
                    subvocal_seed      TEXT NOT NULL DEFAULT '',
                    created_at         REAL NOT NULL,
                    last_surfaced_at   REAL NULL,
                    cooldown_until     REAL NULL,
                    resolved_at        REAL NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_open_loops_active
                    ON open_loops(status, priority DESC, created_at DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS daily_engagement (
                    date_str           TEXT PRIMARY KEY,
                    trusted_chats      INTEGER NOT NULL DEFAULT 0 CHECK (trusted_chats >= 0),
                    meaningful_chats   INTEGER NOT NULL DEFAULT 0 CHECK (meaningful_chats >= 0),
                    focus_minutes      REAL NOT NULL DEFAULT 0.0 CHECK (focus_minutes >= 0.0),
                    sessions_completed INTEGER NOT NULL DEFAULT 0 CHECK (sessions_completed >= 0),
                    late_night_shared  INTEGER NOT NULL DEFAULT 0 CHECK (late_night_shared IN (0, 1)),
                    qualified          INTEGER NOT NULL DEFAULT 0 CHECK (qualified IN (0, 1)),
                    updated_at         REAL NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS app_usage_daily (
                    day_local      TEXT NOT NULL,
                    process_name   TEXT NOT NULL,
                    bucket         TEXT NOT NULL CHECK (bucket IN (
                        'work', 'reference', 'distraction', 'media', 'other'
                    )),
                    active_seconds INTEGER NOT NULL DEFAULT 0 CHECK (active_seconds >= 0),
                    switch_count   INTEGER NOT NULL DEFAULT 0 CHECK (switch_count >= 0),
                    updated_at     TEXT NOT NULL,
                    PRIMARY KEY (day_local, process_name)
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_app_usage_daily_day_sec
                    ON app_usage_daily(day_local DESC, active_seconds DESC)
                """,
                """
                CREATE TRIGGER IF NOT EXISTS trg_memories_block_untrusted_ins
                BEFORE INSERT ON memories
                WHEN NEW.provenance = 'external_untrusted'
                BEGIN
                    SELECT RAISE(ABORT, 'ProvenanceError: external_untrusted blocked from durable memories');
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS trg_memories_block_untrusted_upd
                BEFORE UPDATE OF provenance ON memories
                WHEN NEW.provenance = 'external_untrusted'
                BEGIN
                    SELECT RAISE(ABORT, 'ProvenanceError: external_untrusted blocked from durable memories');
                END
                """,
            )
            try:
                with self._write_tx() as conn:
                    for stmt in ddl_statements:
                        conn.execute(stmt)

                    meta = {
                        str(r["key"]): str(r["value"])
                        for r in conn.execute("SELECT key, value FROM memory_meta").fetchall()
                    }
                    # Clean schema migration for Phase 3/4/5/6A databases.
                    mem_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(memories)").fetchall()
                    }
                    if "pending_followup" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN pending_followup "
                            "INTEGER NOT NULL DEFAULT 0 CHECK (pending_followup IN (0, 1))"
                        )
                    if "metadata" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'"
                        )
                    if "pinned" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"
                        )
                    if "scope" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'"
                        )
                    if "entity_tags" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN entity_tags TEXT NOT NULL DEFAULT '[]'"
                        )
                    if "updated_at" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN updated_at REAL NULL"
                        )
                        conn.execute(
                            "UPDATE memories SET updated_at = created_at WHERE updated_at IS NULL"
                        )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_memories_pending_followup "
                        "ON memories(pending_followup, is_deleted, valid_to, created_at DESC)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_memories_scope_pinned "
                        "ON memories(is_deleted, valid_to, pinned DESC, scope)"
                    )
                    # Upgrade legacy rsi_backlog CHECK constraint to include 'blocked' (2-strike quarantine)
                    bl_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rsi_backlog'"
                    ).fetchone()
                    bl_sql = str(bl_row["sql"] or "") if bl_row is not None else ""
                    if bl_sql and "'blocked'" not in bl_sql.lower():
                        conn.execute("DROP TABLE IF EXISTS _rsi_backlog_old")
                        conn.execute("ALTER TABLE rsi_backlog RENAME TO _rsi_backlog_old")
                        conn.execute(
                            """
                            CREATE TABLE rsi_backlog (
                                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                                created_at           TEXT NOT NULL,
                                updated_at           TEXT NOT NULL,
                                fingerprint          TEXT NOT NULL UNIQUE,
                                source               TEXT NOT NULL DEFAULT 'code_audit',
                                priority             INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
                                status               TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                                    'open', 'in_progress', 'blocked', 'resolved', 'dismissed'
                                )),
                                title                TEXT NOT NULL,
                                problem_statement    TEXT NOT NULL DEFAULT '',
                                suggested_files_json TEXT NOT NULL DEFAULT '[]',
                                evidence_json        TEXT NOT NULL DEFAULT '{}',
                                occurrence_count     INTEGER NOT NULL DEFAULT 1,
                                linked_run_id        INTEGER NULL
                            )
                            """
                        )
                        conn.execute(
                            """
                            INSERT INTO rsi_backlog (
                                id, created_at, updated_at, fingerprint, source, priority, status,
                                title, problem_statement, suggested_files_json, evidence_json,
                                occurrence_count, linked_run_id
                            )
                            SELECT
                                id, created_at, updated_at, fingerprint, source, priority, status,
                                title, problem_statement, suggested_files_json, evidence_json,
                                occurrence_count, linked_run_id
                            FROM _rsi_backlog_old
                            """
                        )
                        conn.execute("DROP TABLE _rsi_backlog_old")
                        conn.execute(
                            """
                            CREATE INDEX IF NOT EXISTS idx_rsi_backlog_status_prio
                                ON rsi_backlog(status, priority DESC, updated_at DESC)
                            """
                        )
                    # Upgrade legacy memories_fts tokenizer/columns if needed
                    mfts_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memories_fts'"
                    ).fetchone()
                    mfts_sql = str(mfts_row["sql"] or "") if mfts_row is not None else ""
                    if "porter" not in mfts_sql.lower() or "entity_tags" not in mfts_sql.lower():
                        conn.execute("DROP TRIGGER IF EXISTS memories_ai")
                        conn.execute("DROP TRIGGER IF EXISTS memories_ad")
                        conn.execute("DROP TRIGGER IF EXISTS memories_au")
                        conn.execute("DROP TABLE IF EXISTS memories_fts")
                        conn.execute(
                            """
                            CREATE VIRTUAL TABLE memories_fts USING fts5(
                                content,
                                category UNINDEXED,
                                entity_tags,
                                content='memories',
                                content_rowid='id',
                                tokenize="porter unicode61 tokenchars '_-./'"
                            )
                            """
                        )
                        conn.execute(
                            """
                            CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
                                INSERT INTO memories_fts(rowid, content, category, entity_tags)
                                VALUES (new.id, new.content, new.category, COALESCE(new.entity_tags, '[]'));
                            END
                            """
                        )
                        conn.execute(
                            """
                            CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
                                INSERT INTO memories_fts(memories_fts, rowid, content, category, entity_tags)
                                VALUES ('delete', old.id, old.content, old.category, COALESCE(old.entity_tags, '[]'));
                            END
                            """
                        )
                        conn.execute(
                            """
                            CREATE TRIGGER memories_au AFTER UPDATE OF content, category, entity_tags ON memories BEGIN
                                INSERT INTO memories_fts(memories_fts, rowid, content, category, entity_tags)
                                VALUES ('delete', old.id, old.content, old.category, COALESCE(old.entity_tags, '[]'));
                                INSERT INTO memories_fts(rowid, content, category, entity_tags)
                                VALUES (new.id, new.content, new.category, COALESCE(new.entity_tags, '[]'));
                            END
                            """
                        )
                        conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")

                    act_tbl_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'assistant_activity_log'"
                    ).fetchone()
                    act_sql = str(act_tbl_row["sql"] or "") if act_tbl_row is not None else ""
                    if (
                        "contract_auto_set" not in act_sql
                        or "contract_auto_dismissed" not in act_sql
                        or "work_state_calibrated" not in act_sql
                        or "tool_call" not in act_sql
                        or "tool_denied" not in act_sql
                        or "background_job_completed" not in act_sql
                        or "rsi_rollback" not in act_sql
                        or "rsi_ready_to_merge" not in act_sql
                        or "rsi_diff_reviewed" not in act_sql
                        or "'worker'" not in act_sql
                        or "'rsi'" not in act_sql
                    ):
                        old_act_cols = {
                            str(r["name"])
                            for r in conn.execute("PRAGMA table_info(assistant_activity_log)").fetchall()
                        }
                        has_source_trust = "source_trust" in old_act_cols
                        conn.execute("DROP TABLE IF EXISTS assistant_activity_log_new")
                        conn.execute(
                            """
                            CREATE TABLE assistant_activity_log_new (
                                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                                created_at     TEXT NOT NULL,
                                action_type    TEXT NOT NULL CHECK (action_type IN (
                                    'memory_add', 'memory_forget', 'memory_clear_category',
                                    'memory_supersede', 'memory_restore',
                                    'contract_set', 'contract_complete', 'contract_cancel',
                                    'contract_auto_set', 'contract_auto_dismissed',
                                    'tutor_help', 'vision_help', 'quiz_asked',
                                    'snark_lock', 'privacy_mode', 'autonomous_quip',
                                    'work_state_calibrated',
                                    'tool_call', 'tool_denied', 'background_job_completed',
                                    'rsi_proposed', 'rsi_ready_to_merge', 'rsi_diff_reviewed', 'rsi_build_failed',
                                    'rsi_merged', 'rsi_rejected', 'rsi_rollback'
                                )),
                                summary        TEXT NOT NULL,
                                target_ids     TEXT NULL,
                                trigger_source TEXT NOT NULL CHECK (trigger_source IN (
                                    'user_chat', 'study_copilot', 'proactive_rule', 'system', 'worker', 'rsi'
                                )),
                                source_trust   TEXT NOT NULL DEFAULT 'system_observed'
                            )
                            """
                        )
                        if has_source_trust:
                            conn.execute(
                                """
                                INSERT INTO assistant_activity_log_new (
                                    id, created_at, action_type, summary, target_ids, trigger_source, source_trust
                                )
                                SELECT id, created_at, action_type, summary, target_ids, trigger_source, source_trust
                                FROM assistant_activity_log
                                """
                            )
                        else:
                            conn.execute(
                                """
                                INSERT INTO assistant_activity_log_new (
                                    id, created_at, action_type, summary, target_ids, trigger_source
                                )
                                SELECT id, created_at, action_type, summary, target_ids, trigger_source
                                FROM assistant_activity_log
                                """
                            )
                        conn.execute("DROP TABLE assistant_activity_log")
                        conn.execute("ALTER TABLE assistant_activity_log_new RENAME TO assistant_activity_log")
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_activity_log_created "
                            "ON assistant_activity_log(created_at DESC)"
                        )
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_activity_log_action_type "
                            "ON assistant_activity_log(action_type, created_at DESC)"
                        )

                    # v2 -> v3 idempotent source_trust column migrations
                    fs_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(focus_sessions)").fetchall()
                    }
                    if "source_trust" not in fs_cols:
                        conn.execute(
                            "ALTER TABLE focus_sessions ADD COLUMN source_trust "
                            "TEXT NOT NULL DEFAULT 'system_observed'"
                        )

                    act_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(assistant_activity_log)").fetchall()
                    }
                    if "source_trust" not in act_cols:
                        conn.execute(
                            "ALTER TABLE assistant_activity_log ADD COLUMN source_trust "
                            "TEXT NOT NULL DEFAULT 'system_observed'"
                        )

                    ct_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(chat_turns)").fetchall()
                    }
                    if "source_trust" not in ct_cols:
                        conn.execute(
                            "ALTER TABLE chat_turns ADD COLUMN source_trust "
                            "TEXT NOT NULL DEFAULT 'user_explicit'"
                        )
                        conn.execute(
                            "UPDATE chat_turns SET source_trust = 'assistant_inferred' "
                            "WHERE role = 'assistant' AND source_trust = 'user_explicit'"
                        )

                    # v3 -> v4 idempotent affective column migrations
                    if "valence" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN valence "
                            "REAL NOT NULL DEFAULT 0.0 CHECK (valence BETWEEN -1.0 AND 1.0)"
                        )
                    if "arousal" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN arousal "
                            "REAL NOT NULL DEFAULT 0.35 CHECK (arousal BETWEEN 0.0 AND 1.0)"
                        )
                    if "cortisol_stamp" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN cortisol_stamp "
                            "REAL NOT NULL DEFAULT 0.20 CHECK (cortisol_stamp BETWEEN 0.0 AND 1.0)"
                        )
                    if "attachment_salience" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN attachment_salience "
                            "REAL NOT NULL DEFAULT 0.0 CHECK (attachment_salience BETWEEN 0.0 AND 1.0)"
                        )
                    if "unresolved_tension" not in mem_cols:
                        conn.execute(
                            "ALTER TABLE memories ADD COLUMN unresolved_tension "
                            "REAL NOT NULL DEFAULT 0.0 CHECK (unresolved_tension BETWEEN 0.0 AND 1.0)"
                        )

                    ed_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(episodic_diary)").fetchall()
                    }
                    if "valence" not in ed_cols:
                        conn.execute(
                            "ALTER TABLE episodic_diary ADD COLUMN valence REAL NOT NULL DEFAULT 0.0"
                        )
                    if "arousal" not in ed_cols:
                        conn.execute(
                            "ALTER TABLE episodic_diary ADD COLUMN arousal REAL NOT NULL DEFAULT 0.35"
                        )
                    if "unresolved_tension" not in ed_cols:
                        conn.execute(
                            "ALTER TABLE episodic_diary ADD COLUMN unresolved_tension REAL NOT NULL DEFAULT 0.0"
                        )
                    if "self_belief_delta_json" not in ed_cols:
                        conn.execute(
                            "ALTER TABLE episodic_diary ADD COLUMN self_belief_delta_json "
                            "TEXT NOT NULL DEFAULT '[]'"
                        )

                    if "subvocal" not in ct_cols:
                        conn.execute(
                            "ALTER TABLE chat_turns ADD COLUMN subvocal TEXT NOT NULL DEFAULT ''"
                        )
                    if "hesitation_ms" not in ct_cols:
                        conn.execute(
                            "ALTER TABLE chat_turns ADD COLUMN hesitation_ms "
                            "INTEGER NOT NULL DEFAULT 0 CHECK (hesitation_ms >= 0)"
                        )
                    if "affect_valence" not in ct_cols:
                        conn.execute(
                            "ALTER TABLE chat_turns ADD COLUMN affect_valence "
                            "REAL NOT NULL DEFAULT 0.0 CHECK (affect_valence BETWEEN -1.0 AND 1.0)"
                        )
                    if "affect_arousal" not in ct_cols:
                        conn.execute(
                            "ALTER TABLE chat_turns ADD COLUMN affect_arousal "
                            "REAL NOT NULL DEFAULT 0.35 CHECK (affect_arousal BETWEEN 0.0 AND 1.0)"
                        )
                    if "affect_snapshot_json" not in ct_cols:
                        conn.execute(
                            "ALTER TABLE chat_turns ADD COLUMN affect_snapshot_json "
                            "TEXT NOT NULL DEFAULT '{}'"
                        )

                    # Atomic open_loops table rebuild to widen source_type CHECK & add Zeigarnik columns
                    ol_tbl_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'open_loops'"
                    ).fetchone()
                    ol_sql = str(ol_tbl_row["sql"] or "") if ol_tbl_row is not None else ""
                    ol_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(open_loops)").fetchall()
                    }
                    if (
                        "'curiosity'" not in ol_sql
                        or "'affective_residue'" not in ol_sql
                        or not {"valence", "unresolved_tension", "rumination_count", "subvocal_seed"}.issubset(ol_cols)
                    ):
                        conn.execute("DROP TABLE IF EXISTS open_loops_new")
                        conn.execute(
                            """
                            CREATE TABLE open_loops_new (
                                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                                topic              TEXT NOT NULL,
                                context_summary    TEXT NOT NULL,
                                source_type        TEXT NOT NULL CHECK (source_type IN (
                                    'user_chat', 'focus_session', 'tutor_help', 'diary',
                                    'curiosity', 'affective_residue'
                                )),
                                source_ref_id      INTEGER NULL,
                                source_trust       TEXT NOT NULL CHECK (source_trust IN (
                                    'user_explicit', 'system_observed', 'assistant_inferred'
                                )),
                                status             TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                                    'open', 'surfaced', 'resolved', 'expired', 'dismissed'
                                )),
                                priority           INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
                                surface_count      INTEGER NOT NULL DEFAULT 0 CHECK (surface_count >= 0),
                                valence            REAL NOT NULL DEFAULT 0.0 CHECK (valence BETWEEN -1.0 AND 1.0),
                                unresolved_tension REAL NOT NULL DEFAULT 0.0 CHECK (unresolved_tension BETWEEN 0.0 AND 1.0),
                                rumination_count   INTEGER NOT NULL DEFAULT 0 CHECK (rumination_count >= 0),
                                subvocal_seed      TEXT NOT NULL DEFAULT '',
                                created_at         REAL NOT NULL,
                                last_surfaced_at   REAL NULL,
                                cooldown_until     REAL NULL,
                                resolved_at        REAL NULL
                            )
                            """
                        )
                        base_ol_cols = [
                            "id",
                            "topic",
                            "context_summary",
                            "source_type",
                            "source_ref_id",
                            "source_trust",
                            "status",
                            "priority",
                            "surface_count",
                            "created_at",
                            "last_surfaced_at",
                            "cooldown_until",
                            "resolved_at",
                        ]
                        for extra_col in ("valence", "unresolved_tension", "rumination_count", "subvocal_seed"):
                            if extra_col in ol_cols:
                                base_ol_cols.append(extra_col)
                        col_csv = ", ".join(base_ol_cols)
                        conn.execute(
                            f"INSERT INTO open_loops_new ({col_csv}) SELECT {col_csv} FROM open_loops"
                        )
                        conn.execute("DROP TABLE open_loops")
                        conn.execute("ALTER TABLE open_loops_new RENAME TO open_loops")
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_open_loops_active "
                            "ON open_loops(status, priority DESC, created_at DESC)"
                        )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_open_loops_zeigarnik "
                        "ON open_loops(status, unresolved_tension DESC, created_at DESC)"
                    )

                    # Atomic rsi_runs table rebuild to widen status CHECK & add parallel campaign/merge columns
                    rsi_tbl_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rsi_runs'"
                    ).fetchone()
                    rsi_sql = str(rsi_tbl_row["sql"] or "") if rsi_tbl_row is not None else ""
                    rsi_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(rsi_runs)").fetchall()
                    }
                    if (
                        "'queued_for_merge'" not in rsi_sql
                        or "'merging'" not in rsi_sql
                        or not {"campaign_id", "builder_backend", "merge_commit_sha", "thread_id"}.issubset(rsi_cols)
                    ):
                        conn.execute("DROP TABLE IF EXISTS rsi_runs_new")
                        conn.execute(
                            """
                            CREATE TABLE rsi_runs_new (
                                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                                created_at          TEXT NOT NULL,
                                updated_at          TEXT NOT NULL,
                                slug                TEXT NOT NULL,
                                title               TEXT NOT NULL,
                                trigger_source      TEXT NOT NULL CHECK (trigger_source IN ('self_diagnosis', 'user_request')),
                                status              TEXT NOT NULL CHECK (status IN (
                                    'queued', 'diagnosing', 'planning', 'building', 'verifying',
                                    'queued_for_merge', 'merging',
                                    'ready_to_merge', 'merged', 'rejected', 'failed', 'rolled_back', 'cancelled'
                                )),
                                proposal_json       TEXT NOT NULL,
                                agy_conversation_id TEXT NULL,
                                transcript_json     TEXT NULL,
                                worktree_path       TEXT NULL,
                                branch_name         TEXT NULL,
                                base_sha            TEXT NULL,
                                diff_stat           TEXT NULL,
                                verification_json   TEXT NULL,
                                error               TEXT NULL,
                                campaign_id         INTEGER NULL,
                                builder_backend     TEXT NOT NULL DEFAULT 'agy',
                                merge_commit_sha    TEXT NULL,
                                thread_id           TEXT NOT NULL DEFAULT 'default'
                            )
                            """
                        )
                        base_rsi_cols = [
                            "id",
                            "created_at",
                            "updated_at",
                            "slug",
                            "title",
                            "trigger_source",
                            "status",
                            "proposal_json",
                            "agy_conversation_id",
                            "transcript_json",
                            "worktree_path",
                            "branch_name",
                            "base_sha",
                            "diff_stat",
                            "verification_json",
                            "error",
                        ]
                        for extra_col in ("campaign_id", "builder_backend", "merge_commit_sha", "thread_id"):
                            if extra_col in rsi_cols:
                                base_rsi_cols.append(extra_col)
                        rsi_col_csv = ", ".join(base_rsi_cols)
                        conn.execute(
                            f"INSERT INTO rsi_runs_new ({rsi_col_csv}) SELECT {rsi_col_csv} FROM rsi_runs"
                        )
                        conn.execute("DROP TABLE rsi_runs")
                        conn.execute("ALTER TABLE rsi_runs_new RENAME TO rsi_runs")
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_rsi_runs_created ON rsi_runs(created_at DESC, id DESC)"
                        )
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_rsi_runs_status ON rsi_runs(status, updated_at DESC)"
                        )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_rsi_runs_campaign ON rsi_runs(campaign_id, id DESC)"
                    )

                    # Idempotent project_runs parallel worktree column migrations
                    pr_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(project_runs)").fetchall()
                    }
                    for col_name, col_ddl in (
                        ("batch_id", "TEXT NULL"),
                        ("worktree_path", "TEXT NULL"),
                        ("branch_name", "TEXT NULL"),
                        ("base_sha", "TEXT NULL"),
                        ("builder_backend", "TEXT NOT NULL DEFAULT 'agy'"),
                        ("verification_json", "TEXT NULL"),
                        ("merged_sha", "TEXT NULL"),
                    ):
                        if col_name not in pr_cols:
                            conn.execute(f"ALTER TABLE project_runs ADD COLUMN {col_name} {col_ddl}")

                    # Idempotent Job #1 '{' backfill
                    bad_job_rows = conn.execute(
                        """
                        SELECT id, result_markdown FROM background_jobs
                        WHERE status = 'completed'
                          AND result_summary = '{'
                          AND result_markdown LIKE '{%'
                        """
                    ).fetchall()
                    for job_row in bad_job_rows:
                        salvaged = _salvage_job_markdown_and_summary(str(job_row["result_markdown"] or ""))
                        if salvaged is not None:
                            clean_md, clean_sum = salvaged
                            conn.execute(
                                "UPDATE background_jobs SET result_markdown = ?, result_summary = ? WHERE id = ?",
                                (clean_md, clean_sum, int(job_row["id"])),
                            )

                    if "embedder_dim" in meta:
                        stored_dim = int(meta["embedder_dim"])
                        if stored_dim != dim:
                            raise ValueError(
                                f"Database embedder_dim ({stored_dim}) does not match active embedder dim ({dim})."
                            )
                    else:
                        conn.execute(
                            "INSERT INTO memory_meta(key, value) VALUES ('embedder_dim', ?)",
                            (str(dim),),
                        )

                    if "embedder_name" in meta:
                        stored_name = meta["embedder_name"]
                        if stored_name != self._embedder.name:
                            logger.warning(
                                "Database embedder_name %r differs from active embedder %r (dim=%d); "
                                "call reindex_embeddings() to rebuild vectors if needed.",
                                stored_name,
                                self._embedder.name,
                                dim,
                            )
                    else:
                        conn.execute(
                            "INSERT INTO memory_meta(key, value) VALUES ('embedder_name', ?)",
                            (self._embedder.name,),
                        )

                    if "sessions_completed" not in meta:
                        completed_cnt = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM focus_sessions WHERE status = 'completed'"
                            ).fetchone()[0]
                        )
                        conn.execute(
                            "INSERT INTO memory_meta(key, value) VALUES ('sessions_completed', ?)",
                            (str(completed_cnt),),
                        )
                    if "distractions_caught" not in meta:
                        distract_sum = int(
                            conn.execute(
                                "SELECT COALESCE(SUM(distraction_count), 0) FROM focus_sessions"
                            ).fetchone()[0]
                        )
                        conn.execute(
                            "INSERT INTO memory_meta(key, value) VALUES ('distractions_caught', ?)",
                            (str(distract_sum),),
                        )
                    for stat_key in ("days_active", "late_nights_shared", "total_chats"):
                        conn.execute(
                            "INSERT OR IGNORE INTO memory_meta(key, value) VALUES (?, '0')",
                            (stat_key,),
                        )

                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS scheduled_tasks (
                            id               INTEGER PRIMARY KEY AUTOINCREMENT,
                            created_at       TEXT NOT NULL,
                            updated_at       TEXT NOT NULL,
                            name             TEXT NOT NULL,
                            prompt           TEXT NOT NULL,
                            schedule_kind    TEXT NOT NULL CHECK (schedule_kind IN ('once', 'interval', 'daily')),
                            interval_seconds INTEGER NULL,
                            daily_time_local TEXT NULL,
                            next_run_at      TEXT NOT NULL,
                            last_run_at      TEXT NULL,
                            last_result      TEXT NOT NULL DEFAULT '',
                            enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                            run_count        INTEGER NOT NULL DEFAULT 0
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_enabled_next ON scheduled_tasks(enabled, next_run_at ASC)"
                    )

                    # Idempotent migration: widen background_jobs.job_type CHECK to include 'agent_task'
                    bg_sql_row = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='background_jobs'"
                    ).fetchone()
                    if bg_sql_row and "'agent_task'" not in str(bg_sql_row[0] or ""):
                        conn.execute(
                            """
                            CREATE TABLE background_jobs_new (
                                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                                created_at       TEXT NOT NULL,
                                updated_at       TEXT NOT NULL,
                                run_after        TEXT NOT NULL,
                                job_type         TEXT NOT NULL CHECK (job_type IN (
                                    'repo_diff_audit', 'study_notes_quiz', 'episodic_digest', 'custom_research_brief', 'agent_task'
                                )),
                                priority         TEXT NOT NULL DEFAULT 'offpeak' CHECK (priority IN ('now', 'offpeak')),
                                status           TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                                    'queued', 'running', 'completed', 'failed', 'cancelled'
                                )),
                                payload_json     TEXT NOT NULL DEFAULT '{}',
                                result_summary   TEXT NOT NULL DEFAULT '',
                                result_markdown  TEXT NOT NULL DEFAULT '',
                                error            TEXT NOT NULL DEFAULT '',
                                token_usage_json TEXT NOT NULL DEFAULT '{}',
                                notified         INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1)),
                                retry_count      INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0)
                            )
                            """
                        )
                        conn.execute("INSERT INTO background_jobs_new SELECT * FROM background_jobs")
                        conn.execute("DROP TABLE background_jobs")
                        conn.execute("ALTER TABLE background_jobs_new RENAME TO background_jobs")
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_background_jobs_status_run_after ON background_jobs(status, run_after ASC, id ASC)"
                        )

                    # v6 schema: multi-thread Workbench conversations, artifacts, and event automations
                    for ddl in (
                        """
                        CREATE TABLE IF NOT EXISTS chat_threads (
                            id                  TEXT PRIMARY KEY,
                            title               TEXT NOT NULL DEFAULT 'New Chat',
                            workspace_path      TEXT NOT NULL DEFAULT '',
                            trust_mode          TEXT NOT NULL DEFAULT 'full_auto',
                            pinned              INTEGER NOT NULL DEFAULT 0,
                            summary_md          TEXT NOT NULL DEFAULT '',
                            summarized_up_to_id INTEGER NOT NULL DEFAULT 0,
                            created_at          TEXT NOT NULL,
                            updated_at          TEXT NOT NULL
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_chat_threads_updated
                            ON chat_threads(pinned DESC, updated_at DESC)
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS thread_messages (
                            id              INTEGER PRIMARY KEY AUTOINCREMENT,
                            thread_id       TEXT NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
                            role            TEXT NOT NULL,
                            content         TEXT NOT NULL,
                            pose            TEXT NOT NULL DEFAULT '',
                            mood            TEXT NOT NULL DEFAULT '',
                            subvocal        TEXT NOT NULL DEFAULT '',
                            source          TEXT NOT NULL DEFAULT 'chat',
                            provider        TEXT NOT NULL DEFAULT '',
                            model           TEXT NOT NULL DEFAULT '',
                            used_vision     INTEGER NOT NULL DEFAULT 0,
                            tool_traces_json TEXT NOT NULL DEFAULT '[]',
                            attachments_json TEXT NOT NULL DEFAULT '[]',
                            shade_meta_json TEXT NOT NULL DEFAULT '',
                            created_at      TEXT NOT NULL
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_thread_messages_thread
                            ON thread_messages(thread_id, created_at ASC, id ASC)
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS thread_artifacts (
                            id              INTEGER PRIMARY KEY AUTOINCREMENT,
                            thread_id       TEXT NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
                            message_id      INTEGER,
                            kind            TEXT NOT NULL DEFAULT 'code',
                            title           TEXT NOT NULL DEFAULT '',
                            language        TEXT NOT NULL DEFAULT '',
                            file_path       TEXT NOT NULL DEFAULT '',
                            content         TEXT NOT NULL DEFAULT '',
                            metadata_json   TEXT NOT NULL DEFAULT '{}',
                            created_at      TEXT NOT NULL
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_thread_artifacts_thread
                            ON thread_artifacts(thread_id, created_at DESC, id DESC)
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS automations (
                            id              INTEGER PRIMARY KEY AUTOINCREMENT,
                            name            TEXT NOT NULL,
                            trigger_type    TEXT NOT NULL,
                            trigger_config  TEXT NOT NULL DEFAULT '{}',
                            action_prompt   TEXT NOT NULL,
                            enabled         INTEGER NOT NULL DEFAULT 1,
                            last_run_at     TEXT NOT NULL DEFAULT '',
                            last_status     TEXT NOT NULL DEFAULT '',
                            last_output     TEXT NOT NULL DEFAULT '',
                            run_count       INTEGER NOT NULL DEFAULT 0,
                            created_at      TEXT NOT NULL,
                            updated_at      TEXT NOT NULL
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_automations_enabled
                            ON automations(enabled, id ASC)
                        """,
                    ):
                        conn.execute(ddl)
                    now_v6 = _format_utc_iso(_to_utc_datetime(None, self._clock))
                    # v7 idempotent thread compaction & FTS5 search upgrades
                    thr_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(chat_threads)").fetchall()
                    }
                    if "summary_md" not in thr_cols:
                        conn.execute("ALTER TABLE chat_threads ADD COLUMN summary_md TEXT NOT NULL DEFAULT ''")
                    if "summarized_up_to_id" not in thr_cols:
                        conn.execute("ALTER TABLE chat_threads ADD COLUMN summarized_up_to_id INTEGER NOT NULL DEFAULT 0")
                    tm_cols = {
                        str(r["name"])
                        for r in conn.execute("PRAGMA table_info(thread_messages)").fetchall()
                    }
                    if "shade_meta_json" not in tm_cols:
                        conn.execute("ALTER TABLE thread_messages ADD COLUMN shade_meta_json TEXT NOT NULL DEFAULT ''")

                    tm_fts_existed = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_messages_fts'"
                    ).fetchone() is not None
                    for fts_ddl in (
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS thread_messages_fts USING fts5(
                            content,
                            thread_id UNINDEXED,
                            role UNINDEXED,
                            content='thread_messages',
                            content_rowid='id',
                            tokenize="porter unicode61 tokenchars '_-./'"
                        )
                        """,
                        """
                        CREATE TRIGGER IF NOT EXISTS thread_messages_ai AFTER INSERT ON thread_messages BEGIN
                            INSERT INTO thread_messages_fts(rowid, content, thread_id, role)
                            VALUES (new.id, new.content, new.thread_id, new.role);
                        END
                        """,
                        """
                        CREATE TRIGGER IF NOT EXISTS thread_messages_ad AFTER DELETE ON thread_messages BEGIN
                            INSERT INTO thread_messages_fts(thread_messages_fts, rowid, content, thread_id, role)
                            VALUES ('delete', old.id, old.content, old.thread_id, old.role);
                        END
                        """,
                        """
                        CREATE TRIGGER IF NOT EXISTS thread_messages_au AFTER UPDATE OF content ON thread_messages BEGIN
                            INSERT INTO thread_messages_fts(thread_messages_fts, rowid, content, thread_id, role)
                            VALUES ('delete', old.id, old.content, old.thread_id, old.role);
                            INSERT INTO thread_messages_fts(rowid, content, thread_id, role)
                            VALUES (new.id, new.content, new.thread_id, new.role);
                        END
                        """,
                    ):
                        conn.execute(fts_ddl)
                    if not tm_fts_existed:
                        conn.execute("INSERT INTO thread_messages_fts(thread_messages_fts) VALUES('rebuild')")

                    ed_fts_existed = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='episodic_diary_fts'"
                    ).fetchone() is not None
                    for fts_ddl in (
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS episodic_diary_fts USING fts5(
                            entry_text,
                            highlights_json,
                            diary_date UNINDEXED,
                            content='episodic_diary',
                            content_rowid='id',
                            tokenize="porter unicode61 tokenchars '_-./'"
                        )
                        """,
                        """
                        CREATE TRIGGER IF NOT EXISTS episodic_diary_ai AFTER INSERT ON episodic_diary BEGIN
                            INSERT INTO episodic_diary_fts(rowid, entry_text, highlights_json, diary_date)
                            VALUES (new.id, new.entry_text, new.highlights_json, new.diary_date);
                        END
                        """,
                        """
                        CREATE TRIGGER IF NOT EXISTS episodic_diary_ad AFTER DELETE ON episodic_diary BEGIN
                            INSERT INTO episodic_diary_fts(episodic_diary_fts, rowid, entry_text, highlights_json, diary_date)
                            VALUES ('delete', old.id, old.entry_text, old.highlights_json, old.diary_date);
                        END
                        """,
                        """
                        CREATE TRIGGER IF NOT EXISTS episodic_diary_au AFTER UPDATE OF entry_text, highlights_json ON episodic_diary BEGIN
                            INSERT INTO episodic_diary_fts(episodic_diary_fts, rowid, entry_text, highlights_json, diary_date)
                            VALUES ('delete', old.id, old.entry_text, old.highlights_json, old.diary_date);
                            INSERT INTO episodic_diary_fts(rowid, entry_text, highlights_json, diary_date)
                            VALUES (new.id, new.entry_text, new.highlights_json, new.diary_date);
                        END
                        """,
                    ):
                        conn.execute(fts_ddl)
                    if not ed_fts_existed:
                        conn.execute("INSERT INTO episodic_diary_fts(episodic_diary_fts) VALUES('rebuild')")

                    conn.execute(
                        """
                        INSERT OR IGNORE INTO chat_threads (
                            id, title, workspace_path, trust_mode, pinned, created_at, updated_at
                        ) VALUES ('default', 'Main Chat', '', 'full_auto', 1, ?, ?)
                        """,
                        (now_v6, now_v6),
                    )
                    # Non-destructive one-time migration of legacy chat_messages into default thread
                    tm_count = int(conn.execute("SELECT COUNT(*) FROM thread_messages").fetchone()[0])
                    if tm_count == 0:
                        legacy_rows = conn.execute(
                            """
                            SELECT role, content, pose, mood, source, provider, model, used_vision, created_at
                            FROM chat_messages
                            ORDER BY created_at ASC, id ASC
                            """
                        ).fetchall()
                        for lr in legacy_rows:
                            conn.execute(
                                """
                                INSERT INTO thread_messages (
                                    thread_id, role, content, pose, mood, subvocal, source,
                                    provider, model, used_vision, tool_traces_json, attachments_json, created_at
                                ) VALUES ('default', ?, ?, ?, ?, '', ?, ?, ?, ?, '[]', '[]', ?)
                                """,
                                (
                                    str(lr["role"]),
                                    str(lr["content"]),
                                    str(lr["pose"] or ""),
                                    str(lr["mood"] or ""),
                                    str(lr["source"] or "chat"),
                                    str(lr["provider"] or ""),
                                    str(lr["model"] or ""),
                                    int(lr["used_vision"] or 0),
                                    str(lr["created_at"] or now_v6),
                                ),
                            )
                        if not legacy_rows:
                            legacy_turns = conn.execute(
                                """
                                SELECT role, content, pose, used_vision, source_trust, subvocal, created_at
                                FROM chat_turns
                                ORDER BY created_at ASC, id ASC
                                """
                            ).fetchall()
                            for lt in legacy_turns:
                                conn.execute(
                                    """
                                    INSERT INTO thread_messages (
                                        thread_id, role, content, pose, mood, subvocal, source,
                                        provider, model, used_vision, tool_traces_json, attachments_json, created_at
                                    ) VALUES ('default', ?, ?, ?, '', ?, ?, '', '', ?, '[]', '[]', ?)
                                    """,
                                    (
                                        str(lt["role"]),
                                        str(lt["content"]),
                                        str(lt["pose"] or ""),
                                        str(lt["subvocal"] or ""),
                                        str(lt["source_trust"] or "user_explicit"),
                                        int(lt["used_vision"] or 0),
                                        str(lt["created_at"] or now_v6),
                                    ),
                                )
                    conn.execute(
                        "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('schema_version', '7')"
                    )
            except BaseException:
                if opened_here:
                    self.close()
                raise

    def close(self) -> None:
        with self._read_conns_lock:
            readers = list(self._read_conns)
            self._read_conns.clear()
        for rconn in readers:
            try:
                rconn.close()
            except sqlite3.Error:
                pass
        self._read_local = threading.local()
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def pragma_status(self) -> dict[str, Any]:
        with self._lock:
            conn = self._require_conn()
            return {
                "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "synchronous": int(conn.execute("PRAGMA synchronous").fetchone()[0]),
                "foreign_keys": int(conn.execute("PRAGMA foreign_keys").fetchone()[0]),
                "busy_timeout": int(conn.execute("PRAGMA busy_timeout").fetchone()[0]),
                "temp_store": int(conn.execute("PRAGMA temp_store").fetchone()[0]),
            }

    def reindex_embeddings(self) -> int:
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute("SELECT id, content FROM memories ORDER BY id ASC").fetchall()
        ids = [int(r["id"]) for r in rows]
        contents = [str(r["content"]) for r in rows]
        vectors = self._embedder.embed_batch(contents) if contents else []

        with self._write_tx() as conn:
            conn.execute("DELETE FROM vec_memories")
            for mem_id, vec in zip(ids, vectors, strict=True):
                conn.execute(
                    "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                    (mem_id, sqlite_vec.serialize_float32(vec)),
                )
            conn.execute(
                "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('embedder_name', ?)",
                (self._embedder.name,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('embedder_dim', ?)",
                (str(self._embedder.dim),),
            )
        return len(ids)

    def add_memory(
        self,
        category: str,
        content: str,
        *,
        provenance: str = "user_explicit",
        importance: int = 5,
        now: float | None = None,
        pending_followup: int | bool = 0,
        metadata: Mapping[str, Any] | str | None = None,
        valence: float = 0.0,
        arousal: float = 0.35,
        cortisol_stamp: float = 0.20,
        attachment_salience: float = 0.0,
        unresolved_tension: float = 0.0,
        pinned: bool = False,
        scope: str = "global",
        entity_tags: Sequence[str] | str | None = None,
    ) -> MemoryRecord:
        clean_content = str(content).strip()
        if not clean_content:
            raise ValueError("Memory content must not be empty.")
        if isinstance(importance, bool) or not isinstance(importance, int) or not (1 <= importance <= 10):
            raise ValueError(f"importance must be an integer between 1 and 10, got {importance!r}")

        cat, prov = self._validate_provenance_and_category(category, provenance)
        ts = float(self._clock() if now is None else now)
        pending_int = 1 if bool(pending_followup) else 0
        pinned_int = 1 if bool(pinned) else 0
        norm_scope = _normalize_scope(scope)
        norm_tags = _normalize_entity_tags(entity_tags)
        tags_json = json.dumps(list(norm_tags), ensure_ascii=False)
        meta_json = _serialize_metadata(metadata)
        val_c = max(-1.0, min(1.0, float(valence) if math.isfinite(float(valence)) else 0.0))
        aro_c = max(0.0, min(1.0, float(arousal) if math.isfinite(float(arousal)) else 0.35))
        cort_c = max(0.0, min(1.0, float(cortisol_stamp) if math.isfinite(float(cortisol_stamp)) else 0.20))
        att_c = max(0.0, min(1.0, float(attachment_salience) if math.isfinite(float(attachment_salience)) else 0.0))
        tens_c = max(0.0, min(1.0, float(unresolved_tension) if math.isfinite(float(unresolved_tension)) else 0.0))
        vec = self._embedder.embed(clean_content)
        serialized_vec = sqlite_vec.serialize_float32(vec)

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO memories (
                    category, content, provenance, importance,
                    created_at, last_accessed_at, valid_from, valid_to,
                    superseded_by, is_deleted, pending_followup, metadata,
                    valence, arousal, cortisol_stamp, attachment_salience, unresolved_tension,
                    pinned, scope, entity_tags, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cat,
                    clean_content,
                    prov,
                    importance,
                    ts,
                    ts,
                    ts,
                    pending_int,
                    meta_json,
                    val_c,
                    aro_c,
                    cort_c,
                    att_c,
                    tens_c,
                    pinned_int,
                    norm_scope,
                    tags_json,
                    ts,
                ),
            )
            mem_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                (mem_id, serialized_vec),
            )
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        return _row_to_memory_record(row)

    def get_memory(self, memory_id: int) -> MemoryRecord | None:
        with self._read_ctx() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
        return _row_to_memory_record(row) if row is not None else None

    def update_memory(
        self,
        memory_id: int,
        *,
        content: str | None = None,
        category: str | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
        scope: str | None = None,
        entity_tags: Sequence[str] | str | None = None,
        metadata: Mapping[str, Any] | str | None = None,
        now: float | None = None,
    ) -> MemoryRecord | None:
        """Update a memory record in place, atomically keeping FTS5 and vec_memories in sync."""
        mid = int(memory_id)
        ts = float(self._clock() if now is None else now)
        new_content: str | None = None
        serialized_vec: bytes | None = None
        if content is not None:
            new_content = str(content).strip()
            if not new_content:
                raise ValueError("Memory content must not be empty.")
            serialized_vec = sqlite_vec.serialize_float32(self._embedder.embed(new_content))
        if category is not None:
            cat = _normalize_category(category)
            if cat not in MEMORY_CATEGORIES:
                raise ValueError(f"Unknown memory category: {category!r}")
        else:
            cat = None
        if importance is not None and (
            isinstance(importance, bool) or not isinstance(importance, int) or not (1 <= importance <= 10)
        ):
            raise ValueError(f"importance must be an integer between 1 and 10, got {importance!r}")

        with self._write_tx() as conn:
            existing = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            if existing is None:
                return None
            sets: list[str] = ["updated_at = ?"]
            params: list[Any] = [ts]
            if new_content is not None:
                sets.append("content = ?")
                params.append(new_content)
            if cat is not None:
                sets.append("category = ?")
                params.append(cat)
            if importance is not None:
                sets.append("importance = ?")
                params.append(importance)
            if pinned is not None:
                sets.append("pinned = ?")
                params.append(1 if bool(pinned) else 0)
            if scope is not None:
                sets.append("scope = ?")
                params.append(_normalize_scope(scope))
            if entity_tags is not None:
                sets.append("entity_tags = ?")
                params.append(json.dumps(list(_normalize_entity_tags(entity_tags)), ensure_ascii=False))
            if metadata is not None:
                sets.append("metadata = ?")
                params.append(_serialize_metadata(metadata))
            params.append(mid)
            conn.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", params)
            if serialized_vec is not None:
                conn.execute("DELETE FROM vec_memories WHERE memory_id = ?", (mid,))
                conn.execute(
                    "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                    (mid, serialized_vec),
                )
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        return _row_to_memory_record(row) if row is not None else None

    def pin_memory(self, memory_id: int, pinned: bool = True) -> bool:
        """Toggle the pinned flag on an active memory."""
        ts = float(self._clock())
        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE memories SET pinned = ?, updated_at = ? WHERE id = ? AND is_deleted = 0",
                (1 if bool(pinned) else 0, ts, int(memory_id)),
            )
            return cur.rowcount > 0

    def find_similar_memories(
        self,
        content: str,
        *,
        max_distance: float = 0.25,
        limit: int = 5,
        categories: Sequence[str] | str | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        """Fast sqlite-vec KNN deduplication lookup returning (record, cosine_distance)."""
        clean = str(content or "").strip()
        eff_limit = max(0, int(limit))
        if not clean or eff_limit <= 0:
            return []
        threshold = _validate_max_vec_distance(max_distance)
        cat_list = _normalize_categories_filter(categories)
        if cat_list == []:
            return []
        q_vec = self._embedder.embed(clean)
        q_norm_sq = sum(float(v) * float(v) for v in q_vec)
        if not q_vec or not math.isfinite(q_norm_sq) or q_norm_sq <= 1e-12:
            return []
        q_bytes = sqlite_vec.serialize_float32(q_vec)

        filter_clauses = ["m.is_deleted = 0", "m.valid_to IS NULL", "m.provenance != 'external_untrusted'"]
        filter_params: list[Any] = []
        if cat_list is not None:
            placeholders = ",".join("?" for _ in cat_list)
            filter_clauses.append(f"m.category IN ({placeholders})")
            filter_params.extend(cat_list)
        filter_sql = " AND ".join(filter_clauses)

        with self._read_ctx() as conn:
            try:
                total_vec = int(conn.execute("SELECT COUNT(*) FROM vec_memories_rowids").fetchone()[0])
            except sqlite3.OperationalError:
                total_vec = int(conn.execute("SELECT COUNT(*) FROM vec_memories").fetchone()[0])
            if total_vec <= 0:
                return []
            k = min(max(eff_limit * 4, 20), total_vec, _SQLITE_VEC_MAX_K)
            rows = conn.execute(
                f"SELECT m.*, v.distance AS distance "
                f"FROM vec_memories v JOIN memories m ON m.id = v.memory_id "
                f"WHERE v.embedding MATCH ? AND k = ? AND {filter_sql} "
                f"ORDER BY v.distance ASC",
                [q_bytes, k, *filter_params],
            ).fetchall()
        out: list[tuple[MemoryRecord, float]] = []
        for r in rows:
            dist = r["distance"]
            if dist is None or not math.isfinite(float(dist)) or float(dist) > threshold:
                continue
            out.append((_row_to_memory_record(r), float(dist)))
            if len(out) >= eff_limit:
                break
        return out

    def list_memories(
        self,
        *,
        categories: Sequence[str] | str | None = None,
        include_history: bool = False,
        include_deleted: bool = False,
        limit: int = 200,
        offset: int = 0,
    ) -> list[MemoryRecord]:
        cat_list = _normalize_categories_filter(categories)
        if cat_list == [] or int(limit) <= 0:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if not include_deleted:
            clauses.append("is_deleted = 0")
        if not include_history:
            clauses.append("valid_to IS NULL")
        if cat_list is not None:
            placeholders = ",".join("?" for _ in cat_list)
            clauses.append(f"category IN ({placeholders})")
            params.extend(cat_list)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM memories {where_sql} "
            "ORDER BY pinned DESC, importance DESC, created_at DESC, id DESC LIMIT ? OFFSET ?"
        )
        params.extend([int(limit), max(0, int(offset))])

        with self._read_ctx() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_memory_record(r) for r in rows]

    def list_active_memories(
        self,
        *,
        limit: int = 80,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """JSON-ready list of active memories (used by web_server and tools)."""
        cats = [category] if (category and str(category).strip().lower() != "all") else None
        return [r.to_dict() for r in self.list_memories(categories=cats, limit=limit)]

    def search_memories(self, query: str, *, limit: int = 40) -> list[dict[str, Any]]:
        """JSON-ready hybrid memory search results (used by web_server)."""
        hits = self.retrieve_on_demand(query, limit=limit, touch_accessed=False)
        out: list[dict[str, Any]] = []
        for h in hits:
            d = h.memory.to_dict()
            d["score"] = round(float(h.score), 4)
            out.append(d)
        return out

    def list_diary_entries(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """Alias for list_episodic_diary (used by web_server)."""
        return self.list_episodic_diary(limit=limit)

    def list_activity_log(self, *, days: int | None = 14, limit: int = 60) -> list[dict[str, Any]]:
        """Alias for get_activity_log (used by web_server)."""
        return self.get_activity_log(days=days, limit=limit)

    def synthesize_profile_block(
        self,
        *,
        workspace_path: str = "",
        max_items: int = 16,
    ) -> str:
        """Synthesize a crisp prompt block of pinned & high-importance user/workspace memories."""
        eff_max = max(0, int(max_items))
        if eff_max <= 0:
            return ""
        ws_norm = _normalize_scope(f"workspace:{workspace_path}") if str(workspace_path or "").strip() else ""
        with self._read_ctx() as conn:
            if ws_norm and ws_norm != "global":
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE is_deleted = 0 AND valid_to IS NULL
                      AND provenance != 'external_untrusted'
                      AND category != 'session_logs'
                      AND (scope = 'global' OR scope = ? OR pinned = 1)
                    ORDER BY pinned DESC,
                             CASE WHEN scope = ? THEN 0 ELSE 1 END ASC,
                             importance DESC,
                             created_at DESC
                    LIMIT ?
                    """,
                    (ws_norm, ws_norm, eff_max),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE is_deleted = 0 AND valid_to IS NULL
                      AND provenance != 'external_untrusted'
                      AND category != 'session_logs'
                      AND (pinned = 1 OR (scope = 'global' AND importance >= 6))
                    ORDER BY pinned DESC, importance DESC, created_at DESC
                    LIMIT ?
                    """,
                    (eff_max,),
                ).fetchall()
        if not rows:
            return ""
        lines: list[str] = ["[USER & WORKSPACE PROFILE]"]
        for r in rows:
            pin_mark = "★ " if r["pinned"] else ""
            cat = str(r["category"])
            content = " ".join(str(r["content"]).split())[:220]
            scope_val = str(r["scope"] or "global")
            scope_tag = f" ({scope_val})" if scope_val != "global" else ""
            lines.append(f"- {pin_mark}[{cat}{scope_tag}] {content}")
        return "\n".join(lines)

    def search_all_memory(
        self,
        query: str,
        *,
        scope: str = "all",
        category: str | None = None,
        workspace_path: str = "",
        limit: int = 10,
    ) -> dict[str, list[dict[str, Any]]]:
        """Unified search across structured memories, chat threads (FTS5), and episodic diary (FTS5)."""
        clean_q, tokens = extract_retrieval_query(query)
        eff_limit = max(1, min(50, int(limit)))
        eff_scope = str(scope or "all").strip().lower()
        results: dict[str, list[dict[str, Any]]] = {
            "memories": [],
            "threads": [],
            "diary": [],
        }
        if not clean_q and not tokens:
            return results

        if eff_scope in ("all", "memories", "memory"):
            cats = [category] if (category and str(category).strip().lower() != "all") else None
            mem_hits = self.retrieve_on_demand(
                query,
                categories=cats,
                workspace_path=workspace_path,
                limit=eff_limit,
                touch_accessed=False,
            )
            results["memories"] = [
                {**h.memory.to_dict(), "score": round(float(h.score), 4)}
                for h in mem_hits
            ]

        fts_expr = " OR ".join(f'"{tok}"' for tok in tokens) if tokens else ""
        if fts_expr and eff_scope in ("all", "threads", "chats"):
            with self._read_ctx() as conn:
                try:
                    t_rows = conn.execute(
                        """
                        SELECT tm.id, tm.thread_id, t.title AS thread_title, tm.role,
                               tm.content, tm.created_at, bm25(thread_messages_fts) AS score
                        FROM thread_messages_fts
                        JOIN thread_messages tm ON tm.id = thread_messages_fts.rowid
                        LEFT JOIN chat_threads t ON t.id = tm.thread_id
                        WHERE thread_messages_fts MATCH ?
                        ORDER BY score ASC, tm.id DESC
                        LIMIT ?
                        """,
                        (fts_expr, eff_limit),
                    ).fetchall()
                    results["threads"] = [
                        {
                            "message_id": int(r["id"]),
                            "thread_id": str(r["thread_id"]),
                            "thread_title": str(r["thread_title"] or r["thread_id"]),
                            "role": str(r["role"]),
                            "snippet": str(r["content"])[:280],
                            "created_at": _normalize_iso_ts(r["created_at"], self._clock),
                        }
                        for r in t_rows
                    ]
                except sqlite3.OperationalError:
                    results["threads"] = []

        if fts_expr and eff_scope in ("all", "diary", "journal"):
            with self._read_ctx() as conn:
                try:
                    d_rows = conn.execute(
                        """
                        SELECT ed.id, ed.diary_date, ed.entry_text, ed.highlights_json,
                               bm25(episodic_diary_fts) AS score
                        FROM episodic_diary_fts
                        JOIN episodic_diary ed ON ed.id = episodic_diary_fts.rowid
                        WHERE episodic_diary_fts MATCH ?
                        ORDER BY score ASC, ed.diary_date DESC
                        LIMIT ?
                        """,
                        (fts_expr, eff_limit),
                    ).fetchall()
                    results["diary"] = [
                        {
                            "id": int(r["id"]),
                            "diary_date": str(r["diary_date"]),
                            "entry_text": str(r["entry_text"])[:320],
                            "highlights": json.loads(str(r["highlights_json"] or "[]")),
                        }
                        for r in d_rows
                    ]
                except (sqlite3.OperationalError, json.JSONDecodeError):
                    results["diary"] = []

        return results

    def list_active_compact(
        self,
        limit: int = 30,
        *,
        categories: Sequence[str] | str | None = None,
    ) -> list[tuple[int, str, str]]:
        """Return active (id, category, content) rows prioritized for management turns."""
        cat_list = _normalize_categories_filter(categories)
        if cat_list == [] or int(limit) <= 0:
            return []

        clauses = ["is_deleted = 0", "valid_to IS NULL", "provenance != 'external_untrusted'"]
        params: list[Any] = []
        if cat_list is not None:
            placeholders = ",".join("?" for _ in cat_list)
            clauses.append(f"category IN ({placeholders})")
            params.extend(cat_list)

        where_sql = " AND ".join(clauses)
        sql = (
            f"SELECT id, category, content FROM memories WHERE {where_sql} "
            "ORDER BY "
            "pinned DESC, "
            "CASE category "
            "WHEN 'facts' THEN 0 "
            "WHEN 'preferences' THEN 1 "
            "WHEN 'goals' THEN 2 "
            "WHEN 'projects' THEN 3 "
            "WHEN 'decisions' THEN 4 "
            "WHEN 'entities' THEN 5 "
            "WHEN 'workflows' THEN 6 "
            "WHEN 'habits' THEN 7 "
            "WHEN 'running_jokes' THEN 8 "
            "ELSE 9 END ASC, "
            "importance DESC, created_at DESC, id DESC LIMIT ?"
        )
        params.append(int(limit))

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [(int(r["id"]), str(r["category"]), str(r["content"])) for r in rows]

    def count_active_memories(self) -> int:
        """Return total count of active (non-deleted, current) memories."""
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE is_deleted = 0 AND valid_to IS NULL"
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def supersede_memory(
        self,
        old_id: int,
        new_content: str,
        *,
        provenance: str = "user_explicit",
        importance: int | None = None,
        now: float | None = None,
    ) -> MemoryRecord:
        clean_content = str(new_content).strip()
        if not clean_content:
            raise ValueError("Replacement memory content must not be empty.")
        if importance is not None and (
            isinstance(importance, bool) or not isinstance(importance, int) or not (1 <= importance <= 10)
        ):
            raise ValueError(f"importance must be an integer between 1 and 10, got {importance!r}")

        ts = float(self._clock() if now is None else now)
        vec = self._embedder.embed(clean_content)
        serialized_vec = sqlite_vec.serialize_float32(vec)

        with self._write_tx() as conn:
            old_row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(old_id),)).fetchone()
            if old_row is None:
                raise LookupError(f"Memory {old_id} not found.")
            old = _row_to_memory_record(old_row)
            if old.is_deleted:
                raise ValueError(f"Cannot supersede deleted memory {old_id}.")
            if old.valid_to is not None:
                raise ValueError(
                    f"Memory {old_id} has already been superseded (valid_to={old.valid_to})."
                )

            cat, prov = self._validate_provenance_and_category(old.category, provenance)
            eff_importance = old.importance if importance is None else importance

            cur = conn.execute(
                """
                INSERT INTO memories (
                    category, content, provenance, importance,
                    created_at, last_accessed_at, valid_from, valid_to,
                    superseded_by, is_deleted
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0)
                """,
                (cat, clean_content, prov, eff_importance, ts, ts, ts),
            )
            new_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                (new_id, serialized_vec),
            )
            conn.execute(
                "UPDATE memories SET valid_to = ?, superseded_by = ?, pending_followup = 0 WHERE id = ?",
                (ts, new_id, old.id),
            )
            new_row = conn.execute("SELECT * FROM memories WHERE id = ?", (new_id,)).fetchone()
        return _row_to_memory_record(new_row)

    def forget_memory(self, memory_id: int, *, now: float | None = None) -> bool:
        ts = float(self._clock() if now is None else now)
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE memories
                SET is_deleted = 1, valid_to = COALESCE(valid_to, ?), pending_followup = 0
                WHERE id = ? AND is_deleted = 0
                """,
                (ts, int(memory_id)),
            )
            return cur.rowcount > 0

    def restore_memory(self, memory_id: int) -> bool:
        mid = int(memory_id)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT id, category, content, is_deleted, superseded_by FROM memories WHERE id = ?",
                (mid,),
            ).fetchone()
        if row is None or int(row["is_deleted"]) != 1 or row["superseded_by"] is not None:
            return False

        cached_content = str(row["content"])
        serialized_vec = sqlite_vec.serialize_float32(self._embedder.embed(cached_content))

        with self._write_tx() as conn:
            cur_row = conn.execute(
                "SELECT id, category, content, is_deleted, superseded_by FROM memories WHERE id = ?",
                (mid,),
            ).fetchone()
            if cur_row is None or int(cur_row["is_deleted"]) != 1 or cur_row["superseded_by"] is not None:
                return False

            cur_content = str(cur_row["content"])
            cur_category = str(cur_row["category"])
            if cur_content != cached_content:
                serialized_vec = sqlite_vec.serialize_float32(self._embedder.embed(cur_content))

            # Updating content/category alongside is_deleted/valid_to fires memories_au to re-sync FTS5 cleanly.
            cur = conn.execute(
                """
                UPDATE memories
                SET is_deleted = 0, valid_to = NULL, content = ?, category = ?
                WHERE id = ? AND is_deleted = 1 AND superseded_by IS NULL
                """,
                (cur_content, cur_category, mid),
            )
            if cur.rowcount <= 0:
                return False
            conn.execute("DELETE FROM vec_memories WHERE memory_id = ?", (mid,))
            conn.execute(
                "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                (mid, serialized_vec),
            )
            return True

    def log_activity(
        self,
        action_type: str,
        summary: str,
        *,
        target_ids: Sequence[int] | None = None,
        trigger_source: str = "user_chat",
        source_trust: str = "system_observed",
        now: float | int | datetime | str | None = None,
    ) -> int:
        act = str(action_type).strip().lower()
        if act not in ACTIVITY_ACTION_TYPES:
            raise ValueError(f"Unknown activity action_type: {action_type!r}")
        src = str(trigger_source).strip().lower()
        if src not in ACTIVITY_TRIGGER_SOURCES:
            raise ValueError(f"Unknown activity trigger_source: {trigger_source!r}")
        trust = str(source_trust).strip().lower()
        if trust not in VALID_ACTIVITY_TRUSTS:
            raise ValueError(f"Unknown activity source_trust: {source_trust!r}")
        clean_summary = _normalize_activity_summary(summary, max_len=240)
        if not clean_summary:
            raise ValueError("Activity summary must not be empty.")

        norm_ids = _normalize_target_ids(target_ids)
        target_json = json.dumps(norm_ids, separators=(",", ":")) if norm_ids is not None else None
        created_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO assistant_activity_log (
                    created_at, action_type, summary, target_ids, trigger_source, source_trust
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (created_iso, act, clean_summary, target_json, src, trust),
            )
            row_id = int(cur.lastrowid)
            conn.execute(
                """
                DELETE FROM assistant_activity_log
                WHERE id NOT IN (
                    SELECT id FROM assistant_activity_log
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                )
                """,
                (self._activity_log_max_rows,),
            )
        return row_id

    def get_activity_log(
        self,
        *,
        since_hours: float | None = None,
        days: float | int | None = None,
        action_types: Sequence[str] | str | None = None,
        exclude_untrusted: bool = False,
        limit: int = 20,
        now: float | int | datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        eff_limit = int(limit)
        if eff_limit <= 0:
            return []

        if action_types is None:
            act_list: list[str] | None = None
        elif isinstance(action_types, str):
            norm = action_types.strip().lower()
            act_list = [norm] if norm else []
        else:
            act_list = [str(a).strip().lower() for a in action_types if str(a).strip()]
        if act_list == []:
            return []

        clauses: list[str] = []
        params: list[Any] = []

        cutoffs: list[datetime] = []
        if since_hours is not None or days is not None:
            now_utc = _to_utc_datetime(now, self._clock)
            if since_hours is not None:
                cutoffs.append(now_utc - timedelta(hours=max(0.0, float(since_hours))))
            if days is not None:
                cutoffs.append(now_utc - timedelta(days=max(0.0, float(days))))
        if cutoffs:
            clauses.append("created_at >= ?")
            params.append(_format_utc_iso(max(cutoffs)))

        if act_list is not None:
            placeholders = ",".join("?" for _ in act_list)
            clauses.append(f"action_type IN ({placeholders})")
            params.extend(act_list)

        if exclude_untrusted:
            clauses.append("source_trust != 'external_untrusted'")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT id, created_at, action_type, summary, target_ids, trigger_source, source_trust "
            f"FROM assistant_activity_log {where_sql} "
            "ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_activity_dict(r) for r in rows]

    def list_pending_followups(self, *, limit: int = 10) -> list[MemoryRecord]:
        if int(limit) <= 0:
            return []
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM memories
                WHERE pending_followup = 1 AND is_deleted = 0 AND valid_to IS NULL
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [_row_to_memory_record(r) for r in rows]

    def clear_pending_followup(self, memory_id: int) -> bool:
        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE memories SET pending_followup = 0 WHERE id = ? AND pending_followup = 1",
                (int(memory_id),),
            )
            return cur.rowcount > 0

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        clean_key = str(key).strip()
        if not clean_key:
            return default
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT value FROM memory_meta WHERE key = ?",
                (clean_key,),
            ).fetchone()
        return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        clean_key = str(key).strip()
        if not clean_key:
            raise ValueError("Metadata key must not be empty.")
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO memory_meta(key, value) VALUES (?, ?)",
                (clean_key, str(value)),
            )

    def _read_companion_stats_conn(self, conn: sqlite3.Connection) -> CompanionStats:
        placeholders = ",".join("?" for _ in COMPANION_STAT_KEYS)
        rows = conn.execute(
            f"SELECT key, value FROM memory_meta WHERE key IN ({placeholders})",
            COMPANION_STAT_KEYS,
        ).fetchall()
        values: dict[str, int] = {}
        for row in rows:
            try:
                values[str(row["key"])] = max(0, int(row["value"]))
            except (TypeError, ValueError):
                values[str(row["key"])] = 0
        return CompanionStats(
            days_active=values.get("days_active", 0),
            sessions_completed=values.get("sessions_completed", 0),
            distractions_caught=values.get("distractions_caught", 0),
            late_nights_shared=values.get("late_nights_shared", 0),
            total_chats=values.get("total_chats", 0),
        )

    def get_companion_stats(self) -> CompanionStats:
        with self._lock:
            conn = self._require_conn()
            return self._read_companion_stats_conn(conn)

    def _increment_stat_conn(self, conn: sqlite3.Connection, key: str, delta: int) -> int:
        row = conn.execute("SELECT value FROM memory_meta WHERE key = ?", (key,)).fetchone()
        try:
            current = max(0, int(row["value"])) if row is not None else 0
        except (TypeError, ValueError):
            current = 0
        updated = current + delta
        conn.execute(
            "INSERT OR REPLACE INTO memory_meta(key, value) VALUES (?, ?)",
            (key, str(updated)),
        )
        return updated

    def increment_companion_stat(self, key: str, delta: int = 1) -> int:
        clean_key = str(key).strip()
        if clean_key not in COMPANION_STAT_KEYS:
            raise ValueError(f"Unknown companion stat key: {key!r}")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta < 0:
            raise ValueError(f"delta must be a non-negative integer, got {delta!r}")
        with self._write_tx() as conn:
            return self._increment_stat_conn(conn, clean_key, delta)

    def _resolve_date_str(self, date_str: str | None, now: float | None) -> str:
        if date_str is not None and str(date_str).strip():
            return str(date_str).strip()
        ts = float(self._clock() if now is None else now)
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")

    def _record_active_day_conn(self, conn: sqlite3.Connection, day: str) -> None:
        row = conn.execute(
            "SELECT value FROM memory_meta WHERE key = 'last_active_date'"
        ).fetchone()
        prev_day = str(row["value"]) if row is not None else ""
        if prev_day != day:
            conn.execute(
                "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('last_active_date', ?)",
                (day,),
            )
            self._increment_stat_conn(conn, "days_active", 1)

    def record_active_day(
        self,
        date_str: str | None = None,
        *,
        now: float | None = None,
    ) -> CompanionStats:
        day = self._resolve_date_str(date_str, now)
        with self._write_tx() as conn:
            self._record_active_day_conn(conn, day)
            return self._read_companion_stats_conn(conn)

    def record_late_night_shared(
        self,
        date_str: str | None = None,
        *,
        now: float | None = None,
    ) -> CompanionStats:
        day = self._resolve_date_str(date_str, now)
        with self._write_tx() as conn:
            self._record_active_day_conn(conn, day)
            row = conn.execute(
                "SELECT value FROM memory_meta WHERE key = 'last_late_night_date'"
            ).fetchone()
            prev_day = str(row["value"]) if row is not None else ""
            if prev_day != day:
                conn.execute(
                    "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('last_late_night_date', ?)",
                    (day,),
                )
                self._increment_stat_conn(conn, "late_nights_shared", 1)
            return self._read_companion_stats_conn(conn)

    def purge_memory(self, memory_id: int) -> bool:
        mid = int(memory_id)
        with self._write_tx() as conn:
            conn.execute("DELETE FROM vec_memories WHERE memory_id = ?", (mid,))
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
            return cur.rowcount > 0

    def retrieve_on_demand(
        self,
        query: str,
        *,
        categories: Sequence[str] | str | None = None,
        limit: int | None = None,
        include_history: bool = False,
        touch_accessed: bool = True,
        now: float | None = None,
        max_vec_distance: float | None = None,
        scope: str | None = None,
        workspace_path: str = "",
        affect_query: Sequence[float] | None = None,
        vagal_mood_repair: bool = False,
    ) -> list[MemorySearchResult]:
        # Affective slot hijacking removed; kwargs retained solely for caller compatibility.
        del affect_query, vagal_mood_repair
        eff_limit = self._default_limit if limit is None else int(limit)
        eff_max_vec_distance = (
            self._max_vec_distance
            if max_vec_distance is None
            else _validate_max_vec_distance(max_vec_distance)
        )
        cat_list = _normalize_categories_filter(categories)
        if not str(query).strip() or eff_limit <= 0 or cat_list == []:
            return []

        ts = float(self._clock() if now is None else now)
        clean_query, tokens = extract_retrieval_query(str(query))
        embed_input = clean_query or str(query).strip()

        ws_scope = (
            _normalize_scope(f"workspace:{workspace_path}")
            if str(workspace_path or "").strip()
            else (_normalize_scope(scope) if scope and scope.lower() not in ("all", "global") else "")
        )

        filter_clauses = ["m.is_deleted = 0", "m.provenance != 'external_untrusted'"]
        filter_params: list[Any] = []
        if not include_history:
            filter_clauses.append("m.valid_to IS NULL")
        if cat_list is not None:
            placeholders = ",".join("?" for _ in cat_list)
            filter_clauses.append(f"m.category IN ({placeholders})")
            filter_params.extend(cat_list)
        if scope and str(scope).strip().lower() not in ("all", ""):
            norm_s = _normalize_scope(scope)
            if norm_s == "global":
                filter_clauses.append("m.scope = 'global'")
            else:
                filter_clauses.append("(m.scope = ? OR m.scope = 'global')")
                filter_params.append(norm_s)
        filter_sql = " AND ".join(filter_clauses)

        fts_ranks: dict[int, int] = {}
        vec_ranks: dict[int, int] = {}
        # (importance, created_at, category, pinned, scope)
        meta_by_id: dict[int, tuple[int, float, str, bool, str]] = {}
        q_vec = self._embedder.embed(embed_input)
        q_norm_sq = sum(float(v) * float(v) for v in q_vec)
        has_valid_q_vec = bool(q_vec) and math.isfinite(q_norm_sq) and q_norm_sq > 1e-12
        q_vec_bytes = sqlite_vec.serialize_float32(q_vec) if has_valid_q_vec else None

        def _extract_meta(row: sqlite3.Row) -> tuple[int, float, str, bool, str]:
            keys = row.keys()
            return (
                int(row["importance"]),
                float(row["created_at"]),
                str(row["category"]),
                bool(row["pinned"]) if "pinned" in keys and row["pinned"] is not None else False,
                _normalize_scope(str(row["scope"])) if "scope" in keys and row["scope"] is not None else "global",
            )

        with self._read_ctx() as conn:
            if tokens:
                fts_pool = max(eff_limit * 6, 40)
                fts_sql = (
                    f"SELECT m.id, bm25(memories_fts) AS bm25_score, "
                    f"m.importance, m.created_at, m.category, m.pinned, m.scope "
                    f"FROM memories_fts "
                    f"JOIN memories m ON m.id = memories_fts.rowid "
                    f"WHERE memories_fts MATCH ? AND {filter_sql} "
                    f"ORDER BY bm25_score ASC, m.id DESC LIMIT ?"
                )
                ranked_fts_ids: list[int] = []
                # Tier 1: high-precision AND query when multiple terms exist
                if len(tokens) >= 2:
                    and_expr = " AND ".join(f'"{tok}"' for tok in tokens[:6])
                    try:
                        for r in conn.execute(fts_sql, [and_expr, *filter_params, fts_pool]).fetchall():
                            mid = int(r["id"])
                            if mid not in fts_ranks:
                                ranked_fts_ids.append(mid)
                                fts_ranks[mid] = len(ranked_fts_ids)
                                meta_by_id[mid] = _extract_meta(r)
                    except sqlite3.OperationalError:
                        pass
                # Tier 2: broad OR fallback to fill pool
                or_expr = " OR ".join(f'"{tok}"' for tok in tokens)
                try:
                    for r in conn.execute(fts_sql, [or_expr, *filter_params, fts_pool]).fetchall():
                        mid = int(r["id"])
                        if mid not in fts_ranks:
                            ranked_fts_ids.append(mid)
                            fts_ranks[mid] = len(ranked_fts_ids)
                            meta_by_id[mid] = _extract_meta(r)
                except sqlite3.OperationalError:
                    pass

            if has_valid_q_vec and q_vec_bytes is not None:
                try:
                    total_vec_rows = int(conn.execute("SELECT COUNT(*) FROM vec_memories_rowids").fetchone()[0])
                except sqlite3.OperationalError:
                    total_vec_rows = int(conn.execute("SELECT COUNT(*) FROM vec_memories").fetchone()[0])
                if total_vec_rows > 0:
                    target_vec_hits = max(eff_limit * 10, 80)
                    k = min(target_vec_hits, total_vec_rows, _SQLITE_VEC_MAX_K)
                    knn_sql = (
                        f"SELECT v.memory_id AS id, v.distance AS distance, "
                        f"m.importance, m.created_at, m.category, m.pinned, m.scope "
                        f"FROM vec_memories v "
                        f"JOIN memories m ON m.id = v.memory_id "
                        f"WHERE v.embedding MATCH ? AND k = ? AND {filter_sql} "
                        f"ORDER BY v.distance ASC"
                    )
                    vec_rows = conn.execute(knn_sql, [q_vec_bytes, k, *filter_params]).fetchall()
                    max_knn_k = min(total_vec_rows, _SQLITE_VEC_MAX_K)
                    while (
                        len(vec_rows) < eff_limit
                        and k < max_knn_k
                        and not (vec_rows and float(vec_rows[-1]["distance"]) > eff_max_vec_distance)
                    ):
                        k = min(k * 4, max_knn_k)
                        vec_rows = conn.execute(knn_sql, [q_vec_bytes, k, *filter_params]).fetchall()

                    filtered_vec_rows = [
                        r
                        for r in vec_rows
                        if r["distance"] is not None
                        and math.isfinite(float(r["distance"]))
                        and float(r["distance"]) <= eff_max_vec_distance
                    ]
                    for idx, r in enumerate(filtered_vec_rows, start=1):
                        mid = int(r["id"])
                        vec_ranks[mid] = idx
                        meta_by_id.setdefault(mid, _extract_meta(r))

            candidate_ids = list(dict.fromkeys([*fts_ranks.keys(), *vec_ranks.keys()]))
            if not candidate_ids:
                return []

            max_rrf = 2.0 / (self._rrf_k + 1.0)
            scored_meta: list[tuple[int, float, float, float, float, int | None, int | None, float]] = []
            for mid in candidate_ids:
                meta = meta_by_id.get(mid)
                if meta is None:
                    continue
                importance, created_at, cat, is_pinned, mem_scope = meta
                fts_rank = fts_ranks.get(mid)
                vec_rank = vec_ranks.get(mid)
                rrf_raw = (
                    (1.0 / (self._rrf_k + fts_rank) if fts_rank is not None else 0.0)
                    + (1.0 / (self._rrf_k + vec_rank) if vec_rank is not None else 0.0)
                )
                rrf_score = rrf_raw / max_rrf if max_rrf > 0.0 else 0.0
                # Durable categories never decay with time; only ephemeral session_logs decay via created_at.
                if cat == "session_logs":
                    hours = max(0.0, (ts - created_at) / 3600.0)
                    recency_score = self._recency_decay ** hours
                else:
                    recency_score = 1.0
                importance_score = (max(1, min(10, importance)) - 1) / 9.0
                pin_boost = 0.15 if is_pinned else 0.0
                scope_boost = 0.12 if (ws_scope and mem_scope == ws_scope) else 0.0
                final_score = (
                    self._weight_rrf * rrf_score
                    + self._weight_recency * recency_score
                    + self._weight_importance * importance_score
                    + pin_boost
                    + scope_boost
                )
                scored_meta.append(
                    (mid, final_score, rrf_score, recency_score, importance_score, fts_rank, vec_rank, created_at)
                )

            scored_meta.sort(key=lambda item: (item[1], item[2], item[7], item[0]), reverse=True)
            top_scored = scored_meta[:eff_limit]
            top_ids = [item[0] for item in top_scored]

            rows_by_id: dict[int, MemoryRecord] = {}
            for start in range(0, len(top_ids), 500):
                chunk = top_ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                fetched = conn.execute(f"SELECT * FROM memories WHERE id IN ({placeholders})", chunk).fetchall()
                for row in fetched:
                    rec = _row_to_memory_record(row)
                    rows_by_id[rec.id] = rec

        top_results: list[MemorySearchResult] = []
        for mid, final_score, rrf_score, recency_score, importance_score, fts_rank, vec_rank, _ in top_scored:
            rec = rows_by_id.get(mid)
            if rec is None:
                continue
            top_results.append(
                MemorySearchResult(
                    memory=rec,
                    score=final_score,
                    rrf_score=rrf_score,
                    recency_score=recency_score,
                    importance_score=importance_score,
                    fts_rank=fts_rank,
                    vec_rank=vec_rank,
                    affective_resonance=0.0,
                    intrusive=False,
                )
            )

        if touch_accessed and top_results:
            hit_ids = [item.memory.id for item in top_results]
            placeholders = ",".join("?" for _ in hit_ids)
            with self._write_tx() as conn:
                conn.execute(
                    f"UPDATE memories SET last_accessed_at = ? WHERE id IN ({placeholders})",
                    [ts, *hit_ids],
                )
            top_results = [
                replace(item, memory=replace(item.memory, last_accessed_at=ts))
                for item in top_results
            ]

        return top_results

    def record_focus_session(
        self,
        *,
        goal: str,
        started_at: float,
        ended_at: float | None,
        status: str,
        distraction_count: int = 0,
        notes: str = "",
        source_trust: str = "system_observed",
    ) -> FocusSessionRecord:
        clean_goal = str(goal).strip() or "Focus Session"
        clean_status = str(status).strip().lower()
        if clean_status not in _VALID_FOCUS_STATUSES:
            raise ValueError(f"Invalid focus session status: {status!r}")
        if int(distraction_count) < 0:
            raise ValueError(f"distraction_count must be >= 0, got {distraction_count}")
        trust = str(source_trust).strip().lower()
        if trust not in VALID_FOCUS_TRUSTS:
            raise ValueError(f"Invalid focus session source_trust: {source_trust!r}")

        started = float(started_at)
        ended = float(ended_at) if ended_at is not None else None
        distractions = int(distraction_count)
        clean_notes = str(notes)

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO focus_sessions (
                    goal, started_at, ended_at, status, distraction_count, notes, source_trust
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_goal, started, ended, clean_status, distractions, clean_notes, trust),
            )
            sid = int(cur.lastrowid)
            if clean_status == "completed":
                self._increment_stat_conn(conn, "sessions_completed", 1)
            if distractions > 0:
                self._increment_stat_conn(conn, "distractions_caught", distractions)
            row = conn.execute("SELECT * FROM focus_sessions WHERE id = ?", (sid,)).fetchone()
        return _row_to_focus_session(row)

    def list_focus_sessions(
        self,
        *,
        days: int | None = None,
        limit: int = 100,
        now: float | None = None,
    ) -> list[FocusSessionRecord]:
        if int(limit) <= 0:
            return []

        params: list[Any] = []
        where_sql = ""
        if days is not None:
            ts = float(self._clock() if now is None else now)
            cutoff = ts - max(0, int(days)) * 86400.0
            where_sql = "WHERE COALESCE(ended_at, started_at) >= ?"
            params.append(cutoff)

        sql = (
            f"SELECT * FROM focus_sessions {where_sql} "
            "ORDER BY COALESCE(ended_at, started_at) DESC, id DESC LIMIT ?"
        )
        params.append(int(limit))

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_focus_session(r) for r in rows]

    def get_rolling_summary(self, days: int = 7, *, now: float | None = None) -> RollingSummary:
        days_int = max(1, int(days))
        ts = float(self._clock() if now is None else now)
        cutoff = ts - days_int * 86400.0

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT started_at, ended_at, status, distraction_count
                FROM focus_sessions
                WHERE COALESCE(ended_at, started_at) >= ?
                """,
                (cutoff,),
            ).fetchall()

        completed = 0
        cancelled = 0
        total_minutes = 0.0
        total_distractions = 0

        for row in rows:
            status = str(row["status"])
            total_distractions += int(row["distraction_count"])
            if status == "completed":
                completed += 1
                if row["ended_at"] is not None:
                    total_minutes += max(0.0, (float(row["ended_at"]) - float(row["started_at"])) / 60.0)
            elif status == "cancelled":
                cancelled += 1

        return RollingSummary(
            days=days_int,
            completed_sessions=completed,
            cancelled_sessions=cancelled,
            total_focus_minutes=total_minutes,
            total_distractions=total_distractions,
        )

    def add_chat_message(
        self,
        *,
        role: str,
        content: str,
        pose: str | None = None,
        mood: str | None = None,
        source: str = "chat",
        provider: str = "",
        model: str = "",
        used_vision: bool = False,
        created_at: float | None = None,
        mirror_default_thread: bool = True,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        """Unified wrapper delegating to `thread_messages` on `thread_id` (default `'default'`)."""
        clean_role = str(role).strip().lower()
        if clean_role not in VALID_CHAT_ROLES:
            raise ValueError(f"Invalid chat role: {role!r}")
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("Chat message content must not be empty.")
        ts_val = float(self._clock() if created_at is None else created_at)
        ts_iso = _format_utc_iso(_to_utc_datetime(ts_val, self._clock))
        pose_val = str(pose).strip() if pose else ""
        mood_val = str(mood).strip() if mood else ""
        source_val = str(source or "chat").strip() or "chat"
        provider_val = str(provider or "").strip()
        model_val = str(model or "").strip()
        if not mirror_default_thread:
            # Caller already persisted directly into thread_messages; skip duplicate insert.
            return {
                "id": 0,
                "thread_id": str(thread_id or "default").strip() or "default",
                "role": clean_role,
                "content": clean_content,
                "text": clean_content,
                "pose": pose_val or None,
                "mood": mood_val or None,
                "source": source_val,
                "provider": provider_val,
                "model": model_val,
                "used_vision": bool(used_vision),
                "created_at": ts_iso,
                "ts": ts_val,
            }
        saved = self.append_thread_message(
            thread_id,
            role=clean_role,
            content=clean_content,
            pose=pose_val,
            mood=mood_val,
            source=source_val,
            provider=provider_val,
            model=model_val,
            used_vision=bool(used_vision),
            created_at=ts_iso,
        )
        saved["ts"] = ts_val
        return saved

    def list_chat_messages(self, *, limit: int = 100, thread_id: str = "default") -> list[dict[str, Any]]:
        """Unified wrapper reading chronological messages from `thread_messages`."""
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        msgs = self.list_thread_messages(thread_id, limit=eff_limit)
        out: list[dict[str, Any]] = []
        for m in msgs:
            try:
                ts_f = _to_unix_ts(m.get("created_at"), self._clock)
            except (TypeError, ValueError):
                ts_f = float(self._clock())
            out.append({**m, "ts": ts_f})
        return out

    get_recent_chat_messages = list_chat_messages

    def clear_chat_messages(self, *, thread_id: str = "default") -> int:
        """Delete persisted messages for `thread_id` (default `'default'`)."""
        return self.clear_thread_messages(thread_id)

    def append_chat_turn(
        self,
        role: str,
        content: str,
        *,
        pose: str | None = None,
        used_vision: bool = False,
        source_trust: str = "user_explicit",
        max_rows: int = DEFAULT_CHAT_TURNS_MAX_ROWS,
        now: float | int | datetime | str | None = None,
        subvocal: str = "",
        hesitation_ms: int = 0,
        affect_valence: float = 0.0,
        affect_arousal: float = 0.35,
        affect_snapshot: Mapping[str, Any] | str | None = None,
        thread_id: str = "default",
    ) -> int:
        """Unified wrapper delegating chat turns to `thread_messages` on `thread_id`."""
        del max_rows, hesitation_ms, affect_valence, affect_arousal, affect_snapshot
        clean_role = str(role).strip().lower()
        if clean_role not in VALID_CHAT_TURN_ROLES:
            raise ValueError(f"Invalid chat turn role: {role!r}")
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("Chat turn content must not be empty.")
        trust = str(source_trust).strip().lower()
        if trust not in VALID_CHAT_TURN_TRUSTS:
            raise ValueError(f"Invalid chat turn source_trust: {source_trust!r}")
        created_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        saved = self.append_thread_message(
            thread_id,
            role=clean_role,
            content=clean_content,
            pose=str(pose).strip() if pose else "",
            subvocal=str(subvocal or "").strip()[:360],
            source=trust,
            used_vision=bool(used_vision),
            created_at=created_iso,
        )
        return int(saved["id"])

    record_chat_turn = append_chat_turn

    def get_recent_chat_turns(
        self,
        limit: int = 8,
        max_age_hours: float | None = 24.0,
        *,
        now: float | int | datetime | str | None = None,
        thread_id: str = "default",
    ) -> list[dict[str, Any]]:
        """Unified wrapper returning recent chronological turns from `thread_messages`."""
        eff_limit = int(limit)
        if eff_limit <= 0:
            return []
        tid = str(thread_id or "default").strip() or "default"
        clauses = ["thread_id = ?", "role IN ('user', 'assistant')"]
        params: list[Any] = [tid]
        if max_age_hours is not None:
            now_utc = _to_utc_datetime(now, self._clock)
            cutoff_utc = now_utc - timedelta(hours=max(0.0, float(max_age_hours)))
            clauses.append("created_at >= ?")
            params.append(_format_utc_iso(cutoff_utc))
        sql = (
            "SELECT id, created_at, role, content, pose, used_vision, source, subvocal "
            f"FROM thread_messages WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(eff_limit)
        with self._read_ctx() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for row in reversed(rows):
            src = str(row["source"] or "chat")
            trust = src if src in VALID_CHAT_TURN_TRUSTS else (
                "user_explicit" if str(row["role"]) == "user" else "assistant_inferred"
            )
            pose_str = str(row["pose"] or "").strip() or None
            out.append(
                {
                    "id": int(row["id"]),
                    "created_at": _normalize_iso_ts(row["created_at"], self._clock),
                    "role": str(row["role"]),
                    "content": str(row["content"]),
                    "pose": pose_str,
                    "used_vision": bool(row["used_vision"]),
                    "source_trust": trust,
                    "subvocal": str(row["subvocal"] or ""),
                    "hesitation_ms": 0,
                    "affect_valence": 0.0,
                    "affect_arousal": 0.35,
                    "affect_snapshot": {},
                    "affect_snapshot_json": "{}",
                }
            )
        return out

    def clear_chat_turns(self, *, thread_id: str = "default") -> int:
        """Delete persisted turns for `thread_id` (default `'default'`)."""
        return self.clear_thread_messages(thread_id)

    def save_runtime_state(self, snapshot: Mapping[str, Any]) -> None:
        """Persist compact JSON runtime state snapshot into memory_meta."""
        payload = json.dumps(dict(snapshot), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        self.set_meta(RUNTIME_STATE_META_KEY, payload)

    def load_runtime_state(self) -> dict[str, Any] | None:
        """Load compact JSON runtime state snapshot from memory_meta, or None if missing/corrupt."""
        raw = self.get_meta(RUNTIME_STATE_META_KEY)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None

    @staticmethod
    def _row_to_job_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except (json.JSONDecodeError, TypeError, ValueError):
            payload = {}
        try:
            token_usage = json.loads(str(row["token_usage_json"] or "{}"))
        except (json.JSONDecodeError, TypeError, ValueError):
            token_usage = {}
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "run_after": str(row["run_after"]),
            "job_type": str(row["job_type"]),
            "priority": str(row["priority"]),
            "status": str(row["status"]),
            "payload": payload if isinstance(payload, dict) else {},
            "payload_json": str(row["payload_json"] or "{}"),
            "result_summary": str(row["result_summary"] or ""),
            "result_markdown": str(row["result_markdown"] or ""),
            "error": str(row["error"] or ""),
            "token_usage": token_usage if isinstance(token_usage, dict) else {},
            "token_usage_json": str(row["token_usage_json"] or "{}"),
            "notified": bool(row["notified"]),
            "retry_count": int(row["retry_count"] or 0),
        }

    def enqueue_job(
        self,
        job_type: str,
        *,
        payload: Mapping[str, Any] | None = None,
        priority: str = "offpeak",
        run_after: float | int | datetime | str | None = None,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        jtype = str(job_type).strip().lower()
        if jtype not in VALID_JOB_TYPES:
            raise ValueError(f"Invalid job_type: {job_type!r}. Valid: {VALID_JOB_TYPES}")
        prio = str(priority or "offpeak").strip().lower()
        if prio not in VALID_JOB_PRIORITIES:
            raise ValueError(f"Invalid priority: {priority!r}. Valid: {VALID_JOB_PRIORITIES}")

        now_dt = _to_utc_datetime(now, self._clock)
        now_iso = _format_utc_iso(now_dt)
        run_after_dt = now_dt if run_after is None else _to_utc_datetime(run_after, self._clock)
        run_after_iso = _format_utc_iso(run_after_dt)
        payload_str = json.dumps(dict(payload or {}), ensure_ascii=True, separators=(",", ":"), sort_keys=True)

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO background_jobs (
                    created_at, updated_at, run_after, job_type, priority, status, payload_json
                )
                VALUES (?, ?, ?, ?, ?, 'queued', ?)
                """,
                (now_iso, now_iso, run_after_iso, jtype, prio, payload_str),
            )
            jid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM background_jobs WHERE id = ?", (jid,)).fetchone()
        return self._row_to_job_dict(row)

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM background_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return self._row_to_job_dict(row) if row is not None else None

    def list_jobs(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None and str(status).strip() and str(status).strip().lower() != "all":
            st = str(status).strip().lower()
            if st not in VALID_JOB_STATUSES:
                raise ValueError(f"Invalid job status filter: {status!r}")
            clauses.append("status = ?")
            params.append(st)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM background_jobs {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(eff_limit)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_job_dict(r) for r in rows]

    def claim_next_due_job(
        self,
        *,
        now_utc: datetime | None = None,
        is_offpeak: bool = True,
    ) -> dict[str, Any] | None:
        now_dt = _to_utc_datetime(now_utc, self._clock)
        now_iso = _format_utc_iso(now_dt)
        prio_clause = "" if is_offpeak else "AND priority = 'now'"
        with self._write_tx() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM background_jobs
                WHERE status = 'queued' AND run_after <= ? {prio_clause}
                ORDER BY CASE priority WHEN 'now' THEN 0 ELSE 1 END ASC, run_after ASC, id ASC
                LIMIT 1
                """,
                (now_iso,),
            ).fetchone()
            if row is None:
                return None
            jid = int(row["id"])
            conn.execute(
                "UPDATE background_jobs SET status = 'running', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now_iso, jid),
            )
            updated = conn.execute("SELECT * FROM background_jobs WHERE id = ?", (jid,)).fetchone()
        return self._row_to_job_dict(updated) if updated is not None else None

    def next_queued_job_time(self) -> tuple[str | None, str | None]:
        """Return (earliest_now_run_after, earliest_offpeak_run_after) ISO strings for zero-polling sleep."""
        with self._lock:
            conn = self._require_conn()
            now_row = conn.execute(
                "SELECT MIN(run_after) AS next_ts FROM background_jobs WHERE status = 'queued' AND priority = 'now'"
            ).fetchone()
            off_row = conn.execute(
                "SELECT MIN(run_after) AS next_ts FROM background_jobs WHERE status = 'queued' AND priority = 'offpeak'"
            ).fetchone()
        now_ts = str(now_row["next_ts"]) if (now_row is not None and now_row["next_ts"]) else None
        off_ts = str(off_row["next_ts"]) if (off_row is not None and off_row["next_ts"]) else None
        return now_ts, off_ts

    def requeue_job(
        self,
        job_id: int,
        *,
        run_after: float | int | datetime | str,
        error: str = "",
        increment_retry: bool = False,
        now: float | int | datetime | str | None = None,
    ) -> bool:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        run_after_iso = _format_utc_iso(_to_utc_datetime(run_after, self._clock))
        retry_inc = 1 if increment_retry else 0
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE background_jobs
                SET status = 'queued',
                    updated_at = ?,
                    run_after = ?,
                    error = ?,
                    retry_count = retry_count + ?
                WHERE id = ? AND status IN ('running', 'queued')
                """,
                (now_iso, run_after_iso, str(error or ""), retry_inc, int(job_id)),
            )
            return cur.rowcount > 0

    def complete_job(
        self,
        job_id: int,
        *,
        result_summary: str,
        result_markdown: str,
        token_usage: Mapping[str, Any] | None = None,
        now: float | int | datetime | str | None = None,
    ) -> bool:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        usage_json = json.dumps(dict(token_usage or {}), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE background_jobs
                SET status = 'completed',
                    updated_at = ?,
                    result_summary = ?,
                    result_markdown = ?,
                    error = '',
                    token_usage_json = ?
                WHERE id = ?
                """,
                (now_iso, str(result_summary or ""), str(result_markdown or ""), usage_json, int(job_id)),
            )
            return cur.rowcount > 0

    def fail_job(
        self,
        job_id: int,
        *,
        error: str,
        now: float | int | datetime | str | None = None,
    ) -> bool:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE background_jobs
                SET status = 'failed', updated_at = ?, error = ?
                WHERE id = ?
                """,
                (now_iso, str(error or "Job failed"), int(job_id)),
            )
            return cur.rowcount > 0

    def cancel_job(
        self,
        job_id: int,
        *,
        now: float | int | datetime | str | None = None,
    ) -> bool:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE background_jobs
                SET status = 'cancelled', updated_at = ?
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (now_iso, int(job_id)),
            )
            return cur.rowcount > 0

    def promote_job_now(
        self,
        job_id: int,
        *,
        now: float | int | datetime | str | None = None,
    ) -> bool:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE background_jobs
                SET priority = 'now', run_after = ?, updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (now_iso, now_iso, int(job_id)),
            )
            return cur.rowcount > 0

    def mark_job_notified(self, job_id: int) -> bool:
        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE background_jobs SET notified = 1 WHERE id = ? AND notified = 0",
                (int(job_id),),
            )
            return cur.rowcount > 0

    def recover_running_jobs(
        self,
        *,
        max_retries: int = 2,
        now: float | int | datetime | str | None = None,
    ) -> tuple[int, int]:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        eff_max = max(0, int(max_retries))
        requeued = 0
        failed = 0
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT id, retry_count FROM background_jobs WHERE status = 'running'"
            ).fetchall()
            for row in rows:
                jid = int(row["id"])
                retries = int(row["retry_count"] or 0)
                if retries < eff_max:
                    conn.execute(
                        """
                        UPDATE background_jobs
                        SET status = 'queued',
                            updated_at = ?,
                            run_after = ?,
                            retry_count = retry_count + 1,
                            error = 'Recovered after unclean shutdown'
                        WHERE id = ?
                        """,
                        (now_iso, now_iso, jid),
                    )
                    requeued += 1
                else:
                    conn.execute(
                        """
                        UPDATE background_jobs
                        SET status = 'failed',
                            updated_at = ?,
                            error = 'Exceeded max crash recovery retries'
                        WHERE id = ?
                        """,
                        (now_iso, jid),
                    )
                    failed += 1
        return requeued, failed

    def count_jobs_run_today(self, *, now_utc: datetime | None = None) -> int:
        day_prefix = _to_utc_datetime(now_utc, self._clock).strftime("%Y-%m-%d")
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                """
                SELECT COUNT(*) FROM background_jobs
                WHERE status IN ('running', 'completed', 'failed')
                  AND updated_at LIKE ?
                """,
                (f"{day_prefix}%",),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def count_jobs_by_status(self) -> dict[str, int]:
        """Return background_jobs counts keyed by every valid job status."""
        counts: dict[str, int] = {st: 0 for st in VALID_JOB_STATUSES}
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM background_jobs GROUP BY status"
            ).fetchall()
        for row in rows:
            st = str(row["status"] or "").strip().lower()
            if st in counts:
                counts[st] = int(row["cnt"] or 0)
        return counts

    # ------------------------------------------------------------------
    # Trusted User Chat Turns & Persistent RSI Runs Ledger
    # ------------------------------------------------------------------

    def list_trusted_user_chat_turns(
        self,
        *,
        limit: int = 40,
        days: int | None = 7,
        now: float | int | datetime | str | None = None,
        thread_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent user messages from unified `thread_messages`."""
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses = ["role = 'user'", "source != 'external_untrusted'"]
        params: list[Any] = []
        if thread_id:
            clauses.append("thread_id = ?")
            params.append(str(thread_id).strip())
        if days is not None:
            now_utc = _to_utc_datetime(now, self._clock)
            cutoff = now_utc - timedelta(days=max(0, int(days)))
            clauses.append("created_at >= ?")
            params.append(_format_utc_iso(cutoff))
        where_sql = " AND ".join(clauses)
        sql = (
            f"SELECT id, created_at, role, content, source FROM thread_messages "
            f"WHERE {where_sql} ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(eff_limit)
        with self._read_ctx() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": int(r["id"]),
                "created_at": _normalize_iso_ts(r["created_at"], self._clock),
                "role": str(r["role"]),
                "content": str(r["content"]),
                "source_trust": "user_explicit",
            }
            for r in reversed(rows)
        ]

    @staticmethod
    def _row_to_rsi_run_dict(row: sqlite3.Row) -> dict[str, Any]:
        proposal_raw = str(row["proposal_json"] or "{}")
        try:
            proposal = json.loads(proposal_raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            proposal = {}

        transcript_raw = row["transcript_json"]
        transcript: list[dict[str, Any]] = []
        if transcript_raw:
            try:
                loaded_t = json.loads(str(transcript_raw))
                if isinstance(loaded_t, list):
                    transcript = loaded_t
            except (json.JSONDecodeError, TypeError, ValueError):
                transcript = []

        verification_raw = row["verification_json"]
        verification: dict[str, Any] = {}
        if verification_raw:
            try:
                loaded_v = json.loads(str(verification_raw))
                if isinstance(loaded_v, dict):
                    verification = loaded_v
            except (json.JSONDecodeError, TypeError, ValueError):
                verification = {}

        keys = row.keys()
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "slug": str(row["slug"]),
            "title": str(row["title"]),
            "trigger_source": str(row["trigger_source"]),
            "status": str(row["status"]),
            "proposal_json": proposal_raw,
            "proposal": proposal if isinstance(proposal, dict) else {},
            "agy_conversation_id": str(row["agy_conversation_id"]) if row["agy_conversation_id"] is not None else None,
            "transcript_json": str(transcript_raw) if transcript_raw is not None else None,
            "transcript": transcript,
            "worktree_path": str(row["worktree_path"]) if row["worktree_path"] is not None else None,
            "branch_name": str(row["branch_name"]) if row["branch_name"] is not None else None,
            "base_sha": str(row["base_sha"]) if row["base_sha"] is not None else None,
            "diff_stat": str(row["diff_stat"]) if row["diff_stat"] is not None else None,
            "verification_json": str(verification_raw) if verification_raw is not None else None,
            "verification": verification,
            "error": str(row["error"]) if row["error"] is not None else None,
            "campaign_id": int(row["campaign_id"]) if ("campaign_id" in keys and row["campaign_id"] is not None) else None,
            "builder_backend": str(row["builder_backend"] or "agy") if "builder_backend" in keys else "agy",
            "merge_commit_sha": (
                str(row["merge_commit_sha"])
                if ("merge_commit_sha" in keys and row["merge_commit_sha"] is not None)
                else None
            ),
            "thread_id": str(row["thread_id"] or "default") if "thread_id" in keys else "default",
        }

    def create_rsi_run(
        self,
        *,
        slug: str,
        title: str,
        trigger_source: str,
        proposal: Mapping[str, Any] | str,
        status: str = "diagnosing",
        worktree_path: str | None = None,
        branch_name: str | None = None,
        base_sha: str | None = None,
        campaign_id: int | None = None,
        builder_backend: str = "agy",
        thread_id: str = "default",
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        src = str(trigger_source).strip().lower()
        if src not in VALID_RSI_TRIGGER_SOURCES:
            raise ValueError(f"Invalid RSI trigger_source: {trigger_source!r}")
        st = str(status).strip().lower()
        if st not in VALID_RSI_STATUSES:
            raise ValueError(f"Invalid RSI status: {status!r}")
        clean_slug = str(slug or "").strip() or "rsi-upgrade"
        clean_title = str(title or "").strip() or clean_slug
        clean_backend = str(builder_backend or "agy").strip().lower() or "agy"
        clean_tid = str(thread_id or "default").strip() or "default"
        proposal_json = (
            json.dumps(dict(proposal), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            if isinstance(proposal, Mapping)
            else str(proposal or "{}")
        )
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO rsi_runs (
                    created_at, updated_at, slug, title, trigger_source, status,
                    proposal_json, worktree_path, branch_name, base_sha,
                    campaign_id, builder_backend, thread_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    now_iso,
                    clean_slug,
                    clean_title,
                    src,
                    st,
                    proposal_json,
                    worktree_path,
                    branch_name,
                    base_sha,
                    int(campaign_id) if campaign_id is not None else None,
                    clean_backend,
                    clean_tid,
                ),
            )
            rid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM rsi_runs WHERE id = ?", (rid,)).fetchone()
        return self._row_to_rsi_run_dict(row)

    def update_rsi_run(
        self,
        run_id: int,
        *,
        status: Any = _RSI_UNSET,
        slug: Any = _RSI_UNSET,
        title: Any = _RSI_UNSET,
        proposal: Any = _RSI_UNSET,
        agy_conversation_id: Any = _RSI_UNSET,
        transcript: Any = _RSI_UNSET,
        worktree_path: Any = _RSI_UNSET,
        branch_name: Any = _RSI_UNSET,
        base_sha: Any = _RSI_UNSET,
        diff_stat: Any = _RSI_UNSET,
        verification: Any = _RSI_UNSET,
        error: Any = _RSI_UNSET,
        campaign_id: Any = _RSI_UNSET,
        builder_backend: Any = _RSI_UNSET,
        merge_commit_sha: Any = _RSI_UNSET,
        thread_id: Any = _RSI_UNSET,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]

        if status is not _RSI_UNSET:
            st = str(status).strip().lower()
            if st not in VALID_RSI_STATUSES:
                raise ValueError(f"Invalid RSI status: {status!r}")
            sets.append("status = ?")
            params.append(st)
        if slug is not _RSI_UNSET:
            sets.append("slug = ?")
            params.append(str(slug))
        if title is not _RSI_UNSET:
            sets.append("title = ?")
            params.append(str(title))
        if proposal is not _RSI_UNSET:
            prop_str = (
                json.dumps(dict(proposal), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
                if isinstance(proposal, Mapping)
                else str(proposal or "{}")
            )
            sets.append("proposal_json = ?")
            params.append(prop_str)
        if agy_conversation_id is not _RSI_UNSET:
            sets.append("agy_conversation_id = ?")
            params.append(None if agy_conversation_id is None else str(agy_conversation_id))
        if transcript is not _RSI_UNSET:
            t_str = (
                None
                if transcript is None
                else (
                    transcript
                    if isinstance(transcript, str)
                    else json.dumps(transcript, ensure_ascii=True, separators=(",", ":"))
                )
            )
            sets.append("transcript_json = ?")
            params.append(t_str)
        if worktree_path is not _RSI_UNSET:
            sets.append("worktree_path = ?")
            params.append(None if worktree_path is None else str(worktree_path))
        if branch_name is not _RSI_UNSET:
            sets.append("branch_name = ?")
            params.append(None if branch_name is None else str(branch_name))
        if base_sha is not _RSI_UNSET:
            sets.append("base_sha = ?")
            params.append(None if base_sha is None else str(base_sha))
        if diff_stat is not _RSI_UNSET:
            sets.append("diff_stat = ?")
            params.append(None if diff_stat is None else str(diff_stat))
        if verification is not _RSI_UNSET:
            v_str = (
                None
                if verification is None
                else (
                    verification
                    if isinstance(verification, str)
                    else json.dumps(dict(verification), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
                )
            )
            sets.append("verification_json = ?")
            params.append(v_str)
        if error is not _RSI_UNSET:
            sets.append("error = ?")
            params.append(None if error is None else str(error))
        if campaign_id is not _RSI_UNSET:
            sets.append("campaign_id = ?")
            params.append(None if campaign_id is None else int(campaign_id))
        if builder_backend is not _RSI_UNSET:
            sets.append("builder_backend = ?")
            params.append(str(builder_backend or "agy").strip().lower() or "agy")
        if merge_commit_sha is not _RSI_UNSET:
            sets.append("merge_commit_sha = ?")
            params.append(None if merge_commit_sha is None else str(merge_commit_sha))
        if thread_id is not _RSI_UNSET:
            sets.append("thread_id = ?")
            params.append(str(thread_id or "default").strip() or "default")

        params.append(int(run_id))
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE rsi_runs SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM rsi_runs WHERE id = ?", (int(run_id),)).fetchone()
        return self._row_to_rsi_run_dict(row) if row is not None else None

    def get_rsi_run(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM rsi_runs WHERE id = ?", (int(run_id),)).fetchone()
        return self._row_to_rsi_run_dict(row) if row is not None else None

    def has_rsi_diff_reviewed(self, run_id: int) -> bool:
        """Return True if assistant_activity_log records a diff review keyed to `run_id`."""
        rid = int(run_id)
        if rid <= 0:
            return False
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT target_ids
                FROM assistant_activity_log
                WHERE action_type = 'rsi_diff_reviewed'
                ORDER BY created_at DESC, id DESC
                """
            ).fetchall()
        for row in rows:
            raw_targets = row["target_ids"]
            if not raw_targets:
                continue
            try:
                parsed = json.loads(str(raw_targets))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, bool):
                        continue
                    try:
                        if int(item) == rid:
                            return True
                    except (TypeError, ValueError):
                        continue
        return False

    def list_rsi_runs(
        self,
        *,
        status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None and str(status).strip() and str(status).strip().lower() != "all":
            st = str(status).strip().lower()
            if st not in VALID_RSI_STATUSES:
                raise ValueError(f"Invalid RSI status filter: {status!r}")
            clauses.append("status = ?")
            params.append(st)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM rsi_runs {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(eff_limit)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_rsi_run_dict(r) for r in rows]

    def delete_rsi_run(self, run_id: int) -> bool:
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM rsi_runs WHERE id = ?", (int(run_id),))
        return cur.rowcount > 0

    def recover_interrupted_rsi_runs(self, now: float | int | datetime | str | None = None) -> int:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE rsi_runs
                SET status = 'failed',
                    updated_at = ?,
                    error = COALESCE(error, 'Interrupted by process restart')
                WHERE status IN ('queued', 'diagnosing', 'planning', 'building', 'verifying', 'queued_for_merge', 'merging')
                """,
                (now_iso,),
            )
            conn.execute(
                """
                UPDATE rsi_campaigns
                SET status = 'failed',
                    updated_at = ?,
                    summary = CASE WHEN summary = '' THEN 'Interrupted by process restart' ELSE summary END
                WHERE status IN ('scouting', 'running', 'merging')
                """,
                (now_iso,),
            )
        return int(cur.rowcount or 0)

    @staticmethod
    def _row_to_rsi_campaign_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "goal": str(row["goal"] or ""),
            "trigger_source": str(row["trigger_source"]),
            "status": str(row["status"]),
            "requested_count": int(row["requested_count"] or 1),
            "total_runs": int(row["total_runs"] or 0),
            "merged_runs": int(row["merged_runs"] or 0),
            "failed_runs": int(row["failed_runs"] or 0),
            "pre_batch_sha": str(row["pre_batch_sha"]) if row["pre_batch_sha"] is not None else None,
            "thread_id": str(row["thread_id"] or "default"),
            "summary": str(row["summary"] or ""),
        }

    def create_rsi_campaign(
        self,
        *,
        goal: str = "",
        trigger_source: str = "user_request",
        requested_count: int = 1,
        pre_batch_sha: str | None = None,
        thread_id: str = "default",
        status: str = "scouting",
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        src = str(trigger_source or "user_request").strip().lower()
        if src not in VALID_RSI_TRIGGER_SOURCES:
            raise ValueError(f"Invalid RSI trigger_source: {trigger_source!r}")
        st = str(status or "scouting").strip().lower()
        if st not in VALID_RSI_CAMPAIGN_STATUSES:
            raise ValueError(f"Invalid RSI campaign status: {status!r}")
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO rsi_campaigns (
                    created_at, updated_at, goal, trigger_source, status,
                    requested_count, pre_batch_sha, thread_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    now_iso,
                    str(goal or ""),
                    src,
                    st,
                    max(1, int(requested_count)),
                    pre_batch_sha,
                    str(thread_id or "default").strip() or "default",
                ),
            )
            cid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM rsi_campaigns WHERE id = ?", (cid,)).fetchone()
        return self._row_to_rsi_campaign_dict(row)

    def update_rsi_campaign(
        self,
        campaign_id: int,
        *,
        status: Any = _RSI_UNSET,
        total_runs: Any = _RSI_UNSET,
        merged_runs: Any = _RSI_UNSET,
        failed_runs: Any = _RSI_UNSET,
        pre_batch_sha: Any = _RSI_UNSET,
        summary: Any = _RSI_UNSET,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]
        if status is not _RSI_UNSET:
            st = str(status).strip().lower()
            if st not in VALID_RSI_CAMPAIGN_STATUSES:
                raise ValueError(f"Invalid RSI campaign status: {status!r}")
            sets.append("status = ?")
            params.append(st)
        if total_runs is not _RSI_UNSET:
            sets.append("total_runs = ?")
            params.append(max(0, int(total_runs)))
        if merged_runs is not _RSI_UNSET:
            sets.append("merged_runs = ?")
            params.append(max(0, int(merged_runs)))
        if failed_runs is not _RSI_UNSET:
            sets.append("failed_runs = ?")
            params.append(max(0, int(failed_runs)))
        if pre_batch_sha is not _RSI_UNSET:
            sets.append("pre_batch_sha = ?")
            params.append(None if pre_batch_sha is None else str(pre_batch_sha))
        if summary is not _RSI_UNSET:
            sets.append("summary = ?")
            params.append(str(summary or ""))
        params.append(int(campaign_id))
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE rsi_campaigns SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM rsi_campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
        return self._row_to_rsi_campaign_dict(row) if row is not None else None

    def get_rsi_campaign(self, campaign_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM rsi_campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
        return self._row_to_rsi_campaign_dict(row) if row is not None else None

    def list_rsi_campaigns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT * FROM rsi_campaigns ORDER BY id DESC LIMIT ?",
                (eff_limit,),
            ).fetchall()
        return [self._row_to_rsi_campaign_dict(r) for r in rows]

    @staticmethod
    def _row_to_rsi_backlog_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            files = json.loads(str(row["suggested_files_json"] or "[]"))
        except (json.JSONDecodeError, TypeError, ValueError):
            files = []
        try:
            evidence = json.loads(str(row["evidence_json"] or "{}"))
        except (json.JSONDecodeError, TypeError, ValueError):
            evidence = {}
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "fingerprint": str(row["fingerprint"]),
            "source": str(row["source"]),
            "priority": int(row["priority"]),
            "status": str(row["status"]),
            "title": str(row["title"]),
            "problem_statement": str(row["problem_statement"] or ""),
            "suggested_files": [str(f) for f in files] if isinstance(files, list) else [],
            "evidence": evidence if isinstance(evidence, dict) else {},
            "occurrence_count": int(row["occurrence_count"] or 1),
            "linked_run_id": int(row["linked_run_id"]) if row["linked_run_id"] is not None else None,
        }

    def upsert_rsi_backlog_item(
        self,
        *,
        fingerprint: str,
        title: str,
        problem_statement: str = "",
        source: str = "code_audit",
        priority: int = 5,
        suggested_files: Sequence[str] = (),
        evidence: Mapping[str, Any] | None = None,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        fp = str(fingerprint or "").strip() or hashlib.sha256(f"{source}:{title}".encode("utf-8")).hexdigest()[:24]
        clean_title = str(title or "").strip()[:200] or "RSI improvement item"
        clean_prob = str(problem_statement or "").strip()[:4000]
        clean_src = str(source or "code_audit").strip().lower() or "code_audit"
        eff_prio = max(1, min(10, int(priority)))
        files_json = json.dumps([str(f) for f in suggested_files if str(f).strip()][:20], ensure_ascii=True)
        ev_json = json.dumps(dict(evidence or {}), ensure_ascii=True, sort_keys=True)
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM rsi_backlog WHERE fingerprint = ?",
                (fp,),
            ).fetchone()
            if existing is not None:
                new_prio = max(int(existing["priority"]), eff_prio)
                new_count = int(existing["occurrence_count"] or 1) + 1
                ex_status = str(existing["status"])
                new_status = "open" if ex_status == "dismissed" else ex_status
                try:
                    ex_ev = json.loads(str(existing["evidence_json"] or "{}"))
                    if not isinstance(ex_ev, dict):
                        ex_ev = {}
                except (json.JSONDecodeError, TypeError, ValueError):
                    ex_ev = {}
                merged_ev = {**ex_ev, **dict(evidence or {})}
                merged_ev_json = json.dumps(merged_ev, ensure_ascii=True, sort_keys=True)
                has_new_files = bool([str(f) for f in suggested_files if str(f).strip()])
                conn.execute(
                    """
                    UPDATE rsi_backlog
                    SET updated_at = ?, priority = ?, occurrence_count = ?, status = ?,
                        problem_statement = CASE WHEN ? != '' THEN ? ELSE problem_statement END,
                        suggested_files_json = CASE WHEN ? THEN ? ELSE suggested_files_json END,
                        evidence_json = ?
                    WHERE id = ?
                    """,
                    (
                        now_iso,
                        new_prio,
                        new_count,
                        new_status,
                        clean_prob,
                        clean_prob,
                        1 if has_new_files else 0,
                        files_json,
                        merged_ev_json,
                        int(existing["id"]),
                    ),
                )
                row = conn.execute("SELECT * FROM rsi_backlog WHERE id = ?", (int(existing["id"]),)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO rsi_backlog (
                        created_at, updated_at, fingerprint, source, priority, status,
                        title, problem_statement, suggested_files_json, evidence_json, occurrence_count
                    )
                    VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, 1)
                    """,
                    (now_iso, now_iso, fp, clean_src, eff_prio, clean_title, clean_prob, files_json, ev_json),
                )
                row = conn.execute("SELECT * FROM rsi_backlog WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        return self._row_to_rsi_backlog_dict(row)

    def get_rsi_backlog_item(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM rsi_backlog WHERE id = ?", (int(item_id),)).fetchone()
        return self._row_to_rsi_backlog_dict(row) if row is not None else None

    def list_rsi_backlog(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None and str(status).strip() and str(status).strip().lower() != "all":
            st = str(status).strip().lower()
            if st not in VALID_RSI_BACKLOG_STATUSES:
                raise ValueError(f"Invalid RSI backlog status: {status!r}")
            clauses.append("status = ?")
            params.append(st)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM rsi_backlog {where_sql} ORDER BY priority DESC, occurrence_count DESC, id DESC LIMIT ?"
        params.append(eff_limit)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_rsi_backlog_dict(r) for r in rows]

    def update_rsi_backlog_item(
        self,
        item_id: int,
        *,
        status: Any = _RSI_UNSET,
        priority: Any = _RSI_UNSET,
        linked_run_id: Any = _RSI_UNSET,
        evidence: Any = _RSI_UNSET,
        suggested_files: Any = _RSI_UNSET,
        problem_statement: Any = _RSI_UNSET,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]
        if status is not _RSI_UNSET:
            st = str(status).strip().lower()
            if st not in VALID_RSI_BACKLOG_STATUSES:
                raise ValueError(f"Invalid RSI backlog status: {status!r}")
            sets.append("status = ?")
            params.append(st)
        if priority is not _RSI_UNSET:
            sets.append("priority = ?")
            params.append(max(1, min(10, int(priority))))
        if linked_run_id is not _RSI_UNSET:
            sets.append("linked_run_id = ?")
            params.append(None if linked_run_id is None else int(linked_run_id))
        if evidence is not _RSI_UNSET:
            ev_dict = dict(evidence) if isinstance(evidence, Mapping) else {}
            sets.append("evidence_json = ?")
            params.append(json.dumps(ev_dict, ensure_ascii=True, sort_keys=True))
        if suggested_files is not _RSI_UNSET:
            f_list = [str(f).strip() for f in (suggested_files or ()) if str(f).strip()][:20]
            sets.append("suggested_files_json = ?")
            params.append(json.dumps(f_list, ensure_ascii=True))
        if problem_statement is not _RSI_UNSET:
            sets.append("problem_statement = ?")
            params.append(str(problem_statement or "").strip()[:4000])
        params.append(int(item_id))
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE rsi_backlog SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM rsi_backlog WHERE id = ?", (int(item_id),)).fetchone()
        return self._row_to_rsi_backlog_dict(row) if row is not None else None

    def recover_orphaned_in_progress_backlog(
        self,
        active_run_ids: Sequence[int] = (),
        *,
        now: float | int | datetime | str | None = None,
    ) -> int:
        """Reset `in_progress` backlog items whose linked RSI run is not active (or mark resolved if merged)."""
        active_set = {int(r) for r in active_run_ids if not isinstance(r, bool)}
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        recovered = 0
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT id, linked_run_id FROM rsi_backlog WHERE status = 'in_progress'"
            ).fetchall()
            for r in rows:
                bid = int(r["id"])
                lrid = int(r["linked_run_id"]) if r["linked_run_id"] is not None else None
                if lrid is not None and lrid in active_set:
                    continue
                target_status = "open"
                keep_run_id = None
                if lrid is not None:
                    run_row = conn.execute(
                        "SELECT status FROM rsi_runs WHERE id = ?",
                        (lrid,),
                    ).fetchone()
                    if run_row is not None and str(run_row["status"] or "").lower() == "merged":
                        target_status = "resolved"
                        keep_run_id = lrid
                conn.execute(
                    "UPDATE rsi_backlog SET status = ?, linked_run_id = ?, updated_at = ? WHERE id = ?",
                    (target_status, keep_run_id, now_iso, bid),
                )
                recovered += 1
        return recovered

    def render_rsi_backlog_markdown(self, target_path: Path | str) -> None:
        items = self.list_rsi_backlog(limit=60)
        lines = ["# Kiri Autonomous RSI Backlog", ""]
        if not items:
            lines.append("_No open or recorded RSI backlog items yet._")
        else:
            for it in items:
                files = ", ".join(it["suggested_files"][:5]) if it["suggested_files"] else "auto"
                lines.append(
                    f"- [#{it['id']}] **[{it['status'].upper()} | P{it['priority']} | x{it['occurrence_count']}]** "
                    f"{it['title']} (`{it['source']}`; files: `{files}`)"
                )
                if it["problem_statement"]:
                    lines.append(f"  - {it['problem_statement'][:260]}")
        out_path = Path(target_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, out_path)

    def count_rsi_runs_today(
        self,
        *,
        trigger_source: str | None = None,
        now_utc: datetime | None = None,
    ) -> int:
        day_prefix = _to_utc_datetime(now_utc, self._clock).strftime("%Y-%m-%d")
        clauses = ["created_at LIKE ?", _RSI_QUOTA_ELIGIBLE_SQL]
        params: list[Any] = [f"{day_prefix}%"]
        if trigger_source is not None:
            src = str(trigger_source).strip().lower()
            if src not in VALID_RSI_TRIGGER_SOURCES:
                raise ValueError(f"Invalid RSI trigger_source: {trigger_source!r}")
            clauses.append("trigger_source = ?")
            params.append(src)
        where_sql = " AND ".join(clauses)
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                f"SELECT COUNT(*) FROM rsi_runs WHERE {where_sql}",
                params,
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def latest_rsi_run_time(self, *, trigger_source: str | None = None) -> str | None:
        clauses: list[str] = [_RSI_QUOTA_ELIGIBLE_SQL]
        params: list[Any] = []
        if trigger_source is not None:
            src = str(trigger_source).strip().lower()
            if src not in VALID_RSI_TRIGGER_SOURCES:
                raise ValueError(f"Invalid RSI trigger_source: {trigger_source!r}")
            clauses.append("trigger_source = ?")
            params.append(src)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                f"SELECT created_at FROM rsi_runs {where_sql} ORDER BY created_at DESC, id DESC LIMIT 1",
                params,
            ).fetchone()
        return str(row["created_at"]) if row is not None and row["created_at"] else None

    # ------------------------------------------------------------------
    # v3 Inner Life, Episodic Diary, Open Loops, Daily Engagement & App Usage
    # ------------------------------------------------------------------

    def load_inner_life_state(self) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM inner_life_state WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "energy": float(row["energy"]),
            "curiosity": float(row["curiosity"]),
            "warmth": float(row["warmth"]),
            "focus_sync": float(row["focus_sync"]),
            "restlessness": float(row["restlessness"]),
            "last_evaluated_ts": float(row["last_evaluated_ts"]),
            "last_event_topic": str(row["last_event_topic"] or ""),
            "updated_at": str(row["updated_at"]),
        }

    def save_inner_life_state(
        self,
        axes: Mapping[str, float],
        *,
        last_evaluated_ts: float,
        last_event_topic: str = "",
        now: Any = None,
    ) -> None:
        if isinstance(last_evaluated_ts, bool) or not math.isfinite(float(last_evaluated_ts)):
            raise ValueError(f"last_evaluated_ts must be finite, got {last_evaluated_ts!r}")
        clamped: dict[str, float] = {}
        for key, default_val in _INNER_LIFE_AXIS_DEFAULTS.items():
            raw = axes.get(key, default_val)
            if isinstance(raw, bool):
                raise ValueError(f"Axis {key!r} must be numeric, got {raw!r}")
            val = float(raw)
            if not math.isfinite(val):
                raise ValueError(f"Axis {key!r} must be finite, got {raw!r}")
            clamped[key] = max(0.0, min(1.0, val))

        updated_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        topic_clean = str(last_event_topic or "").strip()[:120]
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO inner_life_state (
                    id, energy, curiosity, warmth, focus_sync, restlessness,
                    last_evaluated_ts, last_event_topic, updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clamped["energy"],
                    clamped["curiosity"],
                    clamped["warmth"],
                    clamped["focus_sync"],
                    clamped["restlessness"],
                    float(last_evaluated_ts),
                    topic_clean,
                    updated_iso,
                ),
            )

    def load_affect_state(self) -> dict[str, Any] | None:
        """Load persisted v4 multi-timescale affect_state singleton, or None if not yet stored."""
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM affect_state WHERE id = 1").fetchone()
        if row is None:
            return None

        def _load_json(raw: Any, fallback: Any) -> Any:
            try:
                return json.loads(str(raw))
            except (json.JSONDecodeError, TypeError, ValueError):
                return fallback

        mu_neuro = _load_json(row["mu_neuro_json"], [0.55, 0.50, 0.35, 0.20, 0.50])
        q_vesicle = _load_json(row["q_vesicle_json"], [1.0, 1.0, 1.0, 1.0, 1.0])
        tanks = _load_json(row["tanks_json"], [0.78, 0.75, 0.72, 0.72, 0.60])
        z_hat = _load_json(row["z_hat_json"], [0.10, 0.10, 1.00, 0.15, 0.00, 0.50, 0.50, 0.00, 0.00, 0.00])
        r_reflex = _load_json(row["r_reflex_json"], [0.0, 0.0])
        p_a = _load_json(row["p_a_json"], [0.0, 0.0, 0.0])
        p_b = _load_json(row["p_b_json"], [0.0, 0.0, 0.0])
        circadian_prior = _load_json(row["circadian_prior_json"], {})
        autobiographical = _load_json(row["autobiographical_json"], [])

        return {
            "id": int(row["id"]),
            "serotonin": float(row["serotonin"]),
            "dopamine": float(row["dopamine"]),
            "noradrenaline": float(row["noradrenaline"]),
            "cortisol": float(row["cortisol"]),
            "oxytocin": float(row["oxytocin"]),
            "allostatic_load": float(row["allostatic_load"]),
            "mu_neuro": mu_neuro if isinstance(mu_neuro, list) else [0.55, 0.50, 0.35, 0.20, 0.50],
            "mu_neuro_json": str(row["mu_neuro_json"]),
            "q_vesicle": q_vesicle if isinstance(q_vesicle, list) else [1.0, 1.0, 1.0, 1.0, 1.0],
            "q_vesicle_json": str(row["q_vesicle_json"]),
            "tanks": tanks if isinstance(tanks, list) else [0.78, 0.75, 0.72, 0.72, 0.60],
            "tanks_json": str(row["tanks_json"]),
            "z_hat": z_hat if isinstance(z_hat, list) else [0.10, 0.10, 1.00, 0.15, 0.00, 0.50, 0.50, 0.00, 0.00, 0.00],
            "z_hat_json": str(row["z_hat_json"]),
            "last_err_norm": float(row["last_err_norm"]),
            "r_reflex": r_reflex if isinstance(r_reflex, list) else [0.0, 0.0],
            "r_reflex_json": str(row["r_reflex_json"]),
            "p_a": p_a if isinstance(p_a, list) else [0.0, 0.0, 0.0],
            "p_a_json": str(row["p_a_json"]),
            "p_b": p_b if isinstance(p_b, list) else [0.0, 0.0, 0.0],
            "p_b_json": str(row["p_b_json"]),
            "f_bar": float(row["f_bar"]),
            "f_dot": float(row["f_dot"]),
            "f_dot_bar": float(row["f_dot_bar"]),
            "f_ddot": float(row["f_ddot"]),
            "policy_gamma": float(row["policy_gamma"]),
            "s_att": float(row["s_att"]),
            "a_att": float(row["a_att"]),
            "rec_var_ewma": float(row["rec_var_ewma"]),
            "circadian_prior": circadian_prior if isinstance(circadian_prior, dict) else {},
            "circadian_prior_json": str(row["circadian_prior_json"]),
            "autobiographical": autobiographical if isinstance(autobiographical, list) else [],
            "autobiographical_json": str(row["autobiographical_json"]),
            "last_wall_ts": float(row["last_wall_ts"]),
            "updated_at": str(row["updated_at"]),
        }

    def save_affect_state(
        self,
        state: Mapping[str, Any] | Any,
        *,
        now: Any = None,
    ) -> None:
        """Persist v4 affect_state singleton from a KiriAffectEngine or mapping."""
        if hasattr(state, "to_db_dict") and callable(state.to_db_dict):
            data: Mapping[str, Any] = state.to_db_dict()
        elif isinstance(state, Mapping):
            data = state
        else:
            raise TypeError(f"Expected Mapping or KiriAffectEngine with to_db_dict(), got {type(state).__name__}")

        def _req_float(key: str, default: float, lo: float, hi: float) -> float:
            raw = data.get(key, default)
            if isinstance(raw, bool):
                raise ValueError(f"affect_state field {key!r} must be numeric, got {raw!r}")
            val = float(raw)
            if not math.isfinite(val):
                raise ValueError(f"affect_state field {key!r} must be finite, got {raw!r}")
            return max(lo, min(hi, val))

        def _encode_json_field(parsed_key: str, json_key: str, default_val: Any) -> str:
            if parsed_key in data and data[parsed_key] is not None:
                return json.dumps(data[parsed_key], ensure_ascii=True, separators=(",", ":"))
            if json_key in data and isinstance(data[json_key], str) and data[json_key].strip():
                return data[json_key].strip()
            return json.dumps(default_val, ensure_ascii=True, separators=(",", ":"))

        raw_ts = data.get("last_wall_ts")
        if raw_ts is None:
            last_wall_ts = float(self._clock())
        else:
            if isinstance(raw_ts, bool):
                raise ValueError(f"last_wall_ts must be numeric, got {raw_ts!r}")
            last_wall_ts = float(raw_ts)
            if not math.isfinite(last_wall_ts):
                raise ValueError(f"last_wall_ts must be finite, got {raw_ts!r}")

        updated_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))

        params = (
            _req_float("serotonin", 0.55, 0.0, 1.0),
            _req_float("dopamine", 0.50, 0.0, 1.0),
            _req_float("noradrenaline", 0.35, 0.0, 1.0),
            _req_float("cortisol", 0.20, 0.0, 1.0),
            _req_float("oxytocin", 0.50, 0.0, 1.0),
            _req_float("allostatic_load", 0.05, 0.0, 1.0),
            _encode_json_field("mu_neuro", "mu_neuro_json", [0.55, 0.50, 0.35, 0.20, 0.50]),
            _encode_json_field("q_vesicle", "q_vesicle_json", [1.0, 1.0, 1.0, 1.0, 1.0]),
            _encode_json_field("tanks", "tanks_json", [0.78, 0.75, 0.72, 0.72, 0.60]),
            _encode_json_field(
                "z_hat", "z_hat_json", [0.10, 0.10, 1.00, 0.15, 0.00, 0.50, 0.50, 0.00, 0.00, 0.00]
            ),
            _req_float("last_err_norm", 0.0, 0.0, 1e6),
            _encode_json_field("r_reflex", "r_reflex_json", [0.0, 0.0]),
            _encode_json_field("p_a", "p_a_json", [0.0, 0.0, 0.0]),
            _encode_json_field("p_b", "p_b_json", [0.0, 0.0, 0.0]),
            _req_float("f_bar", 0.08, 0.0, 1e6),
            _req_float("f_dot", 0.0, -2.0, 2.0),
            _req_float("f_dot_bar", 0.0, -2.0, 2.0),
            _req_float("f_ddot", 0.0, -2.0, 2.0),
            _req_float("policy_gamma", 1.0, 0.20, 2.00),
            _req_float("s_att", 0.55, 0.0, 1.0),
            _req_float("a_att", 0.30, 0.0, 1.0),
            _req_float("rec_var_ewma", 0.04, 0.0, 1.0),
            _encode_json_field("circadian_prior", "circadian_prior_json", {}),
            _encode_json_field("autobiographical", "autobiographical_json", []),
            last_wall_ts,
            updated_iso,
        )

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO affect_state (
                    id, serotonin, dopamine, noradrenaline, cortisol, oxytocin,
                    allostatic_load, mu_neuro_json, q_vesicle_json, tanks_json,
                    z_hat_json, last_err_norm, r_reflex_json, p_a_json, p_b_json,
                    f_bar, f_dot, f_dot_bar, f_ddot, policy_gamma,
                    s_att, a_att, rec_var_ewma, circadian_prior_json,
                    autobiographical_json, last_wall_ts, updated_at
                )
                VALUES (
                    1, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?
                )
                """,
                params,
            )

    @staticmethod
    def _row_to_episodic_diary_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        try:
            mood_snap = json.loads(str(row["mood_snapshot_json"] or "{}"))
        except (json.JSONDecodeError, TypeError, ValueError):
            mood_snap = {}
        try:
            highlights = json.loads(str(row["highlights_json"] or "[]"))
        except (json.JSONDecodeError, TypeError, ValueError):
            highlights = []
        try:
            turn_ids = json.loads(str(row["source_turn_ids_json"] or "[]"))
        except (json.JSONDecodeError, TypeError, ValueError):
            turn_ids = []
        raw_sb = str(row["self_belief_delta_json"] or "[]") if "self_belief_delta_json" in keys else "[]"
        try:
            sb_deltas = json.loads(raw_sb)
        except (json.JSONDecodeError, TypeError, ValueError):
            sb_deltas = []
        return {
            "id": int(row["id"]),
            "diary_date": str(row["diary_date"]),
            "entry_text": str(row["entry_text"]),
            "mood_snapshot": mood_snap if isinstance(mood_snap, dict) else {},
            "mood_snapshot_json": str(row["mood_snapshot_json"] or "{}"),
            "highlights": [str(h) for h in highlights] if isinstance(highlights, list) else [],
            "highlights_json": str(row["highlights_json"] or "[]"),
            "source_turn_ids": [
                int(x) for x in turn_ids if not isinstance(x, bool) and int(x) > 0
            ]
            if isinstance(turn_ids, list)
            else [],
            "source_turn_ids_json": str(row["source_turn_ids_json"] or "[]"),
            "source_trust": str(row["source_trust"] or "trusted_only"),
            "surfaced_at": str(row["surfaced_at"]) if row["surfaced_at"] is not None else None,
            "created_at": str(row["created_at"]),
            "valence": float(row["valence"]) if "valence" in keys and row["valence"] is not None else 0.0,
            "arousal": float(row["arousal"]) if "arousal" in keys and row["arousal"] is not None else 0.35,
            "unresolved_tension": (
                float(row["unresolved_tension"])
                if "unresolved_tension" in keys and row["unresolved_tension"] is not None
                else 0.0
            ),
            "self_belief_delta": [str(s) for s in sb_deltas] if isinstance(sb_deltas, list) else [],
            "self_belief_delta_json": raw_sb,
        }

    def upsert_episodic_diary(
        self,
        *,
        diary_date: str,
        entry_text: str,
        mood_snapshot: Mapping[str, Any] | None = None,
        highlights: Sequence[str] = (),
        source_turn_ids: Sequence[int] = (),
        surfaced_at: str | None = None,
        now: Any = None,
        valence: float = 0.0,
        arousal: float = 0.35,
        unresolved_tension: float = 0.0,
        self_belief_delta: Sequence[str] = (),
    ) -> dict[str, Any]:
        clean_date = str(diary_date or "").strip()
        if not clean_date:
            raise ValueError("diary_date must not be empty.")
        clean_text = str(entry_text or "").strip()
        if not clean_text:
            raise ValueError("entry_text must not be empty.")
        mood_json = json.dumps(
            dict(mood_snapshot or {}), ensure_ascii=True, separators=(",", ":"), sort_keys=True
        )
        highlights_list = [str(h).strip() for h in highlights if str(h).strip()]
        highlights_json = json.dumps(highlights_list, ensure_ascii=True, separators=(",", ":"))
        norm_turns = [
            int(tid)
            for tid in source_turn_ids
            if not isinstance(tid, bool) and int(tid) > 0
        ]
        turns_json = json.dumps(norm_turns, separators=(",", ":"))
        sb_list = [str(s).strip() for s in self_belief_delta if str(s).strip()]
        sb_json = json.dumps(sb_list, ensure_ascii=True, separators=(",", ":"))
        val_c = max(-1.0, min(1.0, float(valence) if math.isfinite(float(valence)) else 0.0))
        aro_c = max(0.0, min(1.0, float(arousal) if math.isfinite(float(arousal)) else 0.35))
        tens_c = max(0.0, min(1.0, float(unresolved_tension) if math.isfinite(float(unresolved_tension)) else 0.0))
        created_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        surfaced_val = str(surfaced_at).strip() if surfaced_at is not None and str(surfaced_at).strip() else None

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO episodic_diary (
                    diary_date, entry_text, mood_snapshot_json, highlights_json,
                    source_turn_ids_json, source_trust, surfaced_at, created_at,
                    valence, arousal, unresolved_tension, self_belief_delta_json
                )
                VALUES (?, ?, ?, ?, ?, 'trusted_only', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(diary_date) DO UPDATE SET
                    entry_text = excluded.entry_text,
                    mood_snapshot_json = excluded.mood_snapshot_json,
                    highlights_json = excluded.highlights_json,
                    source_turn_ids_json = excluded.source_turn_ids_json,
                    surfaced_at = COALESCE(excluded.surfaced_at, episodic_diary.surfaced_at),
                    valence = excluded.valence,
                    arousal = excluded.arousal,
                    unresolved_tension = excluded.unresolved_tension,
                    self_belief_delta_json = excluded.self_belief_delta_json
                """,
                (
                    clean_date,
                    clean_text,
                    mood_json,
                    highlights_json,
                    turns_json,
                    surfaced_val,
                    created_iso,
                    val_c,
                    aro_c,
                    tens_c,
                    sb_json,
                ),
            )
            row = conn.execute(
                "SELECT * FROM episodic_diary WHERE diary_date = ?",
                (clean_date,),
            ).fetchone()
        return self._row_to_episodic_diary_dict(row)

    def list_episodic_diary(self, *, limit: int = 30) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        with self._read_ctx() as conn:
            rows = conn.execute(
                "SELECT * FROM episodic_diary ORDER BY diary_date DESC, id DESC LIMIT ?",
                (eff_limit,),
            ).fetchall()
        return [self._row_to_episodic_diary_dict(r) for r in rows]

    def mark_diary_surfaced(self, diary_date: str, now: Any = None) -> bool:
        clean_date = str(diary_date or "").strip()
        if not clean_date:
            return False
        surfaced_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE episodic_diary SET surfaced_at = ? WHERE diary_date = ? AND surfaced_at IS NULL",
                (surfaced_iso, clean_date),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_open_loop_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "id": int(row["id"]),
            "topic": str(row["topic"]),
            "context_summary": str(row["context_summary"]),
            "source_type": str(row["source_type"]),
            "source_ref_id": int(row["source_ref_id"]) if row["source_ref_id"] is not None else None,
            "source_trust": str(row["source_trust"]),
            "status": str(row["status"]),
            "priority": int(row["priority"]),
            "surface_count": int(row["surface_count"]),
            "valence": float(row["valence"]) if "valence" in keys and row["valence"] is not None else 0.0,
            "unresolved_tension": (
                float(row["unresolved_tension"])
                if "unresolved_tension" in keys and row["unresolved_tension"] is not None
                else 0.0
            ),
            "rumination_count": (
                int(row["rumination_count"])
                if "rumination_count" in keys and row["rumination_count"] is not None
                else 0
            ),
            "subvocal_seed": (
                str(row["subvocal_seed"] or "")
                if "subvocal_seed" in keys and row["subvocal_seed"] is not None
                else ""
            ),
            "created_at": float(row["created_at"]),
            "last_surfaced_at": (
                float(row["last_surfaced_at"]) if row["last_surfaced_at"] is not None else None
            ),
            "cooldown_until": (
                float(row["cooldown_until"]) if row["cooldown_until"] is not None else None
            ),
            "resolved_at": float(row["resolved_at"]) if row["resolved_at"] is not None else None,
        }

    def create_open_loop(
        self,
        *,
        topic: str,
        context_summary: str,
        source_type: str,
        source_trust: str,
        source_ref_id: int | None = None,
        priority: int = 5,
        now: Any = None,
        valence: float = 0.0,
        unresolved_tension: float = 0.0,
        rumination_count: int = 0,
        subvocal_seed: str = "",
    ) -> dict[str, Any]:
        clean_topic = _normalize_activity_summary(topic, max_len=100)
        if not clean_topic:
            raise ValueError("open_loop topic must not be empty.")
        clean_ctx = _normalize_activity_summary(context_summary, max_len=240)
        if not clean_ctx:
            raise ValueError("open_loop context_summary must not be empty.")
        stype = str(source_type or "").strip().lower()
        if stype not in VALID_OPEN_LOOP_SOURCE_TYPES:
            raise ValueError(f"Invalid open_loop source_type: {source_type!r}")
        strust = str(source_trust or "").strip().lower()
        if strust == "external_untrusted":
            raise ProvenanceError("external_untrusted cannot create open_loops.")
        if strust not in VALID_OPEN_LOOP_TRUSTS:
            raise ValueError(f"Invalid open_loop source_trust: {source_trust!r}")
        if isinstance(priority, bool) or not isinstance(priority, int) or not (1 <= priority <= 10):
            raise ValueError(f"priority must be an integer between 1 and 10, got {priority!r}")
        ref_id: int | None = None
        if source_ref_id is not None:
            if isinstance(source_ref_id, bool):
                raise ValueError(f"Invalid source_ref_id: {source_ref_id!r}")
            ref_id = int(source_ref_id)

        val_c = max(-1.0, min(1.0, float(valence) if math.isfinite(float(valence)) else 0.0))
        tens_c = max(0.0, min(1.0, float(unresolved_tension) if math.isfinite(float(unresolved_tension)) else 0.0))
        rum_c = 0 if isinstance(rumination_count, bool) else max(0, int(rumination_count))
        seed_clean = _normalize_activity_summary(subvocal_seed, max_len=320) if subvocal_seed else ""

        ts = _to_unix_ts(now, self._clock)
        with self._write_tx() as conn:
            active_rows = conn.execute(
                """
                SELECT id FROM open_loops
                WHERE status IN ('open', 'surfaced')
                ORDER BY priority ASC, created_at ASC, id ASC
                """
            ).fetchall()
            while len(active_rows) >= 25:
                victim_id = int(active_rows[0]["id"])
                conn.execute(
                    "UPDATE open_loops SET status = 'expired', resolved_at = ? WHERE id = ?",
                    (ts, victim_id),
                )
                active_rows = active_rows[1:]

            cur = conn.execute(
                """
                INSERT INTO open_loops (
                    topic, context_summary, source_type, source_ref_id, source_trust,
                    status, priority, surface_count,
                    valence, unresolved_tension, rumination_count, subvocal_seed, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'open', ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    clean_topic,
                    clean_ctx,
                    stype,
                    ref_id,
                    strust,
                    priority,
                    val_c,
                    tens_c,
                    rum_c,
                    seed_clean,
                    ts,
                ),
            )
            lid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM open_loops WHERE id = ?", (lid,)).fetchone()
        return self._row_to_open_loop_dict(row)

    def list_open_loops(
        self,
        *,
        statuses: Sequence[str] = ("open", "surfaced"),
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        if isinstance(statuses, str):
            raw_statuses = [statuses]
        else:
            raw_statuses = list(statuses)
        clean_statuses: list[str] = []
        for s in raw_statuses:
            st = str(s).strip().lower()
            if not st:
                continue
            if st not in VALID_OPEN_LOOP_STATUSES:
                raise ValueError(f"Invalid open_loop status: {s!r}")
            if st not in clean_statuses:
                clean_statuses.append(st)
        if not clean_statuses:
            return []
        placeholders = ",".join("?" for _ in clean_statuses)
        sql = (
            f"SELECT * FROM open_loops WHERE status IN ({placeholders}) "
            "ORDER BY priority DESC, created_at DESC, id DESC LIMIT ?"
        )
        with self._read_ctx() as conn:
            rows = conn.execute(sql, [*clean_statuses, eff_limit]).fetchall()
        return [self._row_to_open_loop_dict(r) for r in rows]

    def surface_open_loop(
        self,
        loop_id: int,
        *,
        cooldown_s: float = 64800.0,
        now: Any = None,
    ) -> dict[str, Any] | None:
        ts = _to_unix_ts(now, self._clock)
        cooldown_until = ts + max(0.0, float(cooldown_s))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE open_loops
                SET status = 'surfaced',
                    surface_count = surface_count + 1,
                    last_surfaced_at = ?,
                    cooldown_until = ?
                WHERE id = ? AND status IN ('open', 'surfaced')
                """,
                (ts, cooldown_until, int(loop_id)),
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM open_loops WHERE id = ?", (int(loop_id),)).fetchone()
        return self._row_to_open_loop_dict(row) if row is not None else None

    def resolve_open_loop(
        self,
        loop_id: int,
        *,
        status: str = "resolved",
        now: Any = None,
    ) -> bool:
        st = str(status or "").strip().lower()
        if st not in ("resolved", "dismissed", "expired"):
            raise ValueError(f"Invalid resolve status for open_loop: {status!r}")
        ts = _to_unix_ts(now, self._clock)
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE open_loops
                SET status = ?, resolved_at = ?
                WHERE id = ? AND status IN ('open', 'surfaced')
                """,
                (st, ts, int(loop_id)),
            )
            return cur.rowcount > 0

    def expire_stale_open_loops(
        self,
        *,
        max_age_days: int = 14,
        max_surfaces: int = 3,
        now: Any = None,
    ) -> int:
        ts = _to_unix_ts(now, self._clock)
        age_cutoff = ts - max(0, int(max_age_days)) * 86400.0
        eff_max_surfaces = max(1, int(max_surfaces))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE open_loops
                SET status = 'expired', resolved_at = ?
                WHERE status IN ('open', 'surfaced')
                  AND (created_at <= ? OR surface_count >= ?)
                """,
                (ts, age_cutoff, eff_max_surfaces),
            )
            return int(cur.rowcount or 0)

    def prune_minor_unresolved_tensions(self, *, threshold: float = 0.25) -> dict[str, int]:
        """NREM interference pruning: zero unresolved_tension < threshold on trusted memories & active open_loops (§7.1)."""
        thr = max(0.0, min(1.0, float(threshold) if math.isfinite(float(threshold)) else 0.25))
        with self._write_tx() as conn:
            cur_mem = conn.execute(
                """
                UPDATE memories
                SET unresolved_tension = 0.0
                WHERE provenance != 'external_untrusted'
                  AND unresolved_tension > 0.0
                  AND unresolved_tension < ?
                """,
                (thr,),
            )
            cur_loops = conn.execute(
                """
                UPDATE open_loops
                SET unresolved_tension = 0.0
                WHERE status IN ('open', 'surfaced')
                  AND unresolved_tension > 0.0
                  AND unresolved_tension < ?
                """,
                (thr,),
            )
        return {
            "memories_pruned": int(cur_mem.rowcount or 0),
            "open_loops_pruned": int(cur_loops.rowcount or 0),
        }

    def update_open_loop_affect(
        self,
        loop_id: int,
        *,
        unresolved_tension: float | None = None,
        tension_scale: float | None = None,
        subvocal_seed: str | None = None,
        increment_rumination: bool = False,
    ) -> dict[str, Any] | None:
        """Update unresolved_tension, subvocal_seed, and/or rumination_count on an active open_loop."""
        lid = int(loop_id)
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM open_loops WHERE id = ? AND status IN ('open', 'surfaced')",
                (lid,),
            ).fetchone()
            if row is None:
                return None
            cur_u = float(row["unresolved_tension"] if row["unresolved_tension"] is not None else 0.0)
            new_u = cur_u
            if unresolved_tension is not None and not isinstance(unresolved_tension, bool):
                val = float(unresolved_tension)
                if math.isfinite(val):
                    new_u = max(0.0, min(1.0, val))
            elif tension_scale is not None and not isinstance(tension_scale, bool):
                sc = float(tension_scale)
                if math.isfinite(sc) and sc >= 0.0:
                    new_u = max(0.0, min(1.0, cur_u * sc))

            sets: list[str] = ["unresolved_tension = ?"]
            params: list[Any] = [new_u]
            if subvocal_seed is not None:
                clean_seed = _normalize_activity_summary(subvocal_seed, max_len=320)
                sets.append("subvocal_seed = ?")
                params.append(clean_seed)
            if increment_rumination:
                sets.append("rumination_count = rumination_count + 1")

            params.append(lid)
            conn.execute(
                f"UPDATE open_loops SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            updated = conn.execute("SELECT * FROM open_loops WHERE id = ?", (lid,)).fetchone()
        return self._row_to_open_loop_dict(updated) if updated is not None else None

    def get_daily_engagement(self, date_str: str) -> dict[str, Any] | None:
        """Fetch a single calendar day's trusted daily_engagement record, or None if absent."""
        clean_date = str(date_str or "").strip()
        if not clean_date:
            return None
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM daily_engagement WHERE date_str = ?",
                (clean_date,),
            ).fetchone()
        if row is None:
            return None
        return {
            "date_str": str(row["date_str"]),
            "trusted_chats": int(row["trusted_chats"] or 0),
            "meaningful_chats": int(row["meaningful_chats"] or 0),
            "focus_minutes": float(row["focus_minutes"] or 0.0),
            "sessions_completed": int(row["sessions_completed"] or 0),
            "late_night_shared": bool(row["late_night_shared"]),
            "qualified": bool(row["qualified"]),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def record_daily_engagement(
        self,
        date_str: str,
        *,
        trusted_chats_delta: int = 0,
        meaningful_chats_delta: int = 0,
        focus_minutes_delta: float = 0.0,
        sessions_completed_delta: int = 0,
        late_night_shared: bool = False,
        now: Any = None,
    ) -> dict[str, Any]:
        clean_date = str(date_str or "").strip()
        if not clean_date:
            raise ValueError("date_str must not be empty.")
        if (
            isinstance(trusted_chats_delta, bool)
            or int(trusted_chats_delta) < 0
            or isinstance(meaningful_chats_delta, bool)
            or int(meaningful_chats_delta) < 0
            or isinstance(sessions_completed_delta, bool)
            or int(sessions_completed_delta) < 0
        ):
            raise ValueError("Engagement integer deltas must be non-negative.")
        if isinstance(focus_minutes_delta, bool) or float(focus_minutes_delta) < 0.0 or not math.isfinite(float(focus_minutes_delta)):
            raise ValueError("focus_minutes_delta must be a finite non-negative float.")

        ts = _to_unix_ts(now, self._clock)
        with self._write_tx() as conn:
            prev = conn.execute(
                "SELECT * FROM daily_engagement WHERE date_str = ?",
                (clean_date,),
            ).fetchone()
            prev_trusted = int(prev["trusted_chats"]) if prev is not None else 0
            prev_meaningful = int(prev["meaningful_chats"]) if prev is not None else 0
            prev_focus = float(prev["focus_minutes"]) if prev is not None else 0.0
            prev_sessions = int(prev["sessions_completed"]) if prev is not None else 0
            prev_late = bool(prev["late_night_shared"]) if prev is not None else False

            trusted_chats = prev_trusted + int(trusted_chats_delta)
            meaningful_chats = prev_meaningful + int(meaningful_chats_delta)
            focus_minutes = prev_focus + float(focus_minutes_delta)
            sessions_completed = prev_sessions + int(sessions_completed_delta)
            late_int = 1 if (prev_late or bool(late_night_shared)) else 0
            qualified = (
                1
                if (
                    meaningful_chats >= 2
                    or sessions_completed >= 1
                    or (focus_minutes >= 20.0 and trusted_chats >= 1)
                )
                else 0
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_engagement (
                    date_str, trusted_chats, meaningful_chats, focus_minutes,
                    sessions_completed, late_night_shared, qualified, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_date,
                    trusted_chats,
                    meaningful_chats,
                    focus_minutes,
                    sessions_completed,
                    late_int,
                    qualified,
                    ts,
                ),
            )
        return {
            "date_str": clean_date,
            "trusted_chats": trusted_chats,
            "meaningful_chats": meaningful_chats,
            "focus_minutes": focus_minutes,
            "sessions_completed": sessions_completed,
            "late_night_shared": bool(late_int),
            "qualified": bool(qualified),
            "updated_at": ts,
        }

    def get_v2_engagement_summary(self) -> dict[str, Any]:
        with self._lock:
            conn = self._require_conn()
            eng_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(qualified), 0) AS qualified_days,
                    COALESCE(SUM(trusted_chats), 0) AS total_trusted_chats,
                    COALESCE(SUM(meaningful_chats), 0) AS total_meaningful_chats,
                    COALESCE(SUM(sessions_completed), 0) AS sessions_completed,
                    COALESCE(SUM(focus_minutes), 0.0) AS total_focus_minutes
                FROM daily_engagement
                """
            ).fetchone()
            diary_row = conn.execute("SELECT COUNT(*) FROM episodic_diary").fetchone()

        summary: dict[str, Any] = {
            "qualified_days": int(eng_row["qualified_days"] or 0) if eng_row is not None else 0,
            "total_trusted_chats": int(eng_row["total_trusted_chats"] or 0) if eng_row is not None else 0,
            "total_meaningful_chats": int(eng_row["total_meaningful_chats"] or 0) if eng_row is not None else 0,
            "sessions_completed": int(eng_row["sessions_completed"] or 0) if eng_row is not None else 0,
            "total_focus_minutes": float(eng_row["total_focus_minutes"] or 0.0) if eng_row is not None else 0.0,
            "diary_entries": int(diary_row[0]) if diary_row is not None else 0,
        }
        v2_tier = compute_v2_familiarity_tier(summary)
        unlocked_props = list(_V2_BASE_PROPS if v2_tier == "new" else _V2_SETTLED_PROPS)
        summary["v2_tier"] = v2_tier
        summary["unlocked_props"] = unlocked_props
        return summary

    def upsert_app_usage_deltas(
        self,
        deltas: Sequence[tuple[str, str, str, int, int]],
        *,
        retention_days: int = 90,
        now: Any = None,
    ) -> int:
        if not deltas:
            return 0
        now_dt = _to_utc_datetime(now, self._clock)
        updated_iso = _format_utc_iso(now_dt)
        normalized_rows: list[tuple[str, str, str, int, int, str]] = []
        for day_local, process_name, bucket, active_seconds_delta, switch_count_delta in deltas:
            clean_day = str(day_local or "").strip()
            if not clean_day:
                continue
            raw_proc = str(process_name or "").replace("\\", "/").split("/")[-1].strip().lower()
            clean_proc = _ACTIVITY_CTRL_RE.sub("", raw_proc)[:80]
            if not clean_proc:
                continue
            clean_bucket = str(bucket or "other").strip().lower()
            if clean_bucket not in VALID_APP_USAGE_BUCKETS:
                raise ValueError(f"Invalid app_usage_daily bucket: {bucket!r}")
            sec_delta = max(0, int(active_seconds_delta))
            sw_delta = max(0, int(switch_count_delta))
            if sec_delta == 0 and sw_delta == 0:
                continue
            normalized_rows.append((clean_day, clean_proc, clean_bucket, sec_delta, sw_delta, updated_iso))

        if not normalized_rows:
            return 0

        cutoff_day = (now_dt - timedelta(days=max(1, int(retention_days)))).strftime("%Y-%m-%d")
        with self._write_tx() as conn:
            conn.executemany(
                """
                INSERT INTO app_usage_daily (
                    day_local, process_name, bucket, active_seconds, switch_count, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(day_local, process_name) DO UPDATE SET
                    bucket = excluded.bucket,
                    active_seconds = app_usage_daily.active_seconds + excluded.active_seconds,
                    switch_count = app_usage_daily.switch_count + excluded.switch_count,
                    updated_at = excluded.updated_at
                """,
                normalized_rows,
            )
            if int(retention_days) > 0:
                conn.execute("DELETE FROM app_usage_daily WHERE day_local < ?", (cutoff_day,))
        return len(normalized_rows)

    def query_app_usage_summary(
        self,
        *,
        days: int = 7,
        limit: int = 15,
        now: Any = None,
    ) -> dict[str, Any]:
        eff_days = max(1, min(30, int(days)))
        eff_limit = max(0, int(limit))
        ts = _to_unix_ts(now, self._clock)
        cutoff_day = (datetime.fromtimestamp(ts).date() - timedelta(days=eff_days - 1)).strftime("%Y-%m-%d")

        with self._lock:
            conn = self._require_conn()
            bucket_rows = conn.execute(
                """
                SELECT bucket, COALESCE(SUM(active_seconds), 0) AS total_seconds
                FROM app_usage_daily
                WHERE day_local >= ?
                GROUP BY bucket
                """,
                (cutoff_day,),
            ).fetchall()
            app_rows = (
                conn.execute(
                    """
                    SELECT
                        process_name,
                        MAX(bucket) AS bucket,
                        COALESCE(SUM(active_seconds), 0) AS total_seconds,
                        COALESCE(SUM(switch_count), 0) AS total_switches
                    FROM app_usage_daily
                    WHERE day_local >= ?
                    GROUP BY process_name
                    ORDER BY total_seconds DESC, process_name ASC
                    LIMIT ?
                    """,
                    (cutoff_day, eff_limit),
                ).fetchall()
                if eff_limit > 0
                else []
            )

        by_bucket: dict[str, int] = {b: 0 for b in VALID_APP_USAGE_BUCKETS}
        total_seconds = 0
        for row in bucket_rows:
            b = str(row["bucket"])
            secs = int(row["total_seconds"] or 0)
            if b in by_bucket:
                by_bucket[b] = secs
            total_seconds += secs

        top_apps = [
            {
                "process_name": str(r["process_name"]),
                "bucket": str(r["bucket"]),
                "active_seconds": int(r["total_seconds"] or 0),
                "switch_count": int(r["total_switches"] or 0),
            }
            for r in app_rows
        ]
        return {
            "days": eff_days,
            "since_day": cutoff_day,
            "total_active_seconds": total_seconds,
            "by_bucket": by_bucket,
            "top_apps": top_apps,
        }

    # ------------------------------------------------------------------
    # Projects & Persistent Project Runs Ledger
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_project_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "root_alias": str(row["root_alias"]),
            "slug": str(row["slug"]),
            "abs_path": str(row["abs_path"]),
            "description": str(row["description"] or ""),
            "origin": str(row["origin"]),
            "git_initialized": bool(row["git_initialized"]),
            "status": str(row["status"]),
        }

    @staticmethod
    def _row_to_project_run_dict(row: sqlite3.Row) -> dict[str, Any]:
        settings_raw = str(row["settings_json"] or "{}")
        try:
            settings = json.loads(settings_raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            settings = {}

        steps_raw = str(row["steps_json"] or "[]")
        try:
            steps = json.loads(steps_raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            steps = []

        denials_raw = str(row["soft_denials_json"] or "[]")
        try:
            soft_denials = json.loads(denials_raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            soft_denials = []

        pre_snap_raw = row["pre_snapshot_json"]
        pre_snapshot: dict[str, Any] | None = None
        if pre_snap_raw is not None:
            try:
                loaded_pre = json.loads(str(pre_snap_raw))
                if isinstance(loaded_pre, dict):
                    pre_snapshot = loaded_pre
            except (json.JSONDecodeError, TypeError, ValueError):
                pre_snapshot = None

        changed_raw = row["changed_files_json"]
        changed_files: list[str] | None = None
        if changed_raw is not None:
            try:
                loaded_ch = json.loads(str(changed_raw))
                if isinstance(loaded_ch, list):
                    changed_files = [str(x) for x in loaded_ch]
            except (json.JSONDecodeError, TypeError, ValueError):
                changed_files = None

        keys = row.keys()
        ver_raw = row["verification_json"] if "verification_json" in keys else None
        verification: dict[str, Any] | None = None
        if ver_raw is not None:
            try:
                loaded_ver = json.loads(str(ver_raw))
                if isinstance(loaded_ver, dict):
                    verification = loaded_ver
            except (json.JSONDecodeError, TypeError, ValueError):
                verification = None

        return {
            "id": int(row["id"]),
            "project_id": int(row["project_id"]),
            "parent_run_id": int(row["parent_run_id"]) if row["parent_run_id"] is not None else None,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "started_at": str(row["started_at"]) if row["started_at"] is not None else None,
            "finished_at": str(row["finished_at"]) if row["finished_at"] is not None else None,
            "trigger_source": str(row["trigger_source"]),
            "mode": str(row["mode"]),
            "transport": str(row["transport"]),
            "status": str(row["status"]),
            "task": str(row["task"]),
            "agy_conversation_id": (
                str(row["agy_conversation_id"]) if row["agy_conversation_id"] is not None else None
            ),
            "agy_version": str(row["agy_version"]) if row["agy_version"] is not None else None,
            "settings_json": settings_raw,
            "settings": settings if isinstance(settings, dict) else {},
            "steps_json": steps_raw,
            "steps": steps if isinstance(steps, list) else [],
            "soft_denials_json": denials_raw,
            "soft_denials": soft_denials if isinstance(soft_denials, list) else [],
            "response": str(row["response"] or ""),
            "error": str(row["error"]) if row["error"] is not None else None,
            "exit_code": int(row["exit_code"]) if row["exit_code"] is not None else None,
            "duration_s": float(row["duration_s"]) if row["duration_s"] is not None else None,
            "num_turns": int(row["num_turns"]) if row["num_turns"] is not None else None,
            "pre_snapshot_json": str(pre_snap_raw) if pre_snap_raw is not None else None,
            "pre_snapshot": pre_snapshot,
            "changed_files_json": str(changed_raw) if changed_raw is not None else None,
            "changed_files": changed_files,
            "notified": bool(row["notified"]),
            "batch_id": str(row["batch_id"]) if ("batch_id" in keys and row["batch_id"] is not None) else None,
            "worktree_path": (
                str(row["worktree_path"]) if ("worktree_path" in keys and row["worktree_path"] is not None) else None
            ),
            "branch_name": (
                str(row["branch_name"]) if ("branch_name" in keys and row["branch_name"] is not None) else None
            ),
            "base_sha": str(row["base_sha"]) if ("base_sha" in keys and row["base_sha"] is not None) else None,
            "builder_backend": str(row["builder_backend"] or "agy") if "builder_backend" in keys else "agy",
            "verification_json": str(ver_raw) if ver_raw is not None else None,
            "verification": verification,
            "merged_sha": str(row["merged_sha"]) if ("merged_sha" in keys and row["merged_sha"] is not None) else None,
        }

    def create_project(
        self,
        *,
        root_alias: str,
        slug: str,
        abs_path: str | Path,
        description: str = "",
        origin: str = "created",
        git_initialized: bool = False,
        status: str = "active",
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        alias = str(root_alias or "").strip().lower()
        if not alias:
            raise ValueError("root_alias must not be empty.")
        clean_slug = str(slug or "").strip()
        if not clean_slug:
            raise ValueError("slug must not be empty.")
        clean_origin = str(origin or "").strip().lower()
        if clean_origin not in VALID_PROJECT_ORIGINS:
            raise ValueError(f"Invalid project origin: {origin!r}")
        clean_status = str(status or "").strip().lower()
        if clean_status not in VALID_PROJECT_STATUSES:
            raise ValueError(f"Invalid project status: {status!r}")
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        git_init_int = 1 if git_initialized else 0
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO projects (
                    created_at, updated_at, root_alias, slug, abs_path,
                    description, origin, git_initialized, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    now_iso,
                    alias,
                    clean_slug,
                    str(abs_path),
                    str(description or ""),
                    clean_origin,
                    git_init_int,
                    clean_status,
                ),
            )
            pid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        return self._row_to_project_dict(row)

    def get_project(self, project_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (int(project_id),)).fetchone()
        return self._row_to_project_dict(row) if row is not None else None

    def get_project_by_slug(self, root_alias: str, slug: str) -> dict[str, Any] | None:
        alias = str(root_alias or "").strip().lower()
        clean_slug = str(slug or "").strip()
        if not alias or not clean_slug:
            return None
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM projects WHERE root_alias = ? AND slug = ?",
                (alias, clean_slug),
            ).fetchone()
        return self._row_to_project_dict(row) if row is not None else None

    def list_projects(
        self,
        *,
        status: str | None = "active",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None and str(status).strip() and str(status).strip().lower() != "all":
            st = str(status).strip().lower()
            if st not in VALID_PROJECT_STATUSES:
                raise ValueError(f"Invalid project status filter: {status!r}")
            clauses.append("status = ?")
            params.append(st)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM projects {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(eff_limit)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_project_dict(r) for r in rows]

    def update_project(
        self,
        project_id: int,
        *,
        abs_path: Any = _PROJECT_UNSET,
        description: Any = _PROJECT_UNSET,
        git_initialized: Any = _PROJECT_UNSET,
        status: Any = _PROJECT_UNSET,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]

        if abs_path is not _PROJECT_UNSET:
            sets.append("abs_path = ?")
            params.append(str(abs_path))
        if description is not _PROJECT_UNSET:
            sets.append("description = ?")
            params.append(str(description or ""))
        if git_initialized is not _PROJECT_UNSET:
            sets.append("git_initialized = ?")
            params.append(1 if git_initialized else 0)
        if status is not _PROJECT_UNSET:
            st = str(status or "").strip().lower()
            if st not in VALID_PROJECT_STATUSES:
                raise ValueError(f"Invalid project status: {status!r}")
            sets.append("status = ?")
            params.append(st)

        params.append(int(project_id))
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE projects SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (int(project_id),)).fetchone()
        return self._row_to_project_dict(row) if row is not None else None

    def create_project_run(
        self,
        *,
        project_id: int,
        task: str,
        mode: str,
        trigger_source: str = "user_chat",
        transport: str = "stream",
        status: str = "queued",
        parent_run_id: int | None = None,
        agy_conversation_id: str | None = None,
        settings_json: Mapping[str, Any] | str = "{}",
        batch_id: str | None = None,
        worktree_path: str | None = None,
        branch_name: str | None = None,
        base_sha: str | None = None,
        builder_backend: str = "agy",
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        clean_mode = str(mode or "").strip().lower()
        if clean_mode not in VALID_PROJECT_MODES:
            raise ValueError(f"Invalid project mode: {mode!r}")
        clean_src = str(trigger_source or "").strip().lower()
        if clean_src not in VALID_PROJECT_TRIGGER_SOURCES:
            raise ValueError(f"Invalid project trigger_source: {trigger_source!r}")
        clean_transport = str(transport or "").strip().lower()
        if clean_transport not in VALID_PROJECT_TRANSPORTS:
            raise ValueError(f"Invalid project transport: {transport!r}")
        clean_status = str(status or "").strip().lower()
        if clean_status not in VALID_PROJECT_RUN_STATUSES:
            raise ValueError(f"Invalid project run status: {status!r}")

        settings_str = (
            json.dumps(dict(settings_json), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            if isinstance(settings_json, Mapping)
            else str(settings_json or "{}")
        )
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        conv_str = str(agy_conversation_id).strip() if agy_conversation_id else None
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO project_runs (
                    project_id, parent_run_id, created_at, updated_at,
                    trigger_source, mode, transport, status, task,
                    agy_conversation_id, settings_json,
                    batch_id, worktree_path, branch_name, base_sha, builder_backend
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(project_id),
                    int(parent_run_id) if parent_run_id is not None else None,
                    now_iso,
                    now_iso,
                    clean_src,
                    clean_mode,
                    clean_transport,
                    clean_status,
                    str(task or ""),
                    conv_str,
                    settings_str,
                    batch_id,
                    worktree_path,
                    branch_name,
                    base_sha,
                    str(builder_backend or "agy").strip().lower() or "agy",
                ),
            )
            rid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM project_runs WHERE id = ?", (rid,)).fetchone()
        return self._row_to_project_run_dict(row)

    def update_project_run(
        self,
        run_id: int,
        *,
        status: Any = _PROJECT_UNSET,
        started_at: Any = _PROJECT_UNSET,
        finished_at: Any = _PROJECT_UNSET,
        agy_conversation_id: Any = _PROJECT_UNSET,
        agy_version: Any = _PROJECT_UNSET,
        settings_json: Any = _PROJECT_UNSET,
        steps: Any = _PROJECT_UNSET,
        soft_denials: Any = _PROJECT_UNSET,
        response: Any = _PROJECT_UNSET,
        error: Any = _PROJECT_UNSET,
        exit_code: Any = _PROJECT_UNSET,
        duration_s: Any = _PROJECT_UNSET,
        num_turns: Any = _PROJECT_UNSET,
        pre_snapshot: Any = _PROJECT_UNSET,
        changed_files: Any = _PROJECT_UNSET,
        notified: Any = _PROJECT_UNSET,
        batch_id: Any = _PROJECT_UNSET,
        worktree_path: Any = _PROJECT_UNSET,
        branch_name: Any = _PROJECT_UNSET,
        base_sha: Any = _PROJECT_UNSET,
        builder_backend: Any = _PROJECT_UNSET,
        verification: Any = _PROJECT_UNSET,
        merged_sha: Any = _PROJECT_UNSET,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]

        if status is not _PROJECT_UNSET:
            st = str(status or "").strip().lower()
            if st not in VALID_PROJECT_RUN_STATUSES:
                raise ValueError(f"Invalid project run status: {status!r}")
            sets.append("status = ?")
            params.append(st)
        if started_at is not _PROJECT_UNSET:
            sets.append("started_at = ?")
            params.append(
                None if started_at is None else _format_utc_iso(_to_utc_datetime(started_at, self._clock))
            )
        if finished_at is not _PROJECT_UNSET:
            sets.append("finished_at = ?")
            params.append(
                None if finished_at is None else _format_utc_iso(_to_utc_datetime(finished_at, self._clock))
            )
        if agy_conversation_id is not _PROJECT_UNSET:
            sets.append("agy_conversation_id = ?")
            params.append(None if agy_conversation_id is None else str(agy_conversation_id))
        if agy_version is not _PROJECT_UNSET:
            sets.append("agy_version = ?")
            params.append(None if agy_version is None else str(agy_version))
        if settings_json is not _PROJECT_UNSET:
            s_str = (
                json.dumps(dict(settings_json), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
                if isinstance(settings_json, Mapping)
                else str(settings_json or "{}")
            )
            sets.append("settings_json = ?")
            params.append(s_str)
        if steps is not _PROJECT_UNSET:
            steps_str = (
                "[]"
                if steps is None
                else (steps if isinstance(steps, str) else json.dumps(list(steps), ensure_ascii=True, separators=(",", ":")))
            )
            sets.append("steps_json = ?")
            params.append(steps_str)
        if soft_denials is not _PROJECT_UNSET:
            denials_str = (
                "[]"
                if soft_denials is None
                else (
                    soft_denials
                    if isinstance(soft_denials, str)
                    else json.dumps(list(soft_denials), ensure_ascii=True, separators=(",", ":"))
                )
            )
            sets.append("soft_denials_json = ?")
            params.append(denials_str)
        if response is not _PROJECT_UNSET:
            sets.append("response = ?")
            params.append("" if response is None else str(response))
        if error is not _PROJECT_UNSET:
            sets.append("error = ?")
            params.append(None if error is None else str(error))
        if exit_code is not _PROJECT_UNSET:
            sets.append("exit_code = ?")
            params.append(None if exit_code is None else int(exit_code))
        if duration_s is not _PROJECT_UNSET:
            sets.append("duration_s = ?")
            params.append(None if duration_s is None else float(duration_s))
        if num_turns is not _PROJECT_UNSET:
            sets.append("num_turns = ?")
            params.append(None if num_turns is None else int(num_turns))
        if pre_snapshot is not _PROJECT_UNSET:
            pre_str = (
                None
                if pre_snapshot is None
                else (
                    pre_snapshot
                    if isinstance(pre_snapshot, str)
                    else json.dumps(dict(pre_snapshot), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
                )
            )
            sets.append("pre_snapshot_json = ?")
            params.append(pre_str)
        if changed_files is not _PROJECT_UNSET:
            ch_str = (
                None
                if changed_files is None
                else (
                    changed_files
                    if isinstance(changed_files, str)
                    else json.dumps(list(changed_files), ensure_ascii=True, separators=(",", ":"))
                )
            )
            sets.append("changed_files_json = ?")
            params.append(ch_str)
        if notified is not _PROJECT_UNSET:
            sets.append("notified = ?")
            params.append(1 if notified else 0)
        if batch_id is not _PROJECT_UNSET:
            sets.append("batch_id = ?")
            params.append(None if batch_id is None else str(batch_id))
        if worktree_path is not _PROJECT_UNSET:
            sets.append("worktree_path = ?")
            params.append(None if worktree_path is None else str(worktree_path))
        if branch_name is not _PROJECT_UNSET:
            sets.append("branch_name = ?")
            params.append(None if branch_name is None else str(branch_name))
        if base_sha is not _PROJECT_UNSET:
            sets.append("base_sha = ?")
            params.append(None if base_sha is None else str(base_sha))
        if builder_backend is not _PROJECT_UNSET:
            sets.append("builder_backend = ?")
            params.append(str(builder_backend or "agy").strip().lower() or "agy")
        if verification is not _PROJECT_UNSET:
            ver_str = (
                None
                if verification is None
                else (
                    verification
                    if isinstance(verification, str)
                    else json.dumps(dict(verification), ensure_ascii=True, separators=(",", ":"), sort_keys=True)
                )
            )
            sets.append("verification_json = ?")
            params.append(ver_str)
        if merged_sha is not _PROJECT_UNSET:
            sets.append("merged_sha = ?")
            params.append(None if merged_sha is None else str(merged_sha))

        params.append(int(run_id))
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE project_runs SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM project_runs WHERE id = ?", (int(run_id),)).fetchone()
        return self._row_to_project_run_dict(row) if row is not None else None

    def get_project_run(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM project_runs WHERE id = ?", (int(run_id),)).fetchone()
        return self._row_to_project_run_dict(row) if row is not None else None

    def list_project_runs(
        self,
        *,
        project_id: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(int(project_id))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM project_runs {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(eff_limit)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_project_run_dict(r) for r in rows]

    def count_project_runs_since(self, dt: datetime) -> int:
        since_iso = _format_utc_iso(_to_utc_datetime(dt, self._clock))
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT COUNT(*) FROM project_runs WHERE created_at >= ?",
                (since_iso,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def recover_interrupted_project_runs(self, now: datetime | None = None) -> int:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE project_runs
                SET status = 'interrupted',
                    finished_at = ?,
                    updated_at = ?,
                    error = 'Interrupted by restart before completion.'
                WHERE status IN ('queued', 'starting', 'running')
                """,
                (now_iso, now_iso),
            )
            return int(cur.rowcount)

    # ── Scheduled Tasks CRUD (v5) ────────────────────────────────────────────────

    def _row_to_scheduled_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "name": str(row["name"]),
            "prompt": str(row["prompt"]),
            "schedule_kind": str(row["schedule_kind"]),
            "interval_seconds": int(row["interval_seconds"]) if row["interval_seconds"] is not None else None,
            "daily_time_local": str(row["daily_time_local"]) if row["daily_time_local"] is not None else None,
            "next_run_at": str(row["next_run_at"]),
            "last_run_at": str(row["last_run_at"]) if row["last_run_at"] is not None else None,
            "last_result": str(row["last_result"] or ""),
            "enabled": bool(row["enabled"]),
            "run_count": int(row["run_count"] or 0),
        }

    def create_scheduled_task(
        self,
        *,
        name: str,
        prompt: str,
        schedule_kind: str,
        next_run_at: datetime | str,
        interval_seconds: int | None = None,
        daily_time_local: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        kind = str(schedule_kind).strip().lower()
        if kind not in ("once", "interval", "daily"):
            raise ValueError(f"Invalid schedule_kind: {schedule_kind!r}")
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        next_iso = (
            next_run_at
            if isinstance(next_run_at, str)
            else _format_utc_iso(_to_utc_datetime(next_run_at, self._clock))
        )
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO scheduled_tasks(
                    created_at, updated_at, name, prompt, schedule_kind,
                    interval_seconds, daily_time_local, next_run_at, enabled, run_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0)
                """,
                (
                    now_iso,
                    now_iso,
                    str(name).strip()[:160] or "Scheduled Task",
                    str(prompt).strip()[:4000],
                    kind,
                    int(interval_seconds) if interval_seconds is not None else None,
                    str(daily_time_local).strip() if daily_time_local else None,
                    next_iso,
                ),
            )
            tid = int(cur.lastrowid or 0)
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id = ?", (tid,)).fetchone()
            assert row is not None
            return self._row_to_scheduled_task(row)

    def list_scheduled_tasks(self, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM scheduled_tasks ORDER BY enabled DESC, next_run_at ASC, id ASC"
            if include_disabled
            else "SELECT * FROM scheduled_tasks WHERE enabled = 1 ORDER BY next_run_at ASC, id ASC"
        )
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql).fetchall()
        return [self._row_to_scheduled_task(r) for r in rows]

    def get_scheduled_task(self, task_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id = ?", (int(task_id),)).fetchone()
        return self._row_to_scheduled_task(row) if row is not None else None

    def update_scheduled_task(
        self,
        task_id: int,
        *,
        next_run_at: datetime | str | None = None,
        last_run_at: datetime | str | None = None,
        last_result: str | None = None,
        enabled: bool | None = None,
        increment_run_count: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]
        if next_run_at is not None:
            sets.append("next_run_at = ?")
            params.append(
                next_run_at
                if isinstance(next_run_at, str)
                else _format_utc_iso(_to_utc_datetime(next_run_at, self._clock))
            )
        if last_run_at is not None:
            sets.append("last_run_at = ?")
            params.append(
                last_run_at
                if isinstance(last_run_at, str)
                else _format_utc_iso(_to_utc_datetime(last_run_at, self._clock))
            )
        if last_result is not None:
            sets.append("last_result = ?")
            params.append(str(last_result)[:2000])
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if increment_run_count:
            sets.append("run_count = run_count + 1")
        params.append(int(task_id))
        with self._write_tx() as conn:
            conn.execute(f"UPDATE scheduled_tasks SET {', '.join(sets)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM scheduled_tasks WHERE id = ?", (int(task_id),)).fetchone()
        return self._row_to_scheduled_task(row) if row is not None else None

    def delete_scheduled_task(self, task_id: int) -> bool:
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (int(task_id),))
            return int(cur.rowcount) > 0

    def claim_due_scheduled_tasks(self, now_utc: datetime | None = None) -> list[dict[str, Any]]:
        now_dt = _to_utc_datetime(now_utc, self._clock)
        now_iso = _format_utc_iso(now_dt)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE enabled = 1 AND next_run_at <= ? ORDER BY next_run_at ASC, id ASC",
                (now_iso,),
            ).fetchall()
        return [self._row_to_scheduled_task(r) for r in rows]

    # ── v6 Multi-Thread Chat, Artifacts & Automations CRUD ──────────────

    def _row_to_thread(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "id": str(row["id"]),
            "title": str(row["title"]),
            "workspace_path": str(row["workspace_path"] or ""),
            "trust_mode": str(row["trust_mode"] or "full_auto"),
            "pinned": bool(row["pinned"]),
            "summary_md": str(row["summary_md"] or "") if "summary_md" in keys else "",
            "summarized_up_to_id": int(row["summarized_up_to_id"] or 0) if "summarized_up_to_id" in keys else 0,
            "created_at": _normalize_iso_ts(row["created_at"], self._clock),
            "updated_at": _normalize_iso_ts(row["updated_at"], self._clock),
        }

    def update_thread_summary(
        self,
        thread_id: str,
        summary_md: str,
        summarized_up_to_id: int | None = None,
    ) -> dict[str, Any] | None:
        tid = str(thread_id or "default").strip() or "default"
        now_iso = _format_utc_iso(_to_utc_datetime(None, self._clock))
        with self._write_tx() as conn:
            if summarized_up_to_id is not None:
                conn.execute(
                    "UPDATE chat_threads SET summary_md = ?, summarized_up_to_id = ?, updated_at = ? WHERE id = ?",
                    (str(summary_md or ""), max(0, int(summarized_up_to_id)), now_iso, tid),
                )
            else:
                conn.execute(
                    "UPDATE chat_threads SET summary_md = ?, updated_at = ? WHERE id = ?",
                    (str(summary_md or ""), now_iso, tid),
                )
            row = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (tid,)).fetchone()
        return self._row_to_thread(row) if row is not None else None

    def truncate_thread_messages(
        self,
        thread_id: str,
        from_message_id: int | None = None,
        *,
        keep_count: int | None = None,
        inclusive: bool = True,
    ) -> int:
        """Delete messages from `from_message_id` onward (or keep only first `keep_count` messages)."""
        tid = str(thread_id or "default").strip() or "default"
        with self._write_tx() as conn:
            if from_message_id is not None:
                op = ">=" if inclusive else ">"
                cur = conn.execute(
                    f"DELETE FROM thread_messages WHERE thread_id = ? AND id {op} ?",
                    (tid, int(from_message_id)),
                )
                deleted = int(cur.rowcount or 0)
            elif keep_count is not None:
                kc = max(0, int(keep_count))
                cur = conn.execute(
                    """
                    DELETE FROM thread_messages
                    WHERE thread_id = ? AND id NOT IN (
                        SELECT id FROM thread_messages
                        WHERE thread_id = ?
                        ORDER BY created_at ASC, id ASC
                        LIMIT ?
                    )
                    """,
                    (tid, tid, kc),
                )
                deleted = int(cur.rowcount or 0)
            else:
                return 0
            conn.execute(
                "UPDATE chat_threads SET summarized_up_to_id = 0, summary_md = '' WHERE id = ?",
                (tid,),
            )
            return deleted

    truncate_thread = truncate_thread_messages

    def branch_thread(
        self,
        source_thread_id: str,
        *,
        up_to_message_id: int | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Fork a thread (up to `up_to_message_id` inclusive) into a new thread."""
        src = self.get_thread(source_thread_id)
        if src is None:
            raise LookupError(f"Source thread {source_thread_id!r} not found.")
        new_title = str(title or f"{src['title']} (branch)").strip()[:120]
        new_thread = self.create_thread(
            title=new_title,
            workspace_path=str(src.get("workspace_path") or ""),
            trust_mode=str(src.get("trust_mode") or "full_auto"),
            pinned=False,
        )
        new_tid = str(new_thread["id"])
        with self._write_tx() as conn:
            if up_to_message_id is not None:
                rows = conn.execute(
                    """
                    SELECT role, content, pose, mood, subvocal, source, provider, model,
                           used_vision, tool_traces_json, attachments_json, created_at
                    FROM thread_messages
                    WHERE thread_id = ? AND id <= ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (source_thread_id, int(up_to_message_id)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT role, content, pose, mood, subvocal, source, provider, model,
                           used_vision, tool_traces_json, attachments_json, created_at
                    FROM thread_messages
                    WHERE thread_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (source_thread_id,),
                ).fetchall()
            for r in rows:
                conn.execute(
                    """
                    INSERT INTO thread_messages (
                        thread_id, role, content, pose, mood, subvocal, source,
                        provider, model, used_vision, tool_traces_json, attachments_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_tid, r["role"], r["content"], r["pose"], r["mood"], r["subvocal"],
                        r["source"], r["provider"], r["model"], r["used_vision"],
                        r["tool_traces_json"], r["attachments_json"], r["created_at"],
                    ),
                )
        return new_thread

    def search_threads(self, query: str, *, limit: int = 30) -> list[dict[str, Any]]:
        """Full-text search across thread titles and `thread_messages_fts`."""
        clean_q, tokens = extract_retrieval_query(query)
        eff_limit = max(1, min(100, int(limit)))
        if not clean_q and not tokens:
            return []
        hits: list[dict[str, Any]] = []
        seen_threads: set[str] = set()
        fts_expr = " OR ".join(f'"{tok}"' for tok in tokens) if tokens else ""
        with self._read_ctx() as conn:
            like_q = f"%{str(query).strip()}%"
            for r in conn.execute(
                "SELECT id, title, workspace_path, updated_at FROM chat_threads WHERE title LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (like_q, eff_limit),
            ).fetchall():
                tid = str(r["id"])
                seen_threads.add(tid)
                hits.append({
                    "thread_id": tid,
                    "title": str(r["title"]),
                    "workspace_path": str(r["workspace_path"] or ""),
                    "updated_at": _normalize_iso_ts(r["updated_at"], self._clock),
                    "snippet": str(r["title"]),
                    "message_id": None,
                })
            if fts_expr:
                try:
                    for r in conn.execute(
                        """
                        SELECT tm.id AS message_id, tm.thread_id, t.title, t.workspace_path,
                               tm.content, tm.created_at, bm25(thread_messages_fts) AS score
                        FROM thread_messages_fts
                        JOIN thread_messages tm ON tm.id = thread_messages_fts.rowid
                        LEFT JOIN chat_threads t ON t.id = tm.thread_id
                        WHERE thread_messages_fts MATCH ?
                        ORDER BY score ASC, tm.id DESC
                        LIMIT ?
                        """,
                        (fts_expr, eff_limit * 2),
                    ).fetchall():
                        tid = str(r["thread_id"])
                        if tid in seen_threads:
                            continue
                        seen_threads.add(tid)
                        hits.append({
                            "thread_id": tid,
                            "title": str(r["title"] or tid),
                            "workspace_path": str(r["workspace_path"] or ""),
                            "updated_at": _normalize_iso_ts(r["created_at"], self._clock),
                            "snippet": str(r["content"])[:240],
                            "message_id": int(r["message_id"]),
                        })
                        if len(hits) >= eff_limit:
                            break
                except sqlite3.OperationalError:
                    pass
        return hits[:eff_limit]

    def ensure_default_thread(self) -> dict[str, Any]:
        now_iso = _format_utc_iso(_to_utc_datetime(None, self._clock))
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO chat_threads (
                    id, title, workspace_path, trust_mode, pinned, created_at, updated_at
                ) VALUES ('default', 'Main Chat', '', 'full_auto', 1, ?, ?)
                """,
                (now_iso, now_iso),
            )
            row = conn.execute("SELECT * FROM chat_threads WHERE id = 'default'").fetchone()
        assert row is not None
        return self._row_to_thread(row)

    def create_thread(
        self,
        *,
        thread_id: str | None = None,
        title: str = "New Chat",
        workspace_path: str = "",
        trust_mode: str = "full_auto",
        pinned: bool = False,
    ) -> dict[str, Any]:
        import uuid as _uuid

        tid = str(thread_id or f"thr_{_uuid.uuid4().hex[:10]}").strip()
        clean_title = str(title or "New Chat").strip()[:120] or "New Chat"
        now_iso = _format_utc_iso(_to_utc_datetime(None, self._clock))
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO chat_threads (
                    id, title, workspace_path, trust_mode, pinned, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    clean_title,
                    str(workspace_path or "").strip(),
                    str(trust_mode or "full_auto").strip(),
                    1 if pinned else 0,
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (tid,)).fetchone()
        return self._row_to_thread(row)

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        tid = str(thread_id or "").strip()
        if not tid:
            return None
        if tid == "default":
            return self.ensure_default_thread()
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (tid,)).fetchone()
        return self._row_to_thread(row) if row is not None else None

    def list_threads(self, *, limit: int = 100) -> list[dict[str, Any]]:
        eff_limit = max(1, min(500, int(limit)))
        self.ensure_default_thread()
        with self._read_ctx() as conn:
            rows = conn.execute(
                """
                SELECT t.*,
                       (SELECT COUNT(*) FROM thread_messages m WHERE m.thread_id = t.id) AS message_count
                FROM chat_threads t
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = self._row_to_thread(r)
            item["message_count"] = int(r["message_count"] or 0)
            out.append(item)
        out.sort(key=lambda t: (1 if t["pinned"] else 0, str(t["updated_at"])), reverse=True)
        return out[:eff_limit]

    def update_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        workspace_path: str | None = None,
        trust_mode: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any] | None:
        tid = str(thread_id or "").strip()
        if not tid:
            return None
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [_format_utc_iso(_to_utc_datetime(None, self._clock))]
        if title is not None:
            sets.append("title = ?")
            params.append(str(title).strip()[:120] or "New Chat")
        if workspace_path is not None:
            sets.append("workspace_path = ?")
            params.append(str(workspace_path).strip())
        if trust_mode is not None:
            sets.append("trust_mode = ?")
            params.append(str(trust_mode).strip() or "full_auto")
        if pinned is not None:
            sets.append("pinned = ?")
            params.append(1 if pinned else 0)
        params.append(tid)
        with self._write_tx() as conn:
            conn.execute(f"UPDATE chat_threads SET {', '.join(sets)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (tid,)).fetchone()
        return self._row_to_thread(row) if row is not None else None

    def delete_thread(self, thread_id: str) -> bool:
        tid = str(thread_id or "").strip()
        if not tid or tid == "default":
            return False
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM chat_threads WHERE id = ?", (tid,))
            return int(cur.rowcount) > 0

    def append_thread_message(
        self,
        thread_id: str,
        *,
        role: str,
        content: str,
        pose: str = "",
        mood: str = "",
        subvocal: str = "",
        source: str = "chat",
        provider: str = "",
        model: str = "",
        used_vision: bool = False,
        tool_traces: Sequence[Mapping[str, Any]] | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        shade_meta: Mapping[str, Any] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        tid = str(thread_id or "default").strip() or "default"
        clean_role = str(role or "user").strip().lower()
        clean_content = str(content or "")
        now_iso = (
            _normalize_iso_ts(created_at, self._clock)
            if str(created_at or "").strip()
            else _format_utc_iso(_to_utc_datetime(None, self._clock))
        )
        clean_traces = _sanitize_thread_tool_traces(tool_traces)
        clean_atts = _sanitize_thread_attachments(attachments)
        clean_shade_meta = dict(shade_meta) if isinstance(shade_meta, Mapping) and shade_meta else None
        traces_json = json.dumps(clean_traces, ensure_ascii=False)
        att_json = json.dumps(clean_atts, ensure_ascii=False)
        shade_meta_json = json.dumps(clean_shade_meta, ensure_ascii=False) if clean_shade_meta else ""
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO chat_threads (
                    id, title, workspace_path, trust_mode, pinned, created_at, updated_at
                ) VALUES (?, ?, '', 'full_auto', ?, ?, ?)
                """,
                (tid, "Main Chat" if tid == "default" else "New Chat", 1 if tid == "default" else 0, now_iso, now_iso),
            )
            cur = conn.execute(
                """
                INSERT INTO thread_messages (
                    thread_id, role, content, pose, mood, subvocal, source,
                    provider, model, used_vision, tool_traces_json, attachments_json, shade_meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    clean_role,
                    clean_content,
                    str(pose or ""),
                    str(mood or ""),
                    str(subvocal or ""),
                    str(source or "chat"),
                    str(provider or ""),
                    str(model or ""),
                    1 if used_vision else 0,
                    traces_json,
                    att_json,
                    shade_meta_json,
                    now_iso,
                ),
            )
            row_id = int(cur.lastrowid)
            conn.execute("UPDATE chat_threads SET updated_at = ? WHERE id = ?", (now_iso, tid))
        result: dict[str, Any] = {
            "id": row_id,
            "thread_id": tid,
            "role": clean_role,
            "content": clean_content,
            "text": clean_content,
            "pose": str(pose or "") or None,
            "mood": str(mood or "") or None,
            "subvocal": str(subvocal or ""),
            "source": str(source or "chat"),
            "provider": str(provider or ""),
            "model": str(model or ""),
            "used_vision": bool(used_vision),
            "tool_traces": clean_traces,
            "attachments": clean_atts,
            "created_at": now_iso,
            "ts": now_iso,
        }
        if clean_shade_meta is not None:
            result["shade_meta"] = clean_shade_meta
        return result

    def clear_thread_messages(self, thread_id: str) -> int:
        tid = str(thread_id or "default").strip() or "default"
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM thread_messages WHERE thread_id = ?", (tid,))
            deleted = int(cur.rowcount or 0)
            if tid == "default":
                conn.execute("DELETE FROM chat_messages")
            return deleted

    def list_thread_messages(self, thread_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        tid = str(thread_id or "default").strip() or "default"
        eff_limit = max(1, min(1000, int(limit)))
        with self._read_ctx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM thread_messages
                    WHERE thread_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                ) ORDER BY created_at ASC, id ASC
                """,
                (tid, eff_limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                traces = json.loads(str(r["tool_traces_json"] or "[]"))
            except json.JSONDecodeError:
                traces = []
            try:
                atts = json.loads(str(r["attachments_json"] or "[]"))
            except json.JSONDecodeError:
                atts = []
            raw_sm = str(r["shade_meta_json"] or "") if "shade_meta_json" in r.keys() else ""
            shade_meta_parsed: dict[str, Any] | None = None
            if raw_sm:
                try:
                    sm_obj = json.loads(raw_sm)
                    if isinstance(sm_obj, dict) and sm_obj:
                        shade_meta_parsed = sm_obj
                except json.JSONDecodeError:
                    shade_meta_parsed = None
            iso_ts = _normalize_iso_ts(r["created_at"], self._clock)
            msg_dict: dict[str, Any] = {
                "id": int(r["id"]),
                "thread_id": str(r["thread_id"]),
                "role": str(r["role"]),
                "content": str(r["content"]),
                "text": str(r["content"]),
                "pose": str(r["pose"] or "") or None,
                "mood": str(r["mood"] or "") or None,
                "subvocal": str(r["subvocal"] or ""),
                "source": str(r["source"] or "chat"),
                "provider": str(r["provider"] or ""),
                "model": str(r["model"] or ""),
                "used_vision": bool(r["used_vision"]),
                "tool_traces": traces if isinstance(traces, list) else [],
                "attachments": atts if isinstance(atts, list) else [],
                "created_at": iso_ts,
                "ts": iso_ts,
            }
            if shade_meta_parsed is not None:
                msg_dict["shade_meta"] = shade_meta_parsed
            out.append(msg_dict)
        return out

    def add_thread_artifact(
        self,
        thread_id: str,
        *,
        kind: str = "code",
        title: str = "",
        content: str = "",
        language: str = "",
        file_path: str = "",
        message_id: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        tid = str(thread_id or "default").strip() or "default"
        now_iso = _format_utc_iso(_to_utc_datetime(None, self._clock))
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False)
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO chat_threads (
                    id, title, workspace_path, trust_mode, pinned, created_at, updated_at
                ) VALUES (?, ?, '', 'full_auto', ?, ?, ?)
                """,
                (tid, "Main Chat" if tid == "default" else "New Chat", 1 if tid == "default" else 0, now_iso, now_iso),
            )
            cur = conn.execute(
                """
                INSERT INTO thread_artifacts (
                    thread_id, message_id, kind, title, language, file_path, content, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    int(message_id) if message_id is not None else None,
                    str(kind or "code").strip(),
                    str(title or "").strip()[:160],
                    str(language or "").strip()[:40],
                    str(file_path or "").strip(),
                    str(content or ""),
                    meta_json,
                    now_iso,
                ),
            )
            aid = int(cur.lastrowid)
        return {
            "id": aid,
            "thread_id": tid,
            "message_id": int(message_id) if message_id is not None else None,
            "kind": str(kind or "code").strip(),
            "title": str(title or "").strip()[:160],
            "language": str(language or "").strip()[:40],
            "file_path": str(file_path or "").strip(),
            "content": str(content or ""),
            "metadata": dict(metadata or {}),
            "created_at": now_iso,
        }

    def list_thread_artifacts(self, thread_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        tid = str(thread_id or "default").strip() or "default"
        eff_limit = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT * FROM thread_artifacts WHERE thread_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (tid, eff_limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(str(r["metadata_json"] or "{}"))
            except json.JSONDecodeError:
                meta = {}
            out.append(
                {
                    "id": int(r["id"]),
                    "thread_id": str(r["thread_id"]),
                    "message_id": int(r["message_id"]) if r["message_id"] is not None else None,
                    "kind": str(r["kind"]),
                    "title": str(r["title"]),
                    "language": str(r["language"]),
                    "file_path": str(r["file_path"]),
                    "content": str(r["content"]),
                    "metadata": meta if isinstance(meta, dict) else {},
                    "created_at": str(r["created_at"]),
                }
            )
        return out

    @staticmethod
    def _row_to_automation(row: sqlite3.Row) -> dict[str, Any]:
        try:
            cfg = json.loads(str(row["trigger_config"] or "{}"))
        except json.JSONDecodeError:
            cfg = {}
        return {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "trigger_type": str(row["trigger_type"]),
            "trigger_config": cfg if isinstance(cfg, dict) else {},
            "action_prompt": str(row["action_prompt"]),
            "enabled": bool(row["enabled"]),
            "last_run_at": str(row["last_run_at"] or ""),
            "last_status": str(row["last_status"] or ""),
            "last_output": str(row["last_output"] or ""),
            "run_count": int(row["run_count"] or 0),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def create_automation(
        self,
        *,
        name: str,
        trigger_type: str,
        trigger_config: Mapping[str, Any] | None,
        action_prompt: str,
        enabled: bool = True,
    ) -> dict[str, Any]:
        now_iso = _format_utc_iso(_to_utc_datetime(None, self._clock))
        cfg_json = json.dumps(dict(trigger_config or {}), ensure_ascii=False)
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO automations (
                    name, trigger_type, trigger_config, action_prompt, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(name).strip()[:120] or "Automation",
                    str(trigger_type).strip().lower(),
                    cfg_json,
                    str(action_prompt).strip(),
                    1 if enabled else 0,
                    now_iso,
                    now_iso,
                ),
            )
            aid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM automations WHERE id = ?", (aid,)).fetchone()
        return self._row_to_automation(row)

    def list_automations(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            if enabled_only:
                rows = conn.execute("SELECT * FROM automations WHERE enabled = 1 ORDER BY id ASC").fetchall()
            else:
                rows = conn.execute("SELECT * FROM automations ORDER BY id ASC").fetchall()
        return [self._row_to_automation(r) for r in rows]

    def get_automation(self, automation_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM automations WHERE id = ?", (int(automation_id),)).fetchone()
        return self._row_to_automation(row) if row is not None else None

    def update_automation(
        self,
        automation_id: int,
        *,
        name: str | None = None,
        trigger_type: str | None = None,
        trigger_config: Mapping[str, Any] | None = None,
        action_prompt: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [_format_utc_iso(_to_utc_datetime(None, self._clock))]
        if name is not None:
            sets.append("name = ?")
            params.append(str(name).strip()[:120])
        if trigger_type is not None:
            sets.append("trigger_type = ?")
            params.append(str(trigger_type).strip().lower())
        if trigger_config is not None:
            sets.append("trigger_config = ?")
            params.append(json.dumps(dict(trigger_config), ensure_ascii=False))
        if action_prompt is not None:
            sets.append("action_prompt = ?")
            params.append(str(action_prompt).strip())
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        params.append(int(automation_id))
        with self._write_tx() as conn:
            conn.execute(f"UPDATE automations SET {', '.join(sets)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM automations WHERE id = ?", (int(automation_id),)).fetchone()
        return self._row_to_automation(row) if row is not None else None

    def record_automation_run(
        self,
        automation_id: int,
        *,
        status: str,
        output: str = "",
    ) -> dict[str, Any] | None:
        now_iso = _format_utc_iso(_to_utc_datetime(None, self._clock))
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE automations
                SET last_run_at = ?, last_status = ?, last_output = ?, run_count = run_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, str(status)[:40], str(output)[:2000], now_iso, int(automation_id)),
            )
            row = conn.execute("SELECT * FROM automations WHERE id = ?", (int(automation_id),)).fetchone()
        return self._row_to_automation(row) if row is not None else None

    def delete_automation(self, automation_id: int) -> bool:
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM automations WHERE id = ?", (int(automation_id),))
            return int(cur.rowcount) > 0
