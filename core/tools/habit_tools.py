from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
)

logger = logging.getLogger(__name__)

DEFAULT_HABIT_DB_FILENAME: str = "habits.db"
MAX_NAME_CHARS: int = 120
MAX_DESCRIPTION_CHARS: int = 500
MAX_NOTE_CHARS: int = 500
MAX_TAG_CHARS: int = 40
MAX_TAGS_PER_HABIT: int = 12
DEFAULT_LIST_LIMIT: int = 50
MAX_LIST_LIMIT: int = 200
WEEKLY_WINDOW_DAYS: int = 7

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _clean_single_line(raw: str, *, max_len: int) -> str:
    cleaned = " ".join(_CTRL_ALL_RE.sub(" ", raw).split())
    return cleaned[:max_len].strip()


def _clean_multiline(raw: str, *, max_len: int) -> str:
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_KEEP_NEWLINE_RE.sub("", normalized).strip()
    return cleaned[:max_len].strip()


def _normalize_tag(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"Each tag must be a string, got {type(raw).__name__}.")
    return _clean_single_line(raw, max_len=MAX_TAG_CHARS).lower()


def _normalize_tags(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple, set)):
        raise ValueError("tags must be a list of strings (or null).")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw:
        tag = _normalize_tag(item)
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
        if len(normalized) >= MAX_TAGS_PER_HABIT:
            break
    return tuple(normalized)


def _validate_iso_date(raw: Any, *, field_name: str = "date") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be an ISO date string (YYYY-MM-DD).")
    text = raw.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        raise ValueError(f"Invalid {field_name} format (expected YYYY-MM-DD): {raw!r}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid calendar {field_name}: {raw!r}") from exc
    return text


def _parse_positive_int(raw: Any, *, field_name: str = "id") -> int:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a positive integer.")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            val = int(raw)
        else:
            raise ValueError(f"{field_name} must be a positive integer.")
    elif isinstance(raw, str):
        text = raw.strip()
        if _INT_STR_RE.fullmatch(text):
            val = int(text)
        else:
            raise ValueError(f"{field_name} must be a positive integer.")
    else:
        raise ValueError(f"{field_name} must be a positive integer.")
    if val <= 0:
        raise ValueError(f"{field_name} must be a positive integer.")
    return val


def _parse_limit(raw: Any) -> int:
    if raw is None:
        return DEFAULT_LIST_LIMIT
    if isinstance(raw, bool):
        raise ValueError("limit must be a positive integer.")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            val = int(raw)
        else:
            raise ValueError("limit must be a positive integer.")
    elif isinstance(raw, str):
        text = raw.strip()
        if _INT_STR_RE.fullmatch(text):
            val = int(text)
        else:
            raise ValueError("limit must be a positive integer.")
    else:
        raise ValueError("limit must be a positive integer.")
    if val <= 0:
        raise ValueError("limit must be a positive integer.")
    return min(val, MAX_LIST_LIMIT)


def _parse_bool(raw: Any, *, field_name: str, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"{field_name} must be a boolean (or null).")


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class HabitRecord:
    """Immutable habit definition persisted in SQLite."""

    id: int
    name: str
    description: str
    tags: tuple[str, ...]
    created_at: str
    is_archived: bool = False
    archived_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "is_archived": self.is_archived,
            "archived_at": self.archived_at,
        }


@dataclass(frozen=True, slots=True)
class HabitLogRecord:
    """Immutable daily completion record for a habit."""

    habit_id: int
    date: str
    note: str
    logged_at: str
    already_logged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "habit_id": self.habit_id,
            "date": self.date,
            "note": self.note,
            "logged_at": self.logged_at,
            "already_logged": self.already_logged,
        }


@dataclass(frozen=True, slots=True)
class HabitStatsRecord:
    """Computed streak and weekly completion metrics for a habit."""

    habit_id: int
    name: str
    is_archived: bool
    as_of: str
    current_streak: int
    longest_streak: int
    weekly_completions: int
    weekly_window_days: int
    weekly_completion_rate: float
    total_completions: int
    completed_today: bool
    last_completed_date: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "habit_id": self.habit_id,
            "name": self.name,
            "is_archived": self.is_archived,
            "as_of": self.as_of,
            "current_streak": self.current_streak,
            "longest_streak": self.longest_streak,
            "weekly_completions": self.weekly_completions,
            "weekly_window_days": self.weekly_window_days,
            "weekly_completion_rate": self.weekly_completion_rate,
            "total_completions": self.total_completions,
            "completed_today": self.completed_today,
            "last_completed_date": self.last_completed_date,
        }


def compute_habit_metrics(
    completed_dates: Sequence[str],
    *,
    as_of: date,
) -> dict[str, Any]:
    """Compute streaks and 7-day rolling completion rate deterministically relative to `as_of`."""
    unique_dates: set[date] = set()
    for raw in completed_dates:
        iso_str = _validate_iso_date(raw, field_name="date")
        unique_dates.add(date.fromisoformat(iso_str))

    eligible_dates = sorted(d for d in unique_dates if d <= as_of)
    eligible_set = set(eligible_dates)

    total_completions = len(eligible_dates)
    last_completed_date = eligible_dates[-1].isoformat() if eligible_dates else None
    completed_today = as_of in eligible_set

    if as_of in eligible_set:
        cursor: date | None = as_of
    elif (as_of - timedelta(days=1)) in eligible_set:
        cursor = as_of - timedelta(days=1)
    else:
        cursor = None

    current_streak = 0
    while cursor is not None and cursor in eligible_set:
        current_streak += 1
        cursor -= timedelta(days=1)

    longest_streak = 0
    run = 0
    prev: date | None = None
    for d in eligible_dates:
        if prev is not None and (d - prev).days == 1:
            run += 1
        else:
            run = 1
        if run > longest_streak:
            longest_streak = run
        prev = d

    weekly_window_start = as_of - timedelta(days=WEEKLY_WINDOW_DAYS - 1)
    weekly_completions = sum(1 for d in eligible_dates if weekly_window_start <= d <= as_of)
    weekly_completion_rate = round(weekly_completions / WEEKLY_WINDOW_DAYS, 4)

    return {
        "as_of": as_of.isoformat(),
        "current_streak": current_streak,
        "longest_streak": longest_streak,
        "weekly_completions": weekly_completions,
        "weekly_window_days": WEEKLY_WINDOW_DAYS,
        "weekly_completion_rate": weekly_completion_rate,
        "total_completions": total_completions,
        "completed_today": completed_today,
        "last_completed_date": last_completed_date,
    }


class HabitStore:
    """Standalone WAL SQLite store for Kiri's Habit and Streak Tracker."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        raw_path = str(db_path)
        self._is_memory = raw_path == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(db_path)
        self._now_fn: Callable[[], datetime] = now_fn or _utc_now
        self._lock = threading.RLock()
        self._closed = False

        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON;")
            if not self._is_memory:
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
                self._conn.execute("PRAGMA busy_timeout=5000;")
            self._init_schema()

    def _now_utc(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS habits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    is_archived INTEGER NOT NULL DEFAULT 0,
                    archived_at TEXT
                );

                CREATE TABLE IF NOT EXISTS habit_tags (
                    habit_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (habit_id, tag),
                    FOREIGN KEY (habit_id) REFERENCES habits(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS habit_logs (
                    habit_id INTEGER NOT NULL,
                    log_date TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    logged_at TEXT NOT NULL,
                    PRIMARY KEY (habit_id, log_date),
                    FOREIGN KEY (habit_id) REFERENCES habits(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_habits_archived_created
                    ON habits (is_archived, created_at DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_habit_tags_tag
                    ON habit_tags (tag, habit_id);

                CREATE INDEX IF NOT EXISTS idx_habit_logs_habit_date
                    ON habit_logs (habit_id, log_date DESC);
                """
            )

    def _row_to_habit(self, row: sqlite3.Row) -> HabitRecord:
        try:
            raw_tags = json.loads(row["tags_json"] or "[]")
            tags = tuple(str(t) for t in raw_tags if isinstance(t, str) and t)
        except Exception:
            tags = ()
        return HabitRecord(
            id=int(row["id"]),
            name=str(row["name"] or ""),
            description=str(row["description"] or ""),
            tags=tags,
            created_at=str(row["created_at"] or ""),
            is_archived=bool(row["is_archived"]),
            archived_at=str(row["archived_at"]) if row["archived_at"] is not None else None,
        )

    def _row_to_log(self, row: sqlite3.Row, *, already_logged: bool = False) -> HabitLogRecord:
        return HabitLogRecord(
            habit_id=int(row["habit_id"]),
            date=str(row["log_date"] or ""),
            note=str(row["note"] or ""),
            logged_at=str(row["logged_at"] or ""),
            already_logged=already_logged,
        )

    def resolve_as_of_date(self, as_of: str | date | datetime | None = None) -> date:
        if as_of is None:
            return self._now_utc().date()
        if isinstance(as_of, datetime):
            if as_of.tzinfo is None:
                return as_of.date()
            return as_of.astimezone(timezone.utc).date()
        if isinstance(as_of, date):
            return as_of
        if isinstance(as_of, str):
            if not as_of.strip():
                return self._now_utc().date()
            validated = _validate_iso_date(as_of, field_name="as_of")
            return date.fromisoformat(validated)
        raise ValueError("as_of must be an ISO date string (YYYY-MM-DD), date, datetime, or null.")

    def __enter__(self) -> HabitStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                logger.debug("Error closing HabitStore connection", exc_info=True)

    def add(
        self,
        *,
        name: str,
        description: str | None = None,
        tags: Sequence[str] | None = None,
    ) -> HabitRecord:
        if not isinstance(name, str):
            raise ValueError("name must be a non-empty string.")
        cleaned_name = _clean_single_line(name, max_len=MAX_NAME_CHARS)
        if not cleaned_name:
            raise ValueError("name must not be empty.")

        if description is None:
            cleaned_desc = ""
        elif isinstance(description, str):
            cleaned_desc = _clean_multiline(description, max_len=MAX_DESCRIPTION_CHARS)
        else:
            raise ValueError("description must be a string or null.")

        norm_tags = _normalize_tags(tags)
        created_at = _format_utc_iso(self._now_utc())
        tags_json = json.dumps(list(norm_tags), ensure_ascii=False)

        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO habits (name, description, tags_json, created_at, is_archived, archived_at)
                    VALUES (?, ?, ?, ?, 0, NULL)
                    """,
                    (cleaned_name, cleaned_desc, tags_json, created_at),
                )
                habit_id = int(cur.lastrowid)
                if norm_tags:
                    self._conn.executemany(
                        "INSERT INTO habit_tags (habit_id, tag) VALUES (?, ?)",
                        [(habit_id, tag) for tag in norm_tags],
                    )
        return HabitRecord(
            id=habit_id,
            name=cleaned_name,
            description=cleaned_desc,
            tags=norm_tags,
            created_at=created_at,
            is_archived=False,
            archived_at=None,
        )

    def get(self, habit_id: int, *, include_archived: bool = True) -> HabitRecord | None:
        hid = _parse_positive_int(habit_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            if include_archived:
                row = self._conn.execute(
                    "SELECT * FROM habits WHERE id = ?",
                    (hid,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM habits WHERE id = ? AND is_archived = 0",
                    (hid,),
                ).fetchone()
        return self._row_to_habit(row) if row is not None else None

    def list_habits(
        self,
        *,
        tag: str | None = None,
        query: str | None = None,
        include_archived: bool = False,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[HabitRecord]:
        eff_limit = _parse_limit(limit)
        eff_include_archived = _parse_bool(include_archived, field_name="include_archived", default=False)

        eff_tag: str | None = None
        if tag is not None:
            norm = _normalize_tag(tag)
            if norm:
                eff_tag = norm

        eff_query: str | None = None
        if query is not None:
            if not isinstance(query, str):
                raise ValueError("query must be a string or null.")
            cleaned_q = _clean_single_line(query, max_len=200).lower()
            if cleaned_q:
                eff_query = cleaned_q

        clauses: list[str] = []
        params: list[Any] = []

        if not eff_include_archived:
            clauses.append("h.is_archived = 0")
        if eff_tag is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM habit_tags ht WHERE ht.habit_id = h.id AND ht.tag = ?)"
            )
            params.append(eff_tag)
        if eff_query is not None:
            like_pat = f"%{_escape_like(eff_query)}%"
            clauses.append(
                "("
                "LOWER(h.name) LIKE ? ESCAPE '\\' "
                "OR LOWER(h.description) LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM habit_tags ht2 WHERE ht2.habit_id = h.id AND ht2.tag LIKE ? ESCAPE '\\')"
                ")"
            )
            params.extend([like_pat, like_pat, like_pat])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT h.* FROM habits h {where_sql} "
            "ORDER BY h.is_archived ASC, h.created_at DESC, h.id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_habit(row) for row in rows]

    def log_completion(
        self,
        habit_id: int,
        *,
        date: str | None = None,
        note: str | None = None,
    ) -> HabitLogRecord | None:
        hid = _parse_positive_int(habit_id, field_name="id")

        if note is None:
            cleaned_note = ""
        elif isinstance(note, str):
            cleaned_note = _clean_multiline(note, max_len=MAX_NOTE_CHARS)
        else:
            raise ValueError("note must be a string or null.")

        now_dt = self._now_utc()
        if date is None:
            log_date = now_dt.strftime("%Y-%m-%d")
        elif isinstance(date, str) and not date.strip():
            log_date = now_dt.strftime("%Y-%m-%d")
        else:
            log_date = _validate_iso_date(date, field_name="date")
        logged_at = _format_utc_iso(now_dt)

        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            with self._conn:
                habit_row = self._conn.execute(
                    "SELECT id, is_archived FROM habits WHERE id = ?",
                    (hid,),
                ).fetchone()
                if habit_row is None:
                    return None
                if bool(habit_row["is_archived"]):
                    raise ValueError(f"Habit #{hid} is archived and cannot be logged.")

                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO habit_logs (habit_id, log_date, note, logged_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (hid, log_date, cleaned_note, logged_at),
                )
                if cur.rowcount == 1:
                    return HabitLogRecord(
                        habit_id=hid,
                        date=log_date,
                        note=cleaned_note,
                        logged_at=logged_at,
                        already_logged=False,
                    )

                existing_row = self._conn.execute(
                    "SELECT habit_id, log_date, note, logged_at FROM habit_logs WHERE habit_id = ? AND log_date = ?",
                    (hid, log_date),
                ).fetchone()
        assert existing_row is not None
        return self._row_to_log(existing_row, already_logged=True)

    def list_logs(self, habit_id: int) -> list[HabitLogRecord]:
        hid = _parse_positive_int(habit_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            rows = self._conn.execute(
                "SELECT habit_id, log_date, note, logged_at FROM habit_logs WHERE habit_id = ? ORDER BY log_date DESC",
                (hid,),
            ).fetchall()
        return [self._row_to_log(row, already_logged=False) for row in rows]

    def _stats_for_habit_row(self, habit_row: sqlite3.Row, as_of_date: date) -> HabitStatsRecord:
        hid = int(habit_row["id"])
        log_rows = self._conn.execute(
            "SELECT log_date FROM habit_logs WHERE habit_id = ? ORDER BY log_date ASC",
            (hid,),
        ).fetchall()
        metrics = compute_habit_metrics([str(r["log_date"]) for r in log_rows], as_of=as_of_date)
        return HabitStatsRecord(
            habit_id=hid,
            name=str(habit_row["name"] or ""),
            is_archived=bool(habit_row["is_archived"]),
            as_of=metrics["as_of"],
            current_streak=metrics["current_streak"],
            longest_streak=metrics["longest_streak"],
            weekly_completions=metrics["weekly_completions"],
            weekly_window_days=metrics["weekly_window_days"],
            weekly_completion_rate=metrics["weekly_completion_rate"],
            total_completions=metrics["total_completions"],
            completed_today=metrics["completed_today"],
            last_completed_date=metrics["last_completed_date"],
        )

    def get_stats(
        self,
        habit_id: int,
        *,
        as_of: str | date | datetime | None = None,
    ) -> HabitStatsRecord | None:
        hid = _parse_positive_int(habit_id, field_name="id")
        as_of_date = self.resolve_as_of_date(as_of)
        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            habit_row = self._conn.execute(
                "SELECT id, name, is_archived FROM habits WHERE id = ?",
                (hid,),
            ).fetchone()
            if habit_row is None:
                return None
            return self._stats_for_habit_row(habit_row, as_of_date)

    def all_stats(
        self,
        *,
        as_of: str | date | datetime | None = None,
        include_archived: bool = False,
    ) -> list[HabitStatsRecord]:
        as_of_date = self.resolve_as_of_date(as_of)
        eff_include_archived = _parse_bool(include_archived, field_name="include_archived", default=False)
        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            if eff_include_archived:
                habit_rows = self._conn.execute(
                    "SELECT id, name, is_archived FROM habits ORDER BY is_archived ASC, created_at DESC, id DESC"
                ).fetchall()
            else:
                habit_rows = self._conn.execute(
                    "SELECT id, name, is_archived FROM habits WHERE is_archived = 0 ORDER BY created_at DESC, id DESC"
                ).fetchall()
            return [self._stats_for_habit_row(row, as_of_date) for row in habit_rows]

    def archive(self, habit_id: int) -> HabitRecord | None:
        hid = _parse_positive_int(habit_id, field_name="id")
        archived_at = _format_utc_iso(self._now_utc())
        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE habits SET is_archived = 1, archived_at = ? WHERE id = ? AND is_archived = 0",
                    (archived_at, hid),
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM habits WHERE id = ?",
                    (hid,),
                ).fetchone()
        return self._row_to_habit(row) if row is not None else None

    def remove(self, habit_id: int) -> HabitRecord | None:
        hid = _parse_positive_int(habit_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("HabitStore is closed.")
            with self._conn:
                row = self._conn.execute(
                    "SELECT * FROM habits WHERE id = ?",
                    (hid,),
                ).fetchone()
                if row is None:
                    return None
                self._conn.execute("DELETE FROM habits WHERE id = ?", (hid,))
        return self._row_to_habit(row)


def _resolve_db_path(ctx: ToolContext) -> Path:
    for cfg_obj in (ctx.config, ctx.global_config):
        if isinstance(cfg_obj, Mapping):
            habit_cfg = cfg_obj.get("habit")
            if isinstance(habit_cfg, Mapping):
                raw_path = habit_cfg.get("db_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    return Path(raw_path.strip())

    mem = getattr(ctx, "memory", None)
    mem_db = getattr(mem, "db_path", None) if mem is not None else None
    if mem_db is not None and str(mem_db).strip() and str(mem_db).strip() != ":memory:":
        return Path(str(mem_db)).resolve().parent / DEFAULT_HABIT_DB_FILENAME

    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_HABIT_DB_FILENAME


def _acquire_store(
    ctx: ToolContext,
    bound_store: HabitStore | None,
    bound_db_path: str | Path | None,
) -> tuple[HabitStore, bool]:
    if bound_store is not None:
        return bound_store, False
    if bound_db_path is not None:
        return HabitStore(db_path=bound_db_path), True
    state = getattr(ctx, "state", None)
    if state is not None:
        existing = getattr(state, "habit_store", None)
        if isinstance(existing, HabitStore):
            return existing, False
    return HabitStore(db_path=_resolve_db_path(ctx)), True


def _emit_habit_event(
    ctx: ToolContext,
    *,
    action: str,
    habit_id: int,
    payload_extra: dict[str, Any] | None = None,
) -> None:
    if ctx.bus is None:
        return
    payload: dict[str, Any] = {"action": action, "habit_id": habit_id}
    if payload_extra:
        payload.update(payload_extra)
    try:
        ctx.bus.emit_nowait(
            Event(
                topic="habit.updated",
                payload=payload,
                source="habit",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        logger.debug("Failed emitting habit.updated event", exc_info=True)


def _err_result(message: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
        summary=summary or message[:120],
    )


def register_habit_tools(
    registry: ToolRegistry,
    *,
    store: HabitStore | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Register Kiri's Habit and Streak Tracker tools."""

    async def _handle_habit_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> HabitRecord:
            h_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return h_store.add(
                    name=args.get("name"),  # type: ignore[arg-type]
                    description=args.get("description"),
                    tags=args.get("tags"),
                )
            finally:
                if should_close:
                    h_store.close()

        try:
            rec = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid habit input")

        _emit_habit_event(ctx, action="add", habit_id=rec.id, payload_extra={"name": rec.name})
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "habit": rec.to_dict()}, ensure_ascii=False),
            summary=f"added habit #{rec.id}: {rec.name[:60]}",
        )

    async def _handle_habit_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> list[HabitRecord]:
            h_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return h_store.list_habits(
                    tag=args.get("tag"),
                    query=args.get("query"),
                    include_archived=args.get("include_archived"),  # type: ignore[arg-type]
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    h_store.close()

        try:
            records = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid habit filter")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "habits": items}, ensure_ascii=False),
            summary=f"listed {len(items)} habit(s)",
        )

    async def _handle_habit_log(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, HabitLogRecord | None]:
            hid = _parse_positive_int(args.get("id"), field_name="id")
            h_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return hid, h_store.log_completion(
                    hid,
                    date=args.get("date"),
                    note=args.get("note"),
                )
            finally:
                if should_close:
                    h_store.close()

        try:
            hid, log_rec = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid habit log input")

        if log_rec is None:
            return _err_result(f"No habit found with id {hid}.", summary=f"habit #{hid} not found")

        created = not log_rec.already_logged
        _emit_habit_event(
            ctx,
            action="log",
            habit_id=log_rec.habit_id,
            payload_extra={"date": log_rec.date, "already_logged": log_rec.already_logged},
        )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "log": log_rec.to_dict(), "created": created},
                ensure_ascii=False,
            ),
            summary=(
                f"logged habit #{log_rec.habit_id} for {log_rec.date}"
                if created
                else f"habit #{log_rec.habit_id} already logged for {log_rec.date}"
            ),
        )

    async def _handle_habit_stats(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[str, HabitStatsRecord | None, list[HabitStatsRecord] | None]:
            raw_id = args.get("id")
            as_of_arg = args.get("as_of")
            h_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                eff_as_of = h_store.resolve_as_of_date(as_of_arg)
                if raw_id is not None:
                    hid = _parse_positive_int(raw_id, field_name="id")
                    return eff_as_of.isoformat(), h_store.get_stats(hid, as_of=eff_as_of), None
                stats_list = h_store.all_stats(
                    as_of=eff_as_of,
                    include_archived=args.get("include_archived"),  # type: ignore[arg-type]
                )
                return eff_as_of.isoformat(), None, stats_list
            finally:
                if should_close:
                    h_store.close()

        try:
            eff_as_of, single, many = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid habit stats input")

        if args.get("id") is not None:
            if single is None:
                hid = _parse_positive_int(args.get("id"), field_name="id")
                return _err_result(f"No habit found with id {hid}.", summary=f"habit #{hid} not found")
            return ToolResult(
                ok=True,
                output=json.dumps({"ok": True, "as_of": eff_as_of, "stats": single.to_dict()}, ensure_ascii=False),
                summary=f"habit #{single.habit_id}: streak {single.current_streak} (best {single.longest_streak})",
            )

        assert many is not None
        items = [s.to_dict() for s in many]
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "as_of": eff_as_of, "count": len(items), "stats": items},
                ensure_ascii=False,
            ),
            summary=f"computed stats for {len(items)} habit(s) as of {eff_as_of}",
        )

    async def _handle_habit_archive(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, HabitRecord | None]:
            hid = _parse_positive_int(args.get("id"), field_name="id")
            h_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return hid, h_store.archive(hid)
            finally:
                if should_close:
                    h_store.close()

        try:
            hid, archived = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid habit id")

        if archived is None:
            return _err_result(
                f"No active habit found with id {hid}.",
                summary=f"habit #{hid} not found or already archived",
            )

        _emit_habit_event(ctx, action="archive", habit_id=archived.id)
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "archived_id": archived.id,
                    "archived_at": archived.archived_at,
                    "habit": archived.to_dict(),
                },
                ensure_ascii=False,
            ),
            summary=f"archived habit #{archived.id}",
        )

    async def _handle_habit_remove(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, HabitRecord | None]:
            hid = _parse_positive_int(args.get("id"), field_name="id")
            h_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return hid, h_store.remove(hid)
            finally:
                if should_close:
                    h_store.close()

        try:
            hid, removed = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid habit id")

        if removed is None:
            return _err_result(f"No habit found with id {hid}.", summary=f"habit #{hid} not found")

        _emit_habit_event(ctx, action="remove", habit_id=removed.id, payload_extra={"name": removed.name})
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "removed_id": removed.id, "name": removed.name},
                ensure_ascii=False,
            ),
            summary=f"removed habit #{removed.id}",
        )

    registry.register(
        ToolSpec(
            name="habit_add",
            description="Create a new habit in Kiri's Habit and Streak Tracker with optional description and tags.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Short name of the habit to track."},
                    "description": {
                        "type": ["string", "null"],
                        "description": "Optional notes describing the habit goal.",
                    },
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of tags for organizing and filtering habits.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_habit_add,
            mutating=True,
            worker_allowed=False,
            source="habit",
        )
    )
    registry.register(
        ToolSpec(
            name="habit_list",
            description="List tracked habits with optional tag, text search, archived toggle, and limit filters.",
            parameters={
                "type": "object",
                "properties": {
                    "tag": {"type": ["string", "null"], "description": "Exact case-insensitive tag filter."},
                    "query": {
                        "type": ["string", "null"],
                        "description": "Case-insensitive literal search across name, description, and tags.",
                    },
                    "include_archived": {
                        "type": ["boolean", "null"],
                        "description": "Whether to include archived habits (defaults to false).",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": f"Maximum habits to return (1..{MAX_LIST_LIMIT}).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_habit_list,
            mutating=False,
            worker_allowed=True,
            source="habit",
        )
    )
    registry.register(
        ToolSpec(
            name="habit_log",
            description="Idempotently log a daily completion for an active habit using an ISO date (YYYY-MM-DD).",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the habit to log."},
                    "date": {
                        "type": ["string", "null"],
                        "description": "Optional ISO date (YYYY-MM-DD). Defaults to today's UTC date.",
                    },
                    "note": {
                        "type": ["string", "null"],
                        "description": "Optional short note about the completion.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_habit_log,
            mutating=True,
            worker_allowed=False,
            source="habit",
        )
    )
    registry.register(
        ToolSpec(
            name="habit_stats",
            description="Compute current streak, longest streak, and 7-day rolling completion rate for one or all habits.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {
                        "type": ["integer", "null"],
                        "description": "Optional habit ID. When omitted/null, returns stats for all matching habits.",
                    },
                    "as_of": {
                        "type": ["string", "null"],
                        "description": "Optional ISO reference date (YYYY-MM-DD) for deterministic streak calculation. Defaults to today's UTC date.",
                    },
                    "include_archived": {
                        "type": ["boolean", "null"],
                        "description": "When listing stats for all habits, whether to include archived habits (defaults to false).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_habit_stats,
            mutating=False,
            worker_allowed=True,
            source="habit",
        )
    )
    registry.register(
        ToolSpec(
            name="habit_archive",
            description="Archive an active habit by its numeric ID while preserving its history and stats.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the active habit to archive."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_habit_archive,
            mutating=True,
            worker_allowed=False,
            source="habit",
        )
    )
    registry.register(
        ToolSpec(
            name="habit_remove",
            description="Permanently remove a habit and cascade-delete its completion logs and tags by numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the habit to remove."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_habit_remove,
            mutating=True,
            worker_allowed=False,
            source="habit",
        )
    )
