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
    "goals",
    "habits",
    "preferences",
    "running_jokes",
    "session_logs",
)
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
    "diagnosing",
    "planning",
    "building",
    "verifying",
    "ready_to_merge",
    "merged",
    "rejected",
    "failed",
    "rolled_back",
)
_RSI_UNSET: Any = object()
_RSI_QUOTA_ELIGIBLE_SQL: str = (
    "NOT ("
    "status = 'failed' "
    "AND (agy_conversation_id IS NULL OR TRIM(agy_conversation_id) = '') "
    "AND (worktree_path IS NULL OR TRIM(worktree_path) = '') "
    "AND (transcript_json IS NULL OR TRIM(transcript_json) IN ('', '[]'))"
    ")"
)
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
    eff_now = float(time.time() if now is None else now)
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
        self._default_limit = max(1, int(cfg.get("default_limit", 5)))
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
                    metadata         TEXT NOT NULL DEFAULT '{}'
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
                    content='memories',
                    content_rowid='id',
                    tokenize='unicode61'
                )
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(rowid, content, category)
                    VALUES (new.id, new.content, new.category);
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, content, category)
                    VALUES ('delete', old.id, old.content, old.category);
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content, category ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, content, category)
                    VALUES ('delete', old.id, old.content, old.category);
                    INSERT INTO memories_fts(rowid, content, category)
                    VALUES (new.id, new.content, new.category);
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
                        'repo_diff_audit', 'study_notes_quiz', 'episodic_digest', 'custom_research_brief'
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
                CREATE TABLE IF NOT EXISTS rsi_runs (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at          TEXT NOT NULL,
                    updated_at          TEXT NOT NULL,
                    slug                TEXT NOT NULL,
                    title               TEXT NOT NULL,
                    trigger_source      TEXT NOT NULL CHECK (trigger_source IN ('self_diagnosis', 'user_request')),
                    status              TEXT NOT NULL CHECK (status IN (
                        'diagnosing', 'planning', 'building', 'verifying',
                        'ready_to_merge', 'merged', 'rejected', 'failed', 'rolled_back'
                    )),
                    proposal_json       TEXT NOT NULL,
                    agy_conversation_id TEXT NULL,
                    transcript_json     TEXT NULL,
                    worktree_path       TEXT NULL,
                    branch_name         TEXT NULL,
                    base_sha            TEXT NULL,
                    diff_stat           TEXT NULL,
                    verification_json   TEXT NULL,
                    error               TEXT NULL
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
                CREATE TABLE IF NOT EXISTS episodic_diary (
                    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                    diary_date           TEXT NOT NULL UNIQUE,
                    entry_text           TEXT NOT NULL,
                    mood_snapshot_json   TEXT NOT NULL DEFAULT '{}',
                    highlights_json      TEXT NOT NULL DEFAULT '[]',
                    source_turn_ids_json TEXT NOT NULL DEFAULT '[]',
                    source_trust         TEXT NOT NULL DEFAULT 'trusted_only'
                                         CHECK (source_trust = 'trusted_only'),
                    surfaced_at          TEXT NULL,
                    created_at           TEXT NOT NULL
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_episodic_diary_date
                    ON episodic_diary(diary_date DESC)
                """,
                """
                CREATE TABLE IF NOT EXISTS open_loops (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic            TEXT NOT NULL,
                    context_summary  TEXT NOT NULL,
                    source_type      TEXT NOT NULL CHECK (source_type IN (
                        'user_chat', 'focus_session', 'tutor_help', 'diary'
                    )),
                    source_ref_id    INTEGER NULL,
                    source_trust     TEXT NOT NULL CHECK (source_trust IN (
                        'user_explicit', 'system_observed', 'assistant_inferred'
                    )),
                    status           TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                        'open', 'surfaced', 'resolved', 'expired', 'dismissed'
                    )),
                    priority         INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
                    surface_count    INTEGER NOT NULL DEFAULT 0 CHECK (surface_count >= 0),
                    created_at       REAL NOT NULL,
                    last_surfaced_at REAL NULL,
                    cooldown_until   REAL NULL,
                    resolved_at      REAL NULL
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
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_memories_pending_followup "
                        "ON memories(pending_followup, is_deleted, valid_to, created_at DESC)"
                    )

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
                        "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('schema_version', '3')"
                    )
            except BaseException:
                if opened_here:
                    self.close()
                raise

    def close(self) -> None:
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
    ) -> MemoryRecord:
        clean_content = str(content).strip()
        if not clean_content:
            raise ValueError("Memory content must not be empty.")
        if isinstance(importance, bool) or not isinstance(importance, int) or not (1 <= importance <= 10):
            raise ValueError(f"importance must be an integer between 1 and 10, got {importance!r}")

        cat, prov = self._validate_provenance_and_category(category, provenance)
        ts = float(self._clock() if now is None else now)
        pending_int = 1 if bool(pending_followup) else 0
        meta_json = _serialize_metadata(metadata)
        vec = self._embedder.embed(clean_content)
        serialized_vec = sqlite_vec.serialize_float32(vec)

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO memories (
                    category, content, provenance, importance,
                    created_at, last_accessed_at, valid_from, valid_to,
                    superseded_by, is_deleted, pending_followup, metadata
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?)
                """,
                (cat, clean_content, prov, importance, ts, ts, ts, pending_int, meta_json),
            )
            mem_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO vec_memories(memory_id, embedding) VALUES (?, ?)",
                (mem_id, serialized_vec),
            )
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        return _row_to_memory_record(row)

    def get_memory(self, memory_id: int) -> MemoryRecord | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (int(memory_id),)).fetchone()
        return _row_to_memory_record(row) if row is not None else None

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
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        )
        params.extend([int(limit), max(0, int(offset))])

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_memory_record(r) for r in rows]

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
            "CASE category "
            "WHEN 'goals' THEN 0 "
            "WHEN 'habits' THEN 1 "
            "WHEN 'preferences' THEN 2 "
            "WHEN 'running_jokes' THEN 3 "
            "ELSE 4 END ASC, "
            "created_at DESC, id DESC LIMIT ?"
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
    ) -> list[MemorySearchResult]:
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
        tokens = _WORD_RE.findall(str(query))

        filter_clauses = ["m.is_deleted = 0", "m.provenance != 'external_untrusted'"]
        filter_params: list[Any] = []
        if not include_history:
            filter_clauses.append("m.valid_to IS NULL")
        if cat_list is not None:
            placeholders = ",".join("?" for _ in cat_list)
            filter_clauses.append(f"m.category IN ({placeholders})")
            filter_params.extend(cat_list)
        filter_sql = " AND ".join(filter_clauses)

        fts_ranks: dict[int, int] = {}
        vec_ranks: dict[int, int] = {}
        meta_by_id: dict[int, tuple[int, float, float]] = {}
        q_vec = self._embedder.embed(str(query))
        q_norm_sq = sum(float(v) * float(v) for v in q_vec)
        has_valid_q_vec = bool(q_vec) and math.isfinite(q_norm_sq) and q_norm_sq > 1e-12
        q_vec_bytes = sqlite_vec.serialize_float32(q_vec) if has_valid_q_vec else None

        with self._lock:
            conn = self._require_conn()

            if tokens:
                fts_expr = " OR ".join(f'"{tok}"' for tok in tokens)
                fts_pool = max(eff_limit * 6, 40)
                fts_sql = (
                    f"SELECT m.id, bm25(memories_fts) AS bm25_score, "
                    f"m.importance, m.last_accessed_at, m.created_at "
                    f"FROM memories_fts "
                    f"JOIN memories m ON m.id = memories_fts.rowid "
                    f"WHERE memories_fts MATCH ? AND {filter_sql} "
                    f"ORDER BY bm25_score ASC, m.id DESC LIMIT ?"
                )
                fts_rows = conn.execute(fts_sql, [fts_expr, *filter_params, fts_pool]).fetchall()
                for idx, r in enumerate(fts_rows, start=1):
                    mid = int(r["id"])
                    fts_ranks[mid] = idx
                    meta_by_id[mid] = (
                        int(r["importance"]),
                        float(r["last_accessed_at"]),
                        float(r["created_at"]),
                    )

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
                        f"m.importance, m.last_accessed_at, m.created_at "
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

                    if (
                        len(vec_rows) < eff_limit
                        and not (vec_rows and float(vec_rows[-1]["distance"]) > eff_max_vec_distance)
                        and (total_vec_rows > k or eff_limit > _SQLITE_VEC_MAX_K)
                    ):
                        fallback_sql = (
                            f"SELECT m.id AS id, vec_distance_cosine(v.embedding, ?) AS distance, "
                            f"m.importance, m.last_accessed_at, m.created_at "
                            f"FROM memories m "
                            f"JOIN vec_memories v ON v.memory_id = m.id "
                            f"WHERE {filter_sql} "
                            f"ORDER BY distance ASC LIMIT ?"
                        )
                        vec_rows = conn.execute(
                            fallback_sql, [q_vec_bytes, *filter_params, max(target_vec_hits, eff_limit)]
                        ).fetchall()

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
                        meta_by_id.setdefault(
                            mid,
                            (
                                int(r["importance"]),
                                float(r["last_accessed_at"]),
                                float(r["created_at"]),
                            ),
                        )

            candidate_ids = list(dict.fromkeys([*fts_ranks.keys(), *vec_ranks.keys()]))
            if not candidate_ids:
                return []

            max_rrf = 2.0 / (self._rrf_k + 1.0)
            scored_meta: list[tuple[int, float, float, float, float, int | None, int | None, float]] = []
            for mid in candidate_ids:
                meta = meta_by_id.get(mid)
                if meta is None:
                    continue
                importance, last_accessed_at, created_at = meta
                fts_rank = fts_ranks.get(mid)
                vec_rank = vec_ranks.get(mid)
                rrf_raw = (
                    (1.0 / (self._rrf_k + fts_rank) if fts_rank is not None else 0.0)
                    + (1.0 / (self._rrf_k + vec_rank) if vec_rank is not None else 0.0)
                )
                rrf_score = rrf_raw / max_rrf if max_rrf > 0.0 else 0.0
                hours = max(0.0, (ts - last_accessed_at) / 3600.0)
                recency_score = self._recency_decay ** hours
                importance_score = (max(1, min(10, importance)) - 1) / 9.0
                final_score = (
                    self._weight_rrf * rrf_score
                    + self._weight_recency * recency_score
                    + self._weight_importance * importance_score
                )
                scored_meta.append(
                    (
                        mid,
                        final_score,
                        rrf_score,
                        recency_score,
                        importance_score,
                        fts_rank,
                        vec_rank,
                        created_at,
                    )
                )

            scored_meta.sort(
                key=lambda item: (
                    item[1],
                    item[2],
                    item[7],
                    item[0],
                ),
                reverse=True,
            )
            top_scored = scored_meta[:eff_limit]
            top_ids = [item[0] for item in top_scored]

            rows_by_id: dict[int, MemoryRecord] = {}
            chunk_size = 500
            for start in range(0, len(top_ids), chunk_size):
                chunk = top_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                fetched = conn.execute(
                    f"SELECT * FROM memories WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in fetched:
                    rec = _row_to_memory_record(row)
                    rows_by_id[rec.id] = rec

        top_results: list[MemorySearchResult] = []
        for (
            mid,
            final_score,
            rrf_score,
            recency_score,
            importance_score,
            fts_rank,
            vec_rank,
            _created_at,
        ) in top_scored:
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
    ) -> dict[str, Any]:
        """Persist a chat transcript message and prune rows past chat_history_max_rows."""
        clean_role = str(role).strip().lower()
        if clean_role not in VALID_CHAT_ROLES:
            raise ValueError(f"Invalid chat role: {role!r}")
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("Chat message content must not be empty.")
        ts_val = float(self._clock() if created_at is None else created_at)
        pose_val = str(pose).strip() if pose else ""
        mood_val = str(mood).strip() if mood else ""
        source_val = str(source or "chat").strip() or "chat"
        provider_val = str(provider or "").strip()
        model_val = str(model or "").strip()
        vision_int = 1 if used_vision else 0

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO chat_messages (
                    role, content, pose, mood, source, provider, model, used_vision, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_role,
                    clean_content,
                    pose_val,
                    mood_val,
                    source_val,
                    provider_val,
                    model_val,
                    vision_int,
                    ts_val,
                ),
            )
            row_id = int(cur.lastrowid)
            conn.execute(
                """
                DELETE FROM chat_messages
                WHERE id NOT IN (
                    SELECT id FROM chat_messages
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                )
                """,
                (self._chat_history_max_rows,),
            )

        return {
            "id": row_id,
            "role": clean_role,
            "text": clean_content,
            "pose": pose_val or None,
            "mood": mood_val or None,
            "source": source_val,
            "provider": provider_val,
            "model": model_val,
            "used_vision": bool(used_vision),
            "ts": ts_val,
        }

    def list_chat_messages(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return up to `limit` persisted chat messages in chronological order."""
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT id, role, content, pose, mood, source, provider, model, used_vision, created_at
                FROM chat_messages
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in reversed(rows):
            pose_str = str(row["pose"] or "").strip()
            mood_str = str(row["mood"] or "").strip()
            out.append(
                {
                    "id": int(row["id"]),
                    "role": str(row["role"]),
                    "text": str(row["content"]),
                    "pose": pose_str or None,
                    "mood": mood_str or None,
                    "source": str(row["source"] or "chat"),
                    "provider": str(row["provider"] or ""),
                    "model": str(row["model"] or ""),
                    "used_vision": bool(row["used_vision"]),
                    "ts": float(row["created_at"]),
                }
            )
        return out

    def clear_chat_messages(self) -> int:
        """Delete all persisted chat transcript messages and return the removed row count."""
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM chat_messages")
            return int(cur.rowcount or 0)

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
    ) -> int:
        """Append a chat turn with BEGIN IMMEDIATE...COMMIT and prune rows beyond max_rows."""
        clean_role = str(role).strip().lower()
        if clean_role not in VALID_CHAT_TURN_ROLES:
            raise ValueError(f"Invalid chat turn role: {role!r}")
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("Chat turn content must not be empty.")
        trust = str(source_trust).strip().lower()
        if trust not in VALID_CHAT_TURN_TRUSTS:
            raise ValueError(f"Invalid chat turn source_trust: {source_trust!r}")
        if isinstance(max_rows, bool) or int(max_rows) <= 0:
            raise ValueError(f"max_rows must be a positive integer, got {max_rows!r}")
        keep_rows = int(max_rows)
        pose_val = str(pose).strip() if pose is not None and str(pose).strip() else None
        vision_int = 1 if used_vision else 0
        created_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))

        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO chat_turns (created_at, role, content, pose, used_vision, source_trust)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (created_iso, clean_role, clean_content, pose_val, vision_int, trust),
            )
            row_id = int(cur.lastrowid)
            conn.execute(
                """
                DELETE FROM chat_turns
                WHERE id NOT IN (
                    SELECT id FROM chat_turns
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                )
                """,
                (keep_rows,),
            )
        return row_id

    def get_recent_chat_turns(
        self,
        limit: int = 8,
        max_age_hours: float | None = 24.0,
        *,
        now: float | int | datetime | str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent persisted chat turns in chronological order."""
        eff_limit = int(limit)
        if eff_limit <= 0:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if max_age_hours is not None:
            now_utc = _to_utc_datetime(now, self._clock)
            cutoff_utc = now_utc - timedelta(hours=max(0.0, float(max_age_hours)))
            clauses.append("created_at >= ?")
            params.append(_format_utc_iso(cutoff_utc))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT id, created_at, role, content, pose, used_vision, source_trust "
            f"FROM chat_turns {where_sql} "
            "ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()

        out: list[dict[str, Any]] = []
        for row in reversed(rows):
            pose_str = str(row["pose"]).strip() if row["pose"] is not None and str(row["pose"]).strip() else None
            out.append(
                {
                    "id": int(row["id"]),
                    "created_at": str(row["created_at"]),
                    "role": str(row["role"]),
                    "content": str(row["content"]),
                    "pose": pose_str,
                    "used_vision": bool(row["used_vision"]),
                    "source_trust": str(row["source_trust"] or "user_explicit"),
                }
            )
        return out

    def clear_chat_turns(self) -> int:
        """Delete all persisted chat turns and return the removed row count."""
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM chat_turns")
            return int(cur.rowcount or 0)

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
    ) -> list[dict[str, Any]]:
        """Return recent trusted chat_turns strictly where role == 'user' and source_trust == 'user_explicit'."""
        eff_limit = max(0, int(limit))
        if eff_limit <= 0:
            return []
        clauses = ["role = 'user'", "source_trust = 'user_explicit'"]
        params: list[Any] = []
        if days is not None:
            now_utc = _to_utc_datetime(now, self._clock)
            cutoff = now_utc - timedelta(days=max(0, int(days)))
            clauses.append("created_at >= ?")
            params.append(_format_utc_iso(cutoff))
        where_sql = " AND ".join(clauses)
        sql = (
            f"SELECT id, created_at, role, content, source_trust FROM chat_turns "
            f"WHERE {where_sql} ORDER BY created_at DESC, id DESC LIMIT ?"
        )
        params.append(eff_limit)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": int(r["id"]),
                "created_at": str(r["created_at"]),
                "role": str(r["role"]),
                "content": str(r["content"]),
                "source_trust": str(r["source_trust"]),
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
                    proposal_json, worktree_path, branch_name, base_sha
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

    @staticmethod
    def _row_to_episodic_diary_dict(row: sqlite3.Row) -> dict[str, Any]:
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
        created_iso = _format_utc_iso(_to_utc_datetime(now, self._clock))
        surfaced_val = str(surfaced_at).strip() if surfaced_at is not None and str(surfaced_at).strip() else None

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO episodic_diary (
                    diary_date, entry_text, mood_snapshot_json, highlights_json,
                    source_turn_ids_json, source_trust, surfaced_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'trusted_only', ?, ?)
                ON CONFLICT(diary_date) DO UPDATE SET
                    entry_text = excluded.entry_text,
                    mood_snapshot_json = excluded.mood_snapshot_json,
                    highlights_json = excluded.highlights_json,
                    source_turn_ids_json = excluded.source_turn_ids_json,
                    surfaced_at = COALESCE(excluded.surfaced_at, episodic_diary.surfaced_at)
                """,
                (
                    clean_date,
                    clean_text,
                    mood_json,
                    highlights_json,
                    turns_json,
                    surfaced_val,
                    created_iso,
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
        with self._lock:
            conn = self._require_conn()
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

        ts = _to_unix_ts(now, self._clock)
        with self._write_tx() as conn:
            active_rows = conn.execute(
                """
                SELECT id FROM open_loops
                WHERE status IN ('open', 'surfaced')
                ORDER BY priority ASC, created_at ASC, id ASC
                """
            ).fetchall()
            while len(active_rows) >= 5:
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
                    status, priority, surface_count, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'open', ?, 0, ?)
                """,
                (clean_topic, clean_ctx, stype, ref_id, strust, priority, ts),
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
        with self._lock:
            conn = self._require_conn()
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
