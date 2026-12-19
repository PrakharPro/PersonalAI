from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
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

DEFAULT_TIME_CAPSULE_DB_FILENAME: str = "time_capsules.db"
MAX_TITLE_CHARS: int = 160
MAX_MESSAGE_CHARS: int = 4000
MAX_TAG_CHARS: int = 40
MAX_TAGS_PER_CAPSULE: int = 12
DEFAULT_LIST_LIMIT: int = 25
MAX_LIST_LIMIT: int = 100
VALID_STATUS_FILTERS: tuple[str, ...] = ("all", "locked", "unlocked")

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _clean_single_line(raw: str, *, max_len: int) -> str:
    cleaned = " ".join(_CTRL_ALL_RE.sub(" ", raw).split())
    return cleaned[:max_len].strip()


def _clean_message(raw: str, *, max_len: int = MAX_MESSAGE_CHARS) -> str:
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
        if len(normalized) >= MAX_TAGS_PER_CAPSULE:
            break
    return tuple(normalized)


def _validate_iso_date(raw: Any, *, field_name: str = "unlock_date") -> str:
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


def _normalize_status_filter(raw: Any) -> str:
    if raw is None:
        return "all"
    if not isinstance(raw, str):
        raise ValueError(f"status must be one of {VALID_STATUS_FILTERS} (or null).")
    cleaned = raw.strip().lower()
    if not cleaned:
        return "all"
    if cleaned not in VALID_STATUS_FILTERS:
        raise ValueError(f"Invalid status filter {raw!r}; expected one of {VALID_STATUS_FILTERS}.")
    return cleaned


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
class TimeCapsuleRecord:
    """Immutable time capsule entry persisted in SQLite."""

    id: int
    title: str
    message: str
    unlock_date: str
    tags: tuple[str, ...]
    sealed_at: str
    opened_at: str | None = None
    is_deleted: bool = False
    deleted_at: str | None = None

    def status_for_date(self, today: date) -> tuple[bool, int]:
        """Return (is_unlocked, days_until_unlock) relative to `today`."""
        target = date.fromisoformat(self.unlock_date)
        delta = (target - today).days
        return (delta <= 0, max(0, delta))

    def to_metadata_dict(self, *, today: date) -> dict[str, Any]:
        """Serialize metadata without ever including the sealed message body."""
        is_unlocked, days_until = self.status_for_date(today)
        return {
            "id": self.id,
            "title": self.title,
            "unlock_date": self.unlock_date,
            "status": "unlocked" if is_unlocked else "locked",
            "is_unlocked": is_unlocked,
            "days_until_unlock": days_until,
            "tags": list(self.tags),
            "sealed_at": self.sealed_at,
            "opened_at": self.opened_at,
        }

    def to_opened_dict(self, *, today: date) -> dict[str, Any]:
        """Serialize an unlocked capsule including its message body."""
        data = self.to_metadata_dict(today=today)
        data["message"] = self.message
        return data


class TimeCapsuleStore:
    """Standalone WAL SQLite store for Kiri's Time Capsule Vault."""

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

    def today_utc(self) -> date:
        return self._now_utc().date()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS time_capsules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    unlock_date TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    sealed_at TEXT NOT NULL,
                    opened_at TEXT,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS time_capsule_tags (
                    capsule_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (capsule_id, tag),
                    FOREIGN KEY (capsule_id) REFERENCES time_capsules(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_time_capsules_active_unlock
                    ON time_capsules (is_deleted, unlock_date ASC, id ASC);

                CREATE INDEX IF NOT EXISTS idx_time_capsule_tags_tag
                    ON time_capsule_tags (tag, capsule_id);
                """
            )

    def _row_to_record(self, row: sqlite3.Row) -> TimeCapsuleRecord:
        try:
            raw_tags = json.loads(row["tags_json"] or "[]")
            tags = tuple(str(t) for t in raw_tags if isinstance(t, str) and t)
        except Exception:
            tags = ()
        return TimeCapsuleRecord(
            id=int(row["id"]),
            title=str(row["title"] or ""),
            message=str(row["message"] or ""),
            unlock_date=str(row["unlock_date"] or ""),
            tags=tags,
            sealed_at=str(row["sealed_at"] or ""),
            opened_at=str(row["opened_at"]) if row["opened_at"] is not None else None,
            is_deleted=bool(row["is_deleted"]),
            deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    def __enter__(self) -> TimeCapsuleStore:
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
                logger.debug("Error closing TimeCapsuleStore connection", exc_info=True)

    def seal(
        self,
        *,
        title: str,
        message: str,
        unlock_date: str,
        tags: Sequence[str] | None = None,
    ) -> TimeCapsuleRecord:
        if not isinstance(title, str):
            raise ValueError("title must be a non-empty string.")
        cleaned_title = _clean_single_line(title, max_len=MAX_TITLE_CHARS)
        if not cleaned_title:
            raise ValueError("title must not be empty.")

        if not isinstance(message, str):
            raise ValueError("message must be a non-empty string.")
        cleaned_message = _clean_message(message)
        if not cleaned_message:
            raise ValueError("message must not be empty.")

        valid_unlock_date = _validate_iso_date(unlock_date, field_name="unlock_date")
        norm_tags = _normalize_tags(tags)

        sealed_at = _format_utc_iso(self._now_utc())
        tags_json = json.dumps(list(norm_tags), ensure_ascii=False)

        with self._lock:
            if self._closed:
                raise RuntimeError("TimeCapsuleStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO time_capsules (title, message, unlock_date, tags_json, sealed_at, opened_at, is_deleted, deleted_at)
                    VALUES (?, ?, ?, ?, ?, NULL, 0, NULL)
                    """,
                    (cleaned_title, cleaned_message, valid_unlock_date, tags_json, sealed_at),
                )
                capsule_id = int(cur.lastrowid)
                if norm_tags:
                    self._conn.executemany(
                        "INSERT INTO time_capsule_tags (capsule_id, tag) VALUES (?, ?)",
                        [(capsule_id, tag) for tag in norm_tags],
                    )
        return TimeCapsuleRecord(
            id=capsule_id,
            title=cleaned_title,
            message=cleaned_message,
            unlock_date=valid_unlock_date,
            tags=norm_tags,
            sealed_at=sealed_at,
            opened_at=None,
            is_deleted=False,
            deleted_at=None,
        )

    def get(self, capsule_id: int, *, include_deleted: bool = False) -> TimeCapsuleRecord | None:
        cid = _parse_positive_int(capsule_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("TimeCapsuleStore is closed.")
            if include_deleted:
                row = self._conn.execute(
                    "SELECT * FROM time_capsules WHERE id = ?",
                    (cid,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM time_capsules WHERE id = ? AND is_deleted = 0",
                    (cid,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_capsules(
        self,
        *,
        status: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        include_deleted: bool = False,
    ) -> list[TimeCapsuleRecord]:
        eff_limit = _parse_limit(limit)
        eff_status = _normalize_status_filter(status)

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

        today_iso = self.today_utc().isoformat()
        clauses: list[str] = []
        params: list[Any] = []

        if not include_deleted:
            clauses.append("c.is_deleted = 0")
        if eff_status == "locked":
            clauses.append("c.unlock_date > ?")
            params.append(today_iso)
        elif eff_status == "unlocked":
            clauses.append("c.unlock_date <= ?")
            params.append(today_iso)
        if eff_tag is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM time_capsule_tags ct WHERE ct.capsule_id = c.id AND ct.tag = ?)"
            )
            params.append(eff_tag)
        if eff_query is not None:
            like_pat = f"%{_escape_like(eff_query)}%"
            clauses.append(
                "("
                "LOWER(c.title) LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM time_capsule_tags ct2 WHERE ct2.capsule_id = c.id AND ct2.tag LIKE ? ESCAPE '\\')"
                ")"
            )
            params.extend([like_pat, like_pat])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT c.* FROM time_capsules c {where_sql} "
            "ORDER BY c.unlock_date ASC, c.id ASC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("TimeCapsuleStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def open_capsule(self, capsule_id: int) -> tuple[TimeCapsuleRecord | None, bool, int]:
        """Attempt to open an active capsule. Returns (record, is_unlocked, days_until_unlock)."""
        cid = _parse_positive_int(capsule_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("TimeCapsuleStore is closed.")
            row = self._conn.execute(
                "SELECT * FROM time_capsules WHERE id = ? AND is_deleted = 0",
                (cid,),
            ).fetchone()
            if row is None:
                return None, False, 0
            rec = self._row_to_record(row)
            now_dt = self._now_utc()
            is_unlocked, days_left = rec.status_for_date(now_dt.date())
            if not is_unlocked:
                return rec, False, days_left
            if rec.opened_at is None:
                opened_at = _format_utc_iso(now_dt)
                with self._conn:
                    self._conn.execute(
                        "UPDATE time_capsules SET opened_at = ? WHERE id = ? AND opened_at IS NULL",
                        (opened_at, cid),
                    )
                    updated_row = self._conn.execute(
                        "SELECT * FROM time_capsules WHERE id = ?",
                        (cid,),
                    ).fetchone()
                if updated_row is not None:
                    return self._row_to_record(updated_row), True, 0
            return rec, True, 0

    def remove(self, capsule_id: int) -> TimeCapsuleRecord | None:
        cid = _parse_positive_int(capsule_id, field_name="id")
        deleted_at = _format_utc_iso(self._now_utc())
        with self._lock:
            if self._closed:
                raise RuntimeError("TimeCapsuleStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE time_capsules SET is_deleted = 1, deleted_at = ? WHERE id = ? AND is_deleted = 0",
                    (deleted_at, cid),
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM time_capsules WHERE id = ?",
                    (cid,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None


def _resolve_db_path(ctx: ToolContext) -> Path:
    for cfg_obj in (ctx.config, ctx.global_config):
        if isinstance(cfg_obj, Mapping):
            tc_cfg = cfg_obj.get("time_capsule")
            if isinstance(tc_cfg, Mapping):
                raw_path = tc_cfg.get("db_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    return Path(raw_path.strip())

    mem = getattr(ctx, "memory", None)
    mem_db = getattr(mem, "db_path", None) if mem is not None else None
    if mem_db is not None and str(mem_db).strip() and str(mem_db).strip() != ":memory:":
        return Path(str(mem_db)).resolve().parent / DEFAULT_TIME_CAPSULE_DB_FILENAME

    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_TIME_CAPSULE_DB_FILENAME


def _acquire_store(
    ctx: ToolContext,
    bound_store: TimeCapsuleStore | None,
    bound_db_path: str | Path | None,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[TimeCapsuleStore, bool]:
    if bound_store is not None:
        return bound_store, False
    if bound_db_path is not None:
        return TimeCapsuleStore(db_path=bound_db_path, now_fn=now_fn), True
    state = getattr(ctx, "state", None)
    if state is not None:
        existing = getattr(state, "time_capsule_store", None)
        if isinstance(existing, TimeCapsuleStore):
            return existing, False
    return TimeCapsuleStore(db_path=_resolve_db_path(ctx), now_fn=now_fn), True


def _emit_capsule_event(
    ctx: ToolContext,
    *,
    action: str,
    capsule_id: int,
    title: str,
    unlock_date: str,
    status: str,
) -> None:
    if ctx.bus is None:
        return
    try:
        ctx.bus.emit_nowait(
            Event(
                topic="time_capsule.updated",
                payload={
                    "action": action,
                    "id": capsule_id,
                    "title": title,
                    "unlock_date": unlock_date,
                    "status": status,
                },
                source="time_capsule",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        logger.debug("Failed emitting time_capsule.updated event", exc_info=True)


def _err_result(message: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
        summary=summary or message[:120],
    )


def register_time_capsule_tools(
    registry: ToolRegistry,
    *,
    store: TimeCapsuleStore | None = None,
    db_path: str | Path | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> None:
    """Register Kiri's Time Capsule Vault tools (`capsule_seal`, `capsule_list`, `capsule_open`, `capsule_remove`)."""

    async def _handle_capsule_seal(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[TimeCapsuleRecord, date]:
            tc_store, should_close = _acquire_store(ctx, store, db_path, now_fn=now_fn)
            try:
                rec = tc_store.seal(
                    title=args.get("title"),  # type: ignore[arg-type]
                    message=args.get("message"),  # type: ignore[arg-type]
                    unlock_date=args.get("unlock_date"),  # type: ignore[arg-type]
                    tags=args.get("tags"),
                )
                return rec, tc_store.today_utc()
            finally:
                if should_close:
                    tc_store.close()

        try:
            rec, today = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid time capsule input")

        meta = rec.to_metadata_dict(today=today)
        _emit_capsule_event(
            ctx,
            action="seal",
            capsule_id=rec.id,
            title=rec.title,
            unlock_date=rec.unlock_date,
            status=meta["status"],
        )
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "capsule": meta}, ensure_ascii=False),
            summary=f"sealed time capsule #{rec.id} until {rec.unlock_date}",
        )

    async def _handle_capsule_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[list[TimeCapsuleRecord], date]:
            tc_store, should_close = _acquire_store(ctx, store, db_path, now_fn=now_fn)
            try:
                records = tc_store.list_capsules(
                    status=args.get("status"),
                    tag=args.get("tag"),
                    query=args.get("query"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
                return records, tc_store.today_utc()
            finally:
                if should_close:
                    tc_store.close()

        try:
            records, today = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid time capsule filter")

        items = [r.to_metadata_dict(today=today) for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "capsules": items}, ensure_ascii=False),
            summary=f"listed {len(items)} time capsule(s)",
        )

    async def _handle_capsule_open(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, TimeCapsuleRecord | None, bool, int, date]:
            cid = _parse_positive_int(args.get("id"), field_name="id")
            tc_store, should_close = _acquire_store(ctx, store, db_path, now_fn=now_fn)
            try:
                rec, is_unlocked, days_left = tc_store.open_capsule(cid)
                return cid, rec, is_unlocked, days_left, tc_store.today_utc()
            finally:
                if should_close:
                    tc_store.close()

        try:
            cid, rec, is_unlocked, days_left, today = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid time capsule id")

        if rec is None:
            return _err_result(
                f"No active time capsule found with id {cid}.",
                summary=f"time capsule #{cid} not found",
            )
        if not is_unlocked:
            day_word = "day" if days_left == 1 else "days"
            friendly_err = (
                f"Time capsule #{rec.id} ('{rec.title}') is still sealed until "
                f"{rec.unlock_date} ({days_left} {day_word} remaining)."
            )
            return ToolResult(
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "locked": True,
                        "id": rec.id,
                        "title": rec.title,
                        "unlock_date": rec.unlock_date,
                        "days_until_unlock": days_left,
                        "error": friendly_err,
                    },
                    ensure_ascii=False,
                ),
                summary=f"time capsule #{rec.id} locked until {rec.unlock_date}",
            )

        _emit_capsule_event(
            ctx,
            action="open",
            capsule_id=rec.id,
            title=rec.title,
            unlock_date=rec.unlock_date,
            status="unlocked",
        )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "capsule": rec.to_opened_dict(today=today)},
                ensure_ascii=False,
            ),
            summary=f"opened time capsule #{rec.id} ({rec.title[:50]})",
        )

    async def _handle_capsule_remove(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, TimeCapsuleRecord | None, date]:
            cid = _parse_positive_int(args.get("id"), field_name="id")
            tc_store, should_close = _acquire_store(ctx, store, db_path, now_fn=now_fn)
            try:
                return cid, tc_store.remove(cid), tc_store.today_utc()
            finally:
                if should_close:
                    tc_store.close()

        try:
            cid, removed, today = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid time capsule id")

        if removed is None:
            return _err_result(
                f"No active time capsule found with id {cid}.",
                summary=f"time capsule #{cid} not found",
            )
        is_unlocked, _ = removed.status_for_date(today)
        _emit_capsule_event(
            ctx,
            action="remove",
            capsule_id=removed.id,
            title=removed.title,
            unlock_date=removed.unlock_date,
            status="unlocked" if is_unlocked else "locked",
        )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "removed_id": removed.id,
                    "title": removed.title,
                    "deleted_at": removed.deleted_at,
                },
                ensure_ascii=False,
            ),
            summary=f"removed time capsule #{removed.id}",
        )

    registry.register(
        ToolSpec(
            name="capsule_seal",
            description=(
                "Seal a message inside Kiri's Time Capsule Vault until a target ISO unlock date (YYYY-MM-DD), "
                "with a title and optional tags."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short label visible while the capsule is locked."},
                    "message": {"type": "string", "description": "Sealed message body kept hidden until unlock_date."},
                    "unlock_date": {
                        "type": "string",
                        "description": "ISO date (YYYY-MM-DD) on which the capsule unlocks.",
                    },
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of tags for organizing and filtering capsules.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_capsule_seal,
            mutating=True,
            worker_allowed=False,
            source="time_capsule",
        )
    )
    registry.register(
        ToolSpec(
            name="capsule_list",
            description=(
                "List time capsule metadata with locked/unlocked status and days until unlock. "
                "Never includes the sealed message body."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "status": {
                        "type": ["string", "null"],
                        "enum": [*VALID_STATUS_FILTERS, None],
                        "description": "Optional status filter ('all', 'locked', or 'unlocked').",
                    },
                    "tag": {"type": ["string", "null"], "description": "Exact case-insensitive tag filter."},
                    "query": {
                        "type": ["string", "null"],
                        "description": "Case-insensitive literal search across title and tags only.",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": f"Maximum entries to return (1..{MAX_LIST_LIMIT}).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_capsule_list,
            mutating=False,
            worker_allowed=True,
            source="time_capsule",
        )
    )
    registry.register(
        ToolSpec(
            name="capsule_open",
            description=(
                "Open a time capsule by its numeric ID to read its message body once unlock_date is reached. "
                "Returns a friendly locked error before unlock_date."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the time capsule to open."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_capsule_open,
            mutating=False,
            worker_allowed=True,
            source="time_capsule",
        )
    )
    registry.register(
        ToolSpec(
            name="capsule_remove",
            description="Soft-delete an active time capsule entry by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the time capsule to remove."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_capsule_remove,
            mutating=True,
            worker_allowed=False,
            source="time_capsule",
        )
    )
