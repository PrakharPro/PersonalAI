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

from core.bus import Event, Priority
from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
)

logger = logging.getLogger(__name__)

DEFAULT_SNIPPET_DB_FILENAME: str = "snippets.db"
MAX_TITLE_CHARS: int = 160
MAX_LANGUAGE_CHARS: int = 40
MAX_CODE_CHARS: int = 16_000
MAX_DESCRIPTION_CHARS: int = 1000
MAX_TAG_CHARS: int = 40
MAX_TAGS_PER_SNIPPET: int = 12
MAX_QUERY_CHARS: int = 200
DEFAULT_LIST_LIMIT: int = 25
MAX_LIST_LIMIT: int = 100

_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _clean_single_line(raw: str, *, max_len: int) -> str:
    cleaned = " ".join(_CTRL_ALL_RE.sub(" ", raw).split())
    return cleaned[:max_len].strip()


def _normalize_language(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("language must be a non-empty string.")
    cleaned = _clean_single_line(raw, max_len=MAX_LANGUAGE_CHARS).lower()
    if not cleaned:
        raise ValueError("language must not be empty.")
    return cleaned


def _clean_code(raw: Any, *, max_len: int = MAX_CODE_CHARS) -> str:
    if not isinstance(raw, str):
        raise ValueError("code must be a non-empty string.")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_KEEP_NEWLINE_RE.sub("", normalized)
    if not cleaned.strip():
        raise ValueError("code must not be empty.")
    if len(cleaned) > max_len:
        raise ValueError(f"code exceeds maximum length of {max_len} characters.")
    return cleaned


def _clean_description(raw: Any, *, max_len: int = MAX_DESCRIPTION_CHARS) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("description must be a string or null.")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_KEEP_NEWLINE_RE.sub("", normalized).strip()
    return cleaned[:max_len].strip()


def _normalize_tag(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"Each tag must be a string, got {type(raw).__name__}.")
    return _clean_single_line(raw, max_len=MAX_TAG_CHARS).lstrip("#").strip().lower()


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
        if len(normalized) >= MAX_TAGS_PER_SNIPPET:
            break
    return tuple(normalized)


def _clean_query(raw: Any, *, max_len: int = MAX_QUERY_CHARS) -> str:
    if not isinstance(raw, str):
        raise ValueError("query must be a non-empty string.")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_KEEP_NEWLINE_RE.sub("", normalized).strip()
    if not cleaned:
        raise ValueError("query must not be empty.")
    return cleaned[:max_len]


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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class SnippetRecord:
    """Immutable code snippet entry persisted in SQLite."""

    id: int
    title: str
    language: str
    code: str
    description: str
    tags: tuple[str, ...]
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "language": self.language,
            "code": self.code,
            "description": self.description,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class SnippetStore:
    """Standalone WAL SQLite store for Kiri's Code Snippet Vault."""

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
                CREATE TABLE IF NOT EXISTS snippets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    title_key TEXT NOT NULL UNIQUE,
                    language TEXT NOT NULL,
                    code TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS snippet_tags (
                    snippet_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (snippet_id, tag),
                    FOREIGN KEY (snippet_id) REFERENCES snippets(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_snippets_updated
                    ON snippets (updated_at DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_snippets_language
                    ON snippets (language, updated_at DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_snippet_tags_tag
                    ON snippet_tags (tag, snippet_id);
                """
            )

    def _row_to_record(self, row: sqlite3.Row) -> SnippetRecord:
        try:
            raw_tags = json.loads(row["tags_json"] or "[]")
            tags = tuple(str(t) for t in raw_tags if isinstance(t, str) and t)
        except Exception:
            tags = ()
        return SnippetRecord(
            id=int(row["id"]),
            title=str(row["title"] or ""),
            language=str(row["language"] or ""),
            code=str(row["code"] or ""),
            description=str(row["description"] or ""),
            tags=tags,
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def __enter__(self) -> SnippetStore:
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
                logger.debug("Error closing SnippetStore connection", exc_info=True)

    def save(
        self,
        *,
        title: str,
        language: str,
        code: str,
        tags: Sequence[str] | None = None,
        description: str | None = None,
    ) -> tuple[SnippetRecord, bool]:
        if not isinstance(title, str):
            raise ValueError("title must be a non-empty string.")
        cleaned_title = _clean_single_line(title, max_len=MAX_TITLE_CHARS)
        if not cleaned_title:
            raise ValueError("title must not be empty.")

        norm_language = _normalize_language(language)
        cleaned_code = _clean_code(code)
        cleaned_description = _clean_description(description)
        norm_tags = _normalize_tags(tags)
        title_key = cleaned_title.casefold()

        now_iso = _format_utc_iso(self._now_utc())
        tags_json = json.dumps(list(norm_tags), ensure_ascii=False)

        with self._lock:
            if self._closed:
                raise RuntimeError("SnippetStore is closed.")
            with self._conn:
                existing = self._conn.execute(
                    "SELECT id, created_at FROM snippets WHERE title_key = ?",
                    (title_key,),
                ).fetchone()
                if existing is not None:
                    snippet_id = int(existing["id"])
                    created_at = str(existing["created_at"] or now_iso)
                    self._conn.execute(
                        """
                        UPDATE snippets
                        SET title = ?, language = ?, code = ?, description = ?, tags_json = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            cleaned_title,
                            norm_language,
                            cleaned_code,
                            cleaned_description,
                            tags_json,
                            now_iso,
                            snippet_id,
                        ),
                    )
                    self._conn.execute(
                        "DELETE FROM snippet_tags WHERE snippet_id = ?",
                        (snippet_id,),
                    )
                    if norm_tags:
                        self._conn.executemany(
                            "INSERT INTO snippet_tags (snippet_id, tag) VALUES (?, ?)",
                            [(snippet_id, tag) for tag in norm_tags],
                        )
                    updated = True
                else:
                    created_at = now_iso
                    cur = self._conn.execute(
                        """
                        INSERT INTO snippets (
                            title, title_key, language, code, description, tags_json, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cleaned_title,
                            title_key,
                            norm_language,
                            cleaned_code,
                            cleaned_description,
                            tags_json,
                            created_at,
                            now_iso,
                        ),
                    )
                    snippet_id = int(cur.lastrowid)
                    if norm_tags:
                        self._conn.executemany(
                            "INSERT INTO snippet_tags (snippet_id, tag) VALUES (?, ?)",
                            [(snippet_id, tag) for tag in norm_tags],
                        )
                    updated = False

        record = SnippetRecord(
            id=snippet_id,
            title=cleaned_title,
            language=norm_language,
            code=cleaned_code,
            description=cleaned_description,
            tags=norm_tags,
            created_at=created_at,
            updated_at=now_iso,
        )
        return record, updated

    def get(self, snippet_id: int) -> SnippetRecord | None:
        sid = _parse_positive_int(snippet_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("SnippetStore is closed.")
            row = self._conn.execute(
                "SELECT * FROM snippets WHERE id = ?",
                (sid,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def _build_filter_clauses(
        self,
        *,
        language: str | None = None,
        tag: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if language is not None:
            if not isinstance(language, str):
                raise ValueError("language must be a string or null.")
            norm_lang = _clean_single_line(language, max_len=MAX_LANGUAGE_CHARS).lower()
            if norm_lang:
                clauses.append("s.language = ?")
                params.append(norm_lang)

        if tag is not None:
            norm_tag = _normalize_tag(tag)
            if norm_tag:
                clauses.append(
                    "EXISTS (SELECT 1 FROM snippet_tags st WHERE st.snippet_id = s.id AND st.tag = ?)"
                )
                params.append(norm_tag)

        return clauses, params

    def list_snippets(
        self,
        *,
        language: str | None = None,
        tag: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[SnippetRecord]:
        eff_limit = _parse_limit(limit)
        clauses, params = self._build_filter_clauses(language=language, tag=tag)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT s.* FROM snippets s {where_sql} "
            "ORDER BY s.updated_at DESC, s.id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("SnippetStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def search(
        self,
        query: str,
        *,
        language: str | None = None,
        tag: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[SnippetRecord]:
        cleaned_q = _clean_query(query)
        eff_limit = _parse_limit(limit)
        clauses, params = self._build_filter_clauses(language=language, tag=tag)

        query_lower = cleaned_q.lower()
        clauses.append(
            "("
            "INSTR(LOWER(s.title), ?) > 0 "
            "OR INSTR(LOWER(s.code), ?) > 0 "
            "OR INSTR(LOWER(s.description), ?) > 0"
            ")"
        )
        params.extend([query_lower, query_lower, query_lower])

        where_sql = f"WHERE {' AND '.join(clauses)}"
        sql = (
            f"SELECT s.* FROM snippets s {where_sql} "
            "ORDER BY s.updated_at DESC, s.id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("SnippetStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def delete(self, snippet_id: int) -> SnippetRecord | None:
        sid = _parse_positive_int(snippet_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("SnippetStore is closed.")
            with self._conn:
                row = self._conn.execute(
                    "SELECT * FROM snippets WHERE id = ?",
                    (sid,),
                ).fetchone()
                if row is None:
                    return None
                self._conn.execute("DELETE FROM snippets WHERE id = ?", (sid,))
        return self._row_to_record(row)


def _resolve_db_path(ctx: ToolContext) -> Path:
    for cfg_obj in (ctx.config, ctx.global_config):
        if isinstance(cfg_obj, Mapping):
            sn_cfg = cfg_obj.get("snippet")
            if isinstance(sn_cfg, Mapping):
                raw_path = sn_cfg.get("db_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    return Path(raw_path.strip())

    mem = getattr(ctx, "memory", None)
    mem_db = getattr(mem, "db_path", None) if mem is not None else None
    if mem_db is not None and str(mem_db).strip() and str(mem_db).strip() != ":memory:":
        return Path(str(mem_db)).resolve().parent / DEFAULT_SNIPPET_DB_FILENAME

    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_SNIPPET_DB_FILENAME


def _acquire_store(
    ctx: ToolContext,
    bound_store: SnippetStore | None,
    bound_db_path: str | Path | None,
) -> tuple[SnippetStore, bool]:
    if bound_store is not None:
        return bound_store, False
    if bound_db_path is not None:
        return SnippetStore(db_path=bound_db_path), True
    state = getattr(ctx, "state", None)
    if state is not None:
        existing = getattr(state, "snippet_store", None)
        if isinstance(existing, SnippetStore):
            return existing, False
    return SnippetStore(db_path=_resolve_db_path(ctx)), True


def _err_result(message: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
        summary=summary or message[:120],
    )


def _emit_snippet_event(
    ctx: ToolContext,
    *,
    topic: str,
    action: str,
    snippet: SnippetRecord,
) -> None:
    if ctx.bus is None:
        return
    try:
        ctx.bus.emit_nowait(
            Event(
                topic=topic,
                payload={
                    "action": action,
                    "id": snippet.id,
                    "title": snippet.title,
                    "language": snippet.language,
                    "tags": list(snippet.tags),
                },
                source="snippet",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        logger.debug("Failed emitting %s event", topic, exc_info=True)


def register_snippet_tools(
    registry: ToolRegistry,
    *,
    store: SnippetStore | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Register Kiri's Code Snippet Vault tools (`snippet_save`, `snippet_get`, `snippet_list`, `snippet_search`, `snippet_delete`)."""

    async def _handle_snippet_save(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[SnippetRecord, bool]:
            sn_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return sn_store.save(
                    title=args.get("title"),  # type: ignore[arg-type]
                    language=args.get("language"),  # type: ignore[arg-type]
                    code=args.get("code"),  # type: ignore[arg-type]
                    tags=args.get("tags"),
                    description=args.get("description"),
                )
            finally:
                if should_close:
                    sn_store.close()

        try:
            rec, updated = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid snippet input")

        action = "updated" if updated else "created"
        _emit_snippet_event(ctx, topic="snippet.saved", action=action, snippet=rec)
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "action": action,
                    "updated": updated,
                    "snippet": rec.to_dict(),
                },
                ensure_ascii=False,
            ),
            summary=f"{action} snippet #{rec.id} ({rec.language}): {rec.title[:60]}",
        )

    async def _handle_snippet_get(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, SnippetRecord | None]:
            sid = _parse_positive_int(args.get("id"), field_name="id")
            sn_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return sid, sn_store.get(sid)
            finally:
                if should_close:
                    sn_store.close()

        try:
            sid, rec = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid snippet id")

        if rec is None:
            return _err_result(
                f"No snippet found with id {sid}.",
                summary=f"snippet #{sid} not found",
            )
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "snippet": rec.to_dict()}, ensure_ascii=False),
            summary=f"fetched snippet #{rec.id} ({rec.language})",
        )

    async def _handle_snippet_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> list[SnippetRecord]:
            sn_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return sn_store.list_snippets(
                    language=args.get("language"),
                    tag=args.get("tag"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    sn_store.close()

        try:
            records = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid snippet filter")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "snippets": items}, ensure_ascii=False),
            summary=f"listed {len(items)} snippet(s)",
        )

    async def _handle_snippet_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> list[SnippetRecord]:
            sn_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return sn_store.search(
                    query=args.get("query"),  # type: ignore[arg-type]
                    language=args.get("language"),
                    tag=args.get("tag"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    sn_store.close()

        try:
            records = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid snippet search")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "snippets": items}, ensure_ascii=False),
            summary=f"found {len(items)} matching snippet(s)",
        )

    async def _handle_snippet_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, SnippetRecord | None]:
            sid = _parse_positive_int(args.get("id"), field_name="id")
            sn_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return sid, sn_store.delete(sid)
            finally:
                if should_close:
                    sn_store.close()

        try:
            sid, deleted = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid snippet id")

        if deleted is None:
            return _err_result(
                f"No snippet found with id {sid}.",
                summary=f"snippet #{sid} not found",
            )
        _emit_snippet_event(ctx, topic="snippet.deleted", action="deleted", snippet=deleted)
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "deleted_id": deleted.id,
                    "title": deleted.title,
                },
                ensure_ascii=False,
            ),
            summary=f"deleted snippet #{deleted.id}",
        )

    registry.register(
        ToolSpec(
            name="snippet_save",
            description=(
                "Save a code snippet into Kiri's persistent Code Snippet Vault. "
                "Saving an existing title (case-insensitive) updates that snippet in place."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Unique title identifying the snippet."},
                    "language": {"type": "string", "description": "Programming language (e.g. python, typescript, sql)."},
                    "code": {
                        "type": "string",
                        "description": f"Source code content (non-empty, max {MAX_CODE_CHARS} characters).",
                    },
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": f"Optional tags for organizing and filtering (up to {MAX_TAGS_PER_SNIPPET}).",
                    },
                    "description": {
                        "type": ["string", "null"],
                        "description": "Optional note explaining what the snippet does or when to use it.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_snippet_save,
            mutating=True,
            worker_allowed=False,
            source="snippet",
        )
    )
    registry.register(
        ToolSpec(
            name="snippet_get",
            description="Retrieve a single saved code snippet from Kiri's Code Snippet Vault by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the snippet to retrieve."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_snippet_get,
            mutating=False,
            worker_allowed=True,
            source="snippet",
        )
    )
    registry.register(
        ToolSpec(
            name="snippet_list",
            description="List saved code snippets from Kiri's Code Snippet Vault with optional language and tag filters.",
            parameters={
                "type": "object",
                "properties": {
                    "language": {"type": ["string", "null"], "description": "Exact case-insensitive language filter."},
                    "tag": {"type": ["string", "null"], "description": "Exact case-insensitive tag filter."},
                    "limit": {"type": ["integer", "null"], "description": f"Maximum snippets to return (1..{MAX_LIST_LIMIT})."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_snippet_list,
            mutating=False,
            worker_allowed=True,
            source="snippet",
        )
    )
    registry.register(
        ToolSpec(
            name="snippet_search",
            description=(
                "Search Kiri's Code Snippet Vault by case-insensitive literal substring across "
                "title, code, and description, with optional language and tag filters."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Non-empty literal substring to match."},
                    "language": {"type": ["string", "null"], "description": "Optional exact case-insensitive language filter."},
                    "tag": {"type": ["string", "null"], "description": "Optional exact case-insensitive tag filter."},
                    "limit": {"type": ["integer", "null"], "description": f"Maximum snippets to return (1..{MAX_LIST_LIMIT})."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_snippet_search,
            mutating=False,
            worker_allowed=True,
            source="snippet",
        )
    )
    registry.register(
        ToolSpec(
            name="snippet_delete",
            description="Delete a saved code snippet from Kiri's Code Snippet Vault by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the snippet to delete."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_snippet_delete,
            mutating=True,
            worker_allowed=False,
            source="snippet",
        )
    )
