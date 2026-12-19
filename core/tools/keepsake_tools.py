from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
)

logger = logging.getLogger(__name__)

DEFAULT_KEEPSAKE_DB_FILENAME: str = "keepsakes.db"
MAX_TITLE_CHARS: int = 160
MAX_MOMENT_CHARS: int = 2000
MAX_TAG_CHARS: int = 40
MAX_TAGS_PER_KEEPSAKE: int = 12
DEFAULT_LIST_LIMIT: int = 25
MAX_LIST_LIMIT: int = 100

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _clean_single_line(raw: str, *, max_len: int) -> str:
    cleaned = " ".join(_CTRL_ALL_RE.sub(" ", raw).split())
    return cleaned[:max_len].strip()


def _clean_moment(raw: str, *, max_len: int = MAX_MOMENT_CHARS) -> str:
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
        if len(normalized) >= MAX_TAGS_PER_KEEPSAKE:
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
class KeepsakeRecord:
    """Immutable keepsake entry persisted in SQLite."""

    id: int
    title: str
    moment: str
    tags: tuple[str, ...]
    date: str
    created_at: str
    is_deleted: bool = False
    deleted_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "moment": self.moment,
            "tags": list(self.tags),
            "date": self.date,
            "created_at": self.created_at,
        }


class KeepsakeStore:
    """Standalone WAL SQLite store for Kiri's Personal Keepsake Box."""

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
                CREATE TABLE IF NOT EXISTS keepsakes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL DEFAULT '',
                    moment TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    moment_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS keepsake_tags (
                    keepsake_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (keepsake_id, tag),
                    FOREIGN KEY (keepsake_id) REFERENCES keepsakes(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_keepsakes_active_date
                    ON keepsakes (is_deleted, moment_date DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_keepsake_tags_tag
                    ON keepsake_tags (tag, keepsake_id);
                """
            )

    def _row_to_record(self, row: sqlite3.Row) -> KeepsakeRecord:
        try:
            raw_tags = json.loads(row["tags_json"] or "[]")
            tags = tuple(str(t) for t in raw_tags if isinstance(t, str) and t)
        except Exception:
            tags = ()
        return KeepsakeRecord(
            id=int(row["id"]),
            title=str(row["title"] or ""),
            moment=str(row["moment"] or ""),
            tags=tags,
            date=str(row["moment_date"] or ""),
            created_at=str(row["created_at"] or ""),
            is_deleted=bool(row["is_deleted"]),
            deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    def __enter__(self) -> KeepsakeStore:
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
                logger.debug("Error closing KeepsakeStore connection", exc_info=True)

    def add(
        self,
        *,
        moment: str,
        title: str | None = None,
        tags: Sequence[str] | None = None,
        date: str | None = None,
    ) -> KeepsakeRecord:
        if not isinstance(moment, str):
            raise ValueError("moment must be a non-empty string.")
        cleaned_moment = _clean_moment(moment)
        if not cleaned_moment:
            raise ValueError("moment must not be empty.")

        if title is None:
            cleaned_title = ""
        elif isinstance(title, str):
            cleaned_title = _clean_single_line(title, max_len=MAX_TITLE_CHARS)
        else:
            raise ValueError("title must be a string or null.")

        norm_tags = _normalize_tags(tags)

        now_dt = self._now_utc()
        if date is None or (isinstance(date, str) and not date.strip()):
            moment_date = now_dt.strftime("%Y-%m-%d")
        else:
            moment_date = _validate_iso_date(date, field_name="date")
        created_at = _format_utc_iso(now_dt)
        tags_json = json.dumps(list(norm_tags), ensure_ascii=False)

        with self._lock:
            if self._closed:
                raise RuntimeError("KeepsakeStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO keepsakes (title, moment, tags_json, moment_date, created_at, is_deleted, deleted_at)
                    VALUES (?, ?, ?, ?, ?, 0, NULL)
                    """,
                    (cleaned_title, cleaned_moment, tags_json, moment_date, created_at),
                )
                keepsake_id = int(cur.lastrowid)
                if norm_tags:
                    self._conn.executemany(
                        "INSERT INTO keepsake_tags (keepsake_id, tag) VALUES (?, ?)",
                        [(keepsake_id, tag) for tag in norm_tags],
                    )
        return KeepsakeRecord(
            id=keepsake_id,
            title=cleaned_title,
            moment=cleaned_moment,
            tags=norm_tags,
            date=moment_date,
            created_at=created_at,
            is_deleted=False,
            deleted_at=None,
        )

    def get(self, keepsake_id: int, *, include_deleted: bool = False) -> KeepsakeRecord | None:
        kid = _parse_positive_int(keepsake_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("KeepsakeStore is closed.")
            if include_deleted:
                row = self._conn.execute(
                    "SELECT * FROM keepsakes WHERE id = ?",
                    (kid,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM keepsakes WHERE id = ? AND is_deleted = 0",
                    (kid,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_keepsakes(
        self,
        *,
        tag: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        include_deleted: bool = False,
    ) -> list[KeepsakeRecord]:
        eff_limit = _parse_limit(limit)

        eff_tag: str | None = None
        if tag is not None:
            norm = _normalize_tag(tag)
            if norm:
                eff_tag = norm

        eff_from: str | None = None
        if date_from is not None:
            if not isinstance(date_from, str):
                raise ValueError("date_from must be an ISO date string (YYYY-MM-DD).")
            if date_from.strip():
                eff_from = _validate_iso_date(date_from, field_name="date_from")

        eff_to: str | None = None
        if date_to is not None:
            if not isinstance(date_to, str):
                raise ValueError("date_to must be an ISO date string (YYYY-MM-DD).")
            if date_to.strip():
                eff_to = _validate_iso_date(date_to, field_name="date_to")

        if eff_from is not None and eff_to is not None and eff_from > eff_to:
            raise ValueError(f"date_from ({eff_from}) must not be after date_to ({eff_to}).")

        eff_query: str | None = None
        if query is not None:
            if not isinstance(query, str):
                raise ValueError("query must be a string or null.")
            cleaned_q = _clean_single_line(query, max_len=200).lower()
            if cleaned_q:
                eff_query = cleaned_q

        clauses: list[str] = []
        params: list[Any] = []

        if not include_deleted:
            clauses.append("k.is_deleted = 0")
        if eff_tag is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM keepsake_tags kt WHERE kt.keepsake_id = k.id AND kt.tag = ?)"
            )
            params.append(eff_tag)
        if eff_from is not None:
            clauses.append("k.moment_date >= ?")
            params.append(eff_from)
        if eff_to is not None:
            clauses.append("k.moment_date <= ?")
            params.append(eff_to)
        if eff_query is not None:
            like_pat = f"%{_escape_like(eff_query)}%"
            clauses.append(
                "("
                "LOWER(k.title) LIKE ? ESCAPE '\\' "
                "OR LOWER(k.moment) LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM keepsake_tags kt2 WHERE kt2.keepsake_id = k.id AND kt2.tag LIKE ? ESCAPE '\\')"
                ")"
            )
            params.extend([like_pat, like_pat, like_pat])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT k.* FROM keepsakes k {where_sql} "
            "ORDER BY k.moment_date DESC, k.id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("KeepsakeStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def forget(self, keepsake_id: int) -> KeepsakeRecord | None:
        kid = _parse_positive_int(keepsake_id, field_name="id")
        deleted_at = _format_utc_iso(self._now_utc())
        with self._lock:
            if self._closed:
                raise RuntimeError("KeepsakeStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE keepsakes SET is_deleted = 1, deleted_at = ? WHERE id = ? AND is_deleted = 0",
                    (deleted_at, kid),
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM keepsakes WHERE id = ?",
                    (kid,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None


def _resolve_db_path(ctx: ToolContext) -> Path:
    for cfg_obj in (ctx.config, ctx.global_config):
        if isinstance(cfg_obj, Mapping):
            ks_cfg = cfg_obj.get("keepsake")
            if isinstance(ks_cfg, Mapping):
                raw_path = ks_cfg.get("db_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    return Path(raw_path.strip())

    mem = getattr(ctx, "memory", None)
    mem_db = getattr(mem, "db_path", None) if mem is not None else None
    if mem_db is not None and str(mem_db).strip() and str(mem_db).strip() != ":memory:":
        return Path(str(mem_db)).resolve().parent / DEFAULT_KEEPSAKE_DB_FILENAME

    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_KEEPSAKE_DB_FILENAME


def _acquire_store(
    ctx: ToolContext,
    bound_store: KeepsakeStore | None,
    bound_db_path: str | Path | None,
) -> tuple[KeepsakeStore, bool]:
    if bound_store is not None:
        return bound_store, False
    if bound_db_path is not None:
        return KeepsakeStore(db_path=bound_db_path), True
    state = getattr(ctx, "state", None)
    if state is not None:
        existing = getattr(state, "keepsake_store", None)
        if isinstance(existing, KeepsakeStore):
            return existing, False
    return KeepsakeStore(db_path=_resolve_db_path(ctx)), True


def _err_result(message: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
        summary=summary or message[:120],
    )


def register_keepsake_tools(
    registry: ToolRegistry,
    *,
    store: KeepsakeStore | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Register Kiri's Personal Keepsake Box tools (`keepsake_add`, `keepsake_list`, `keepsake_forget`)."""

    async def _handle_keepsake_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> KeepsakeRecord:
            ks_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return ks_store.add(
                    moment=args.get("moment"),  # type: ignore[arg-type]
                    title=args.get("title"),
                    tags=args.get("tags"),
                    date=args.get("date"),
                )
            finally:
                if should_close:
                    ks_store.close()

        try:
            rec = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid keepsake input")

        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "keepsake": rec.to_dict()}, ensure_ascii=False),
            summary=f"saved keepsake #{rec.id} ({rec.date})",
        )

    async def _handle_keepsake_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> list[KeepsakeRecord]:
            ks_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return ks_store.list_keepsakes(
                    tag=args.get("tag"),
                    date_from=args.get("date_from"),
                    date_to=args.get("date_to"),
                    query=args.get("query"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    ks_store.close()

        try:
            records = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid keepsake filter")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "keepsakes": items}, ensure_ascii=False),
            summary=f"listed {len(items)} keepsake(s)",
        )

    async def _handle_keepsake_forget(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, KeepsakeRecord | None]:
            kid = _parse_positive_int(args.get("id"), field_name="id")
            ks_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return kid, ks_store.forget(kid)
            finally:
                if should_close:
                    ks_store.close()

        try:
            kid, forgotten = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid keepsake id")

        if forgotten is None:
            return _err_result(
                f"No active keepsake found with id {kid}.",
                summary=f"keepsake #{kid} not found",
            )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "forgotten_id": forgotten.id,
                    "deleted_at": forgotten.deleted_at,
                },
                ensure_ascii=False,
            ),
            summary=f"forgot keepsake #{forgotten.id}",
        )

    registry.register(
        ToolSpec(
            name="keepsake_add",
            description="Save a meaningful moment into Kiri's Personal Keepsake Box with optional title, tags, and ISO date (YYYY-MM-DD).",
            parameters={
                "type": "object",
                "properties": {
                    "moment": {"type": "string", "description": "Description of the meaningful moment to preserve."},
                    "title": {"type": ["string", "null"], "description": "Optional short title for the keepsake."},
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of tags for organizing and filtering keepsakes.",
                    },
                    "date": {
                        "type": ["string", "null"],
                        "description": "Optional ISO date (YYYY-MM-DD). Defaults to today's UTC date.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_keepsake_add,
            mutating=True,
            worker_allowed=False,
            source="keepsake",
        )
    )
    registry.register(
        ToolSpec(
            name="keepsake_list",
            description="List saved moments from Kiri's Personal Keepsake Box with optional tag, date range, and text search filters.",
            parameters={
                "type": "object",
                "properties": {
                    "tag": {"type": ["string", "null"], "description": "Exact case-insensitive tag filter."},
                    "date_from": {"type": ["string", "null"], "description": "Inclusive start date (YYYY-MM-DD)."},
                    "date_to": {"type": ["string", "null"], "description": "Inclusive end date (YYYY-MM-DD)."},
                    "query": {"type": ["string", "null"], "description": "Case-insensitive literal search across title, moment, and tags."},
                    "limit": {"type": ["integer", "null"], "description": f"Maximum entries to return (1..{MAX_LIST_LIMIT})."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_keepsake_list,
            mutating=False,
            worker_allowed=True,
            source="keepsake",
        )
    )
    registry.register(
        ToolSpec(
            name="keepsake_forget",
            description="Soft-delete an active keepsake entry by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the keepsake to soft-delete."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_keepsake_forget,
            mutating=True,
            worker_allowed=False,
            source="keepsake",
        )
    )
