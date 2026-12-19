from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator

from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

DEFAULT_LIST_LIMIT = 25
MAX_LIST_LIMIT = 100
MAX_CONTENT_CHARS = 8000
MAX_TITLE_CHARS = 160
MAX_TAGS = 20
MAX_TAG_CHARS = 40

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")
_TAG_SPLIT_RE = re.compile(r"[,\s]+")
_DIGITS_RE = re.compile(r"^\d+$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _clean_single_line(value: Any, *, max_len: int) -> str:
    cleaned = _WS_RE.sub(" ", _CTRL_RE.sub(" ", str(value or ""))).strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len].rstrip()
    return cleaned


def _clean_content(value: Any, *, max_len: int = MAX_CONTENT_CHARS) -> str:
    raw = str(value or "").replace("\x00", "")
    cleaned = raw.strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len].rstrip()
    return cleaned


def normalize_tags(raw_tags: Any) -> list[str]:
    """Normalize tags from None, a comma/whitespace-separated string, or a string iterable."""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        candidates: Iterable[Any] = _TAG_SPLIT_RE.split(raw_tags)
    elif isinstance(raw_tags, (bytes, bytearray, Mapping)) or not isinstance(raw_tags, Iterable):
        raise ValueError("tags must be a list of strings, a string, or null.")
    else:
        candidates = raw_tags

    out: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        if item is None:
            continue
        cleaned = _CTRL_RE.sub(" ", str(item)).strip()
        cleaned = cleaned.lstrip("#").strip().lower()
        cleaned = _WS_RE.sub("-", cleaned).strip("-")
        if len(cleaned) > MAX_TAG_CHARS:
            cleaned = cleaned[:MAX_TAG_CHARS].rstrip("-")
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= MAX_TAGS:
            break
    return out


def _parse_pos_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, float):
        if val.is_integer() and val > 0:
            return int(val)
        return None
    if isinstance(val, str):
        text = val.strip()
        if _DIGITS_RE.fullmatch(text):
            parsed = int(text)
            return parsed if parsed > 0 else None
    return None


def _parse_bounded_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


@dataclass(slots=True)
class ScratchpadNote:
    """Single persisted scratchpad note or pinned idea."""

    id: int
    title: str
    content: str
    tags: tuple[str, ...]
    pinned: bool
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "content": self.content,
            "tags": list(self.tags),
            "pinned": self.pinned,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _row_to_note(row: sqlite3.Row) -> ScratchpadNote:
    raw_tags = row["tags_json"]
    try:
        parsed = json.loads(raw_tags) if raw_tags else []
        tags = tuple(str(t) for t in parsed) if isinstance(parsed, list) else ()
    except (TypeError, ValueError):
        tags = ()
    return ScratchpadNote(
        id=int(row["id"]),
        title=str(row["title"] or ""),
        content=str(row["content"] or ""),
        tags=tags,
        pinned=bool(int(row["pinned"] or 0)),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


class ScratchpadStore:
    """Zero-polling, thread-safe SQLite store for Kiri's quick scratchpad & idea vault."""

    def __init__(self, db_path: str | Path) -> None:
        raw = str(db_path).strip()
        self._is_memory = raw == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(raw)
        self._lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None
        if self._is_memory:
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._mem_conn.row_factory = sqlite3.Row
        else:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._is_memory:
                if self._mem_conn is None:
                    raise RuntimeError("ScratchpadStore in-memory connection is closed.")
                conn = self._mem_conn
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                return

            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout=5000;")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def initialize(self) -> None:
        with self._connect() as conn:
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scratchpad_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_scratchpad_pinned_updated
                    ON scratchpad_notes (pinned DESC, id DESC)
                """
            )

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None

    def __enter__(self) -> ScratchpadStore:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def add_note(
        self,
        content: str,
        *,
        title: str = "",
        tags: Sequence[str] | str | None = None,
        pinned: bool = False,
    ) -> ScratchpadNote:
        clean_content = _clean_content(content, max_len=MAX_CONTENT_CHARS)
        if not clean_content:
            raise ValueError("Note content must not be empty.")
        clean_title = _clean_single_line(title, max_len=MAX_TITLE_CHARS) if title is not None else ""
        norm_tags = normalize_tags(tags)
        pin_int = 1 if bool(pinned) else 0
        now = _utc_now_iso()
        tags_json = json.dumps(norm_tags, ensure_ascii=False)

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO scratchpad_notes (content, title, tags_json, pinned, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_content, clean_title, tags_json, pin_int, now, now),
            )
            note_id = int(cur.lastrowid)
        return ScratchpadNote(
            id=note_id,
            title=clean_title,
            content=clean_content,
            tags=tuple(norm_tags),
            pinned=bool(pin_int),
            created_at=now,
            updated_at=now,
        )

    def get_note(self, note_id: int) -> ScratchpadNote | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, content, title, tags_json, pinned, created_at, updated_at
                FROM scratchpad_notes
                WHERE id = ?
                """,
                (int(note_id),),
            ).fetchone()
        return _row_to_note(row) if row is not None else None

    def list_notes(
        self,
        *,
        tag: str | None = None,
        pinned_only: bool = False,
        query: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[ScratchpadNote]:
        bounded_limit = max(1, min(MAX_LIST_LIMIT, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []

        if pinned_only:
            clauses.append("pinned = 1")

        if tag is not None:
            norm_tag = normalize_tags([tag])
            if norm_tag:
                clauses.append(
                    "EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value = ?)"
                )
                params.append(norm_tag[0])

        if query is not None:
            q_norm = _clean_single_line(query, max_len=200).lower()
            if q_norm:
                clauses.append(
                    "("
                    "INSTR(lower(title), ?) > 0 "
                    "OR INSTR(lower(content), ?) > 0 "
                    "OR EXISTS (SELECT 1 FROM json_each(tags_json) WHERE INSTR(value, ?) > 0)"
                    ")"
                )
                params.extend((q_norm, q_norm, q_norm))

        sql = (
            "SELECT id, content, title, tags_json, pinned, created_at, updated_at "
            "FROM scratchpad_notes"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY pinned DESC, id DESC LIMIT ?"
        params.append(bounded_limit)

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_note(row) for row in rows]

    def delete_note(self, note_id: int) -> ScratchpadNote | None:
        target_id = int(note_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, content, title, tags_json, pinned, created_at, updated_at
                FROM scratchpad_notes
                WHERE id = ?
                """,
                (target_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM scratchpad_notes WHERE id = ?", (target_id,))
        return _row_to_note(row)

    def count_notes(self, *, pinned_only: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM scratchpad_notes"
        if pinned_only:
            sql += " WHERE pinned = 1"
        with self._connect() as conn:
            row = conn.execute(sql).fetchone()
        return int(row[0]) if row is not None else 0


def _cache_store_on_state(ctx: ToolContext | None, store: ScratchpadStore) -> None:
    if ctx is not None and ctx.state is not None:
        try:
            setattr(ctx.state, "scratchpad_store", store)
        except Exception:
            pass


def get_scratchpad_store(
    ctx: ToolContext | None = None,
    *,
    default_store: ScratchpadStore | None = None,
) -> ScratchpadStore:
    """Resolve the active ScratchpadStore without creating unnecessary disk files."""
    if ctx is not None and ctx.state is not None:
        existing = getattr(ctx.state, "scratchpad_store", None)
        if isinstance(existing, ScratchpadStore):
            return existing

    if default_store is not None:
        return default_store

    cfg_path: str | Path | None = None
    if ctx is not None:
        if isinstance(ctx.config, Mapping) and ctx.config.get("scratchpad_db_path"):
            cfg_path = str(ctx.config["scratchpad_db_path"]).strip()
        elif isinstance(ctx.global_config, Mapping):
            sp_cfg = ctx.global_config.get("scratchpad")
            if isinstance(sp_cfg, Mapping) and sp_cfg.get("db_path"):
                cfg_path = str(sp_cfg["db_path"]).strip()

    if cfg_path:
        store = ScratchpadStore(cfg_path)
        _cache_store_on_state(ctx, store)
        return store

    if ctx is not None and ctx.memory is not None and getattr(ctx.memory, "db_path", None) is not None:
        mem_db_raw = str(ctx.memory.db_path).strip()
        if mem_db_raw == ":memory:":
            mem_cached = getattr(ctx.memory, "_scratchpad_store", None)
            if isinstance(mem_cached, ScratchpadStore):
                _cache_store_on_state(ctx, mem_cached)
                return mem_cached
            store = ScratchpadStore(":memory:")
            try:
                setattr(ctx.memory, "_scratchpad_store", store)
            except Exception:
                pass
            _cache_store_on_state(ctx, store)
            return store
        db_file = Path(mem_db_raw).resolve().parent / "scratchpad.db"
        store = ScratchpadStore(db_file)
        _cache_store_on_state(ctx, store)
        return store

    default_path = Path(__file__).resolve().parents[2] / "data" / "scratchpad.db"
    store = ScratchpadStore(default_path)
    _cache_store_on_state(ctx, store)
    return store


async def _handle_scratchpad_add(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    default_store: ScratchpadStore | None = None,
) -> ToolResult:
    raw_content = args.get("content")
    if not isinstance(raw_content, str):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "content must be a non-empty string."}),
            summary="invalid content",
        )
    raw_title = args.get("title")
    if raw_title is not None and not isinstance(raw_title, str):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "title must be a string or null."}),
            summary="invalid title",
        )
    raw_pinned = args.get("pinned")
    if raw_pinned is None:
        pinned = False
    elif isinstance(raw_pinned, bool):
        pinned = raw_pinned
    else:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "pinned must be a boolean or null."}),
            summary="invalid pinned flag",
        )

    store = get_scratchpad_store(ctx, default_store=default_store)
    try:
        note = await asyncio.to_thread(
            store.add_note,
            raw_content,
            title=raw_title or "",
            tags=args.get("tags"),
            pinned=pinned,
        )
    except ValueError as exc:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
            summary=str(exc),
        )

    label = note.title or _clean_single_line(note.content, max_len=60)
    pin_tag = " [pinned]" if note.pinned else ""
    return ToolResult(
        ok=True,
        output=json.dumps({"ok": True, "note": note.to_dict()}, ensure_ascii=False),
        summary=f"saved note #{note.id}{pin_tag}: {label}",
    )


async def _handle_scratchpad_list(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    default_store: ScratchpadStore | None = None,
) -> ToolResult:
    raw_tag = args.get("tag")
    if raw_tag is not None and not isinstance(raw_tag, str):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "tag must be a string or null."}),
            summary="invalid tag filter",
        )
    raw_pinned_only = args.get("pinned_only")
    if raw_pinned_only is None:
        pinned_only = False
    elif isinstance(raw_pinned_only, bool):
        pinned_only = raw_pinned_only
    else:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "pinned_only must be a boolean or null."}),
            summary="invalid pinned_only filter",
        )
    raw_query = args.get("query")
    if raw_query is not None and not isinstance(raw_query, str):
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "query must be a string or null."}),
            summary="invalid query filter",
        )
    limit = _parse_bounded_int(
        args.get("limit"),
        default=DEFAULT_LIST_LIMIT,
        minimum=1,
        maximum=MAX_LIST_LIMIT,
    )

    store = get_scratchpad_store(ctx, default_store=default_store)
    notes = await asyncio.to_thread(
        store.list_notes,
        tag=raw_tag.strip() if isinstance(raw_tag, str) and raw_tag.strip() else None,
        pinned_only=pinned_only,
        query=raw_query.strip() if isinstance(raw_query, str) and raw_query.strip() else None,
        limit=limit,
    )
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "count": len(notes),
                "notes": [n.to_dict() for n in notes],
            },
            ensure_ascii=False,
        ),
        summary=f"listed {len(notes)} scratchpad note(s)",
    )


async def _handle_scratchpad_delete(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    default_store: ScratchpadStore | None = None,
) -> ToolResult:
    note_id = _parse_pos_int(args.get("id"))
    if note_id is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": "Invalid positive integer note id."}),
            summary="invalid id",
        )

    store = get_scratchpad_store(ctx, default_store=default_store)
    deleted = await asyncio.to_thread(store.delete_note, note_id)
    if deleted is None:
        return ToolResult(
            ok=False,
            output=json.dumps({"ok": False, "error": f"No scratchpad note found with id {note_id}."}),
            summary=f"note #{note_id} not found",
        )
    return ToolResult(
        ok=True,
        output=json.dumps(
            {
                "ok": True,
                "deleted_id": deleted.id,
                "note": deleted.to_dict(),
            },
            ensure_ascii=False,
        ),
        summary=f"deleted note #{deleted.id}",
    )


def register_scratchpad_tools(
    registry: ToolRegistry,
    *,
    store: ScratchpadStore | None = None,
    db_path: str | Path | None = None,
) -> ScratchpadStore | None:
    """Register Quick Scratchpad & Idea Vault tools on `registry`."""
    if store is None and db_path is not None:
        store = ScratchpadStore(db_path)

    async def _add_handler(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _handle_scratchpad_add(args, ctx, default_store=store)

    async def _list_handler(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _handle_scratchpad_list(args, ctx, default_store=store)

    async def _delete_handler(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return await _handle_scratchpad_delete(args, ctx, default_store=store)

    registry.register(
        ToolSpec(
            name="scratchpad_add",
            description=(
                "Capture a quick note, snippet, or pinned idea in Kiri's persistent SQLite "
                "Scratchpad & Idea Vault with optional title and tags."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Note or idea body text (must not be empty).",
                    },
                    "title": {
                        "type": ["string", "null"],
                        "description": "Optional short single-line title.",
                    },
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of tags (normalized lowercase, leading # stripped).",
                    },
                    "pinned": {
                        "type": ["boolean", "null"],
                        "description": "Pin this idea to keep it at the top when listing.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_add_handler,
            mutating=True,
            worker_allowed=False,
            source="scratchpad",
        )
    )
    registry.register(
        ToolSpec(
            name="scratchpad_list",
            description=(
                "List notes and ideas from Kiri's Scratchpad & Idea Vault (pinned first, newest first), "
                "optionally filtered by tag, pinned_only, or literal search query."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tag": {
                        "type": ["string", "null"],
                        "description": "Optional exact tag filter (leading # ignored).",
                    },
                    "pinned_only": {
                        "type": ["boolean", "null"],
                        "description": "When true, return only pinned notes.",
                    },
                    "query": {
                        "type": ["string", "null"],
                        "description": "Optional case-insensitive literal substring search across title, content, and tags.",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": f"Maximum notes to return (1..{MAX_LIST_LIMIT}, default {DEFAULT_LIST_LIMIT}).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_list_handler,
            mutating=False,
            worker_allowed=True,
            source="scratchpad",
        )
    )
    registry.register(
        ToolSpec(
            name="scratchpad_delete",
            description="Delete a note or idea from Kiri's Scratchpad & Idea Vault by numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {
                        "type": "integer",
                        "description": "Positive integer ID of the scratchpad note to delete.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_delete_handler,
            mutating=True,
            worker_allowed=False,
            source="scratchpad",
        )
    )
    return store
