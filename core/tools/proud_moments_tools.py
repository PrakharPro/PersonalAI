from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

VALID_PROUD_CATEGORIES: tuple[str, ...] = (
    "win",
    "milestone",
    "reflection",
    "breakthrough",
    "habit",
    "other",
)
VALID_LIST_CATEGORIES: tuple[str, ...] = ("all", *VALID_PROUD_CATEGORIES)
DEFAULT_PROUD_CATEGORY: str = "win"
MIN_IMPACT: int = 1
MAX_IMPACT: int = 5
DEFAULT_IMPACT: int = 3
MAX_TITLE_LEN: int = 200
MAX_REFLECTION_LEN: int = 1200
MAX_TAGS: int = 12
MAX_TAG_LEN: int = 40
DEFAULT_LIST_LIMIT: int = 20
MAX_LIST_LIMIT: int = 100
MAX_SQLITE_ID: int = 2_147_483_647

DEFAULT_DB_PATH: Path = Path(__file__).resolve().parent.parent.parent / "data" / "proud_moments.db"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


def _clean_text(value: Any, *, max_len: int) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(value or "")).split()).strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len].rstrip()
    return cleaned


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_achieved_at(raw: Any, *, default_now: datetime) -> str:
    if raw is None:
        return _format_utc_iso(default_now)
    if not isinstance(raw, str):
        raise ValueError("achieved_at must be an ISO-8601 date or timestamp string.")
    text = raw.strip()
    if not text:
        return _format_utc_iso(default_now)
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise ValueError(f"Invalid achieved_at date: {raw!r}") from exc
        return _format_utc_iso(dt)
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(f"Invalid achieved_at ISO-8601 value: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _format_utc_iso(dt)


def _normalize_tags(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValueError("tags must be a list of strings.")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("Each tag must be a string.")
        tag = _clean_text(item, max_len=MAX_TAG_LEN).lower()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
        if len(normalized) >= MAX_TAGS:
            break
    return tuple(normalized)


def _parse_strict_int(
    raw: Any,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    default: int | None = None,
) -> int | None:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer between {minimum} and {maximum}.")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and _INT_STR_RE.fullmatch(raw.strip()):
        val = int(raw.strip())
    else:
        raise ValueError(f"{field_name} must be an integer between {minimum} and {maximum}.")
    if val < minimum or val > maximum:
        raise ValueError(f"{field_name} must be between {minimum} and {maximum}.")
    return val


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class ProudMoment:
    """Immutable record representing a logged proud moment or milestone."""

    id: int
    title: str
    category: str
    reflection: str
    tags: tuple[str, ...]
    impact: int
    achieved_at: str
    created_at: str
    is_deleted: bool = False
    deleted_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "reflection": self.reflection,
            "tags": list(self.tags),
            "impact": self.impact,
            "achieved_at": self.achieved_at,
            "created_at": self.created_at,
        }


def _row_to_moment(row: sqlite3.Row) -> ProudMoment:
    raw_tags = row["tags"]
    parsed_tags: tuple[str, ...] = ()
    if isinstance(raw_tags, str) and raw_tags.strip():
        try:
            loaded = json.loads(raw_tags)
            if isinstance(loaded, list):
                parsed_tags = tuple(str(t) for t in loaded if isinstance(t, str) and t)
        except json.JSONDecodeError:
            parsed_tags = ()
    return ProudMoment(
        id=int(row["id"]),
        title=str(row["title"]),
        category=str(row["category"]),
        reflection=str(row["reflection"] or ""),
        tags=parsed_tags,
        impact=int(row["impact"]),
        achieved_at=str(row["achieved_at"]),
        created_at=str(row["created_at"]),
        is_deleted=bool(row["is_deleted"]),
        deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
    )


class ProudMomentsLedger:
    """Standalone lazy-initialized SQLite-backed ledger for proud moments and milestones."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        raw_path = str(db_path).strip()
        self._is_memory = raw_path == ":memory:"
        self.db_path: Path | str = ":memory:" if self._is_memory else Path(raw_path)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._initialized = False
        self._mem_conn: sqlite3.Connection | None = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._is_memory:
                if self._mem_conn is None:
                    conn = sqlite3.connect(":memory:", check_same_thread=False)
                    conn.row_factory = sqlite3.Row
                    self._mem_conn = conn
                conn = self._mem_conn
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                return

            assert isinstance(self.db_path, Path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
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
        with self._lock:
            if self._initialized:
                return
            with self._connect() as conn:
                if not self._is_memory:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS proud_moments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        category TEXT NOT NULL,
                        reflection TEXT NOT NULL DEFAULT '',
                        tags TEXT NOT NULL DEFAULT '[]',
                        impact INTEGER NOT NULL DEFAULT 3,
                        achieved_at TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        is_deleted INTEGER NOT NULL DEFAULT 0,
                        deleted_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_proud_moments_active_achieved
                    ON proud_moments (is_deleted, achieved_at DESC, id DESC)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_proud_moments_category
                    ON proud_moments (is_deleted, category)
                    """
                )
            self._initialized = True

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                try:
                    self._mem_conn.close()
                finally:
                    self._mem_conn = None
            self._initialized = False

    def __enter__(self) -> ProudMomentsLedger:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def add(
        self,
        *,
        title: str,
        category: str | None = None,
        reflection: str | None = None,
        tags: Sequence[str] | None = None,
        impact: int | None = None,
        achieved_at: str | None = None,
    ) -> ProudMoment:
        if not isinstance(title, str):
            raise ValueError("title must be a non-empty string.")
        clean_title = _clean_text(title, max_len=MAX_TITLE_LEN)
        if not clean_title:
            raise ValueError("title must not be empty.")

        if category is None or (isinstance(category, str) and not category.strip()):
            clean_cat = DEFAULT_PROUD_CATEGORY
        elif isinstance(category, str):
            clean_cat = category.strip().lower()
        else:
            raise ValueError(f"Invalid category: {category!r}")
        if clean_cat not in VALID_PROUD_CATEGORIES:
            raise ValueError(
                f"Invalid category {clean_cat!r}. Must be one of: {', '.join(VALID_PROUD_CATEGORIES)}."
            )

        if reflection is None:
            clean_reflection = ""
        elif isinstance(reflection, str):
            clean_reflection = _clean_text(reflection, max_len=MAX_REFLECTION_LEN)
        else:
            raise ValueError("reflection must be a string.")

        norm_tags = _normalize_tags(tags)
        norm_impact = _parse_strict_int(
            impact,
            field_name="impact",
            minimum=MIN_IMPACT,
            maximum=MAX_IMPACT,
            default=DEFAULT_IMPACT,
        )
        assert norm_impact is not None

        now_utc = self._now_fn().astimezone(timezone.utc)
        norm_achieved = _parse_achieved_at(achieved_at, default_now=now_utc)
        created_iso = _format_utc_iso(now_utc)

        self.initialize()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO proud_moments (
                    title, category, reflection, tags, impact, achieved_at, created_at, is_deleted, deleted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL)
                """,
                (
                    clean_title,
                    clean_cat,
                    clean_reflection,
                    json.dumps(list(norm_tags), ensure_ascii=False),
                    norm_impact,
                    norm_achieved,
                    created_iso,
                ),
            )
            new_id = int(cur.lastrowid)

        return ProudMoment(
            id=new_id,
            title=clean_title,
            category=clean_cat,
            reflection=clean_reflection,
            tags=norm_tags,
            impact=norm_impact,
            achieved_at=norm_achieved,
            created_at=created_iso,
            is_deleted=False,
            deleted_at=None,
        )

    def get(self, moment_id: int, *, include_deleted: bool = False) -> ProudMoment | None:
        norm_id = _parse_strict_int(
            moment_id,
            field_name="id",
            minimum=1,
            maximum=MAX_SQLITE_ID,
        )
        assert norm_id is not None
        self.initialize()
        sql = "SELECT * FROM proud_moments WHERE id = ?"
        if not include_deleted:
            sql += " AND is_deleted = 0"
        with self._connect() as conn:
            row = conn.execute(sql, (norm_id,)).fetchone()
        return _row_to_moment(row) if row is not None else None

    def list_moments(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        min_impact: int | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> tuple[list[ProudMoment], int]:
        cat_filter: str | None = None
        if category is not None:
            if not isinstance(category, str):
                raise ValueError(f"Invalid category: {category!r}")
            cat_str = category.strip().lower()
            if cat_str and cat_str != "all":
                if cat_str not in VALID_PROUD_CATEGORIES:
                    raise ValueError(
                        f"Invalid category {cat_str!r}. Must be one of: {', '.join(VALID_LIST_CATEGORIES)}."
                    )
                cat_filter = cat_str

        norm_min_impact = _parse_strict_int(
            min_impact,
            field_name="min_impact",
            minimum=MIN_IMPACT,
            maximum=MAX_IMPACT,
            default=None,
        )
        norm_limit = _parse_strict_int(
            limit,
            field_name="limit",
            minimum=1,
            maximum=MAX_LIST_LIMIT,
            default=DEFAULT_LIST_LIMIT,
        )
        assert norm_limit is not None

        tag_filter = ""
        if tag is not None:
            if not isinstance(tag, str):
                raise ValueError("tag must be a string.")
            tag_filter = _clean_text(tag, max_len=MAX_TAG_LEN).lower()

        query_filter = ""
        if query is not None:
            if not isinstance(query, str):
                raise ValueError("query must be a string.")
            query_filter = _clean_text(query, max_len=MAX_TITLE_LEN).lower()

        clauses = ["is_deleted = 0"]
        params: list[Any] = []
        if cat_filter is not None:
            clauses.append("category = ?")
            params.append(cat_filter)
        if norm_min_impact is not None:
            clauses.append("impact >= ?")
            params.append(norm_min_impact)
        if query_filter:
            pattern = f"%{_escape_like(query_filter)}%"
            clauses.append(
                "(LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(reflection) LIKE ? ESCAPE '\\' OR LOWER(tags) LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])

        sql = (
            "SELECT * FROM proud_moments WHERE "
            + " AND ".join(clauses)
            + " ORDER BY achieved_at DESC, id DESC"
        )

        self.initialize()
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()

        matched = [_row_to_moment(row) for row in rows]
        if tag_filter:
            matched = [m for m in matched if tag_filter in m.tags]
        return matched[:norm_limit], len(matched)

    def forget(self, moment_id: int) -> ProudMoment | None:
        norm_id = _parse_strict_int(
            moment_id,
            field_name="id",
            minimum=1,
            maximum=MAX_SQLITE_ID,
        )
        assert norm_id is not None
        deleted_iso = _format_utc_iso(self._now_fn().astimezone(timezone.utc))

        self.initialize()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM proud_moments WHERE id = ? AND is_deleted = 0",
                (norm_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE proud_moments SET is_deleted = 1, deleted_at = ? WHERE id = ? AND is_deleted = 0",
                (deleted_iso, norm_id),
            )
            updated = _row_to_moment(row)
        return ProudMoment(
            id=updated.id,
            title=updated.title,
            category=updated.category,
            reflection=updated.reflection,
            tags=updated.tags,
            impact=updated.impact,
            achieved_at=updated.achieved_at,
            created_at=updated.created_at,
            is_deleted=True,
            deleted_at=deleted_iso,
        )

    def count_active(self) -> int:
        self.initialize()
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM proud_moments WHERE is_deleted = 0").fetchone()
        return int(row["cnt"]) if row is not None else 0


def _extract_config_db_path(cfg: Any) -> str | None:
    if not isinstance(cfg, Mapping):
        return None
    section = cfg.get("proud_moments")
    if not isinstance(section, Mapping):
        return None
    raw = section.get("db_path")
    if isinstance(raw, Path):
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def get_proud_moments_ledger(
    ctx: ToolContext | None = None,
    *,
    explicit_ledger: ProudMomentsLedger | None = None,
    explicit_db_path: Path | str | None = None,
) -> ProudMomentsLedger:
    """Resolve the active ProudMomentsLedger following explicit > state > config > memory sibling > default."""
    if explicit_ledger is not None:
        return explicit_ledger
    if explicit_db_path is not None:
        return ProudMomentsLedger(explicit_db_path)
    if ctx is not None and ctx.state is not None:
        state_ledger = getattr(ctx.state, "proud_moments_ledger", None)
        if isinstance(state_ledger, ProudMomentsLedger):
            return state_ledger
    if ctx is not None:
        cfg_path = _extract_config_db_path(ctx.config) or _extract_config_db_path(ctx.global_config)
        if cfg_path is not None:
            return ProudMomentsLedger(cfg_path)
        if ctx.memory is not None:
            mem_path = getattr(ctx.memory, "db_path", None)
            if mem_path is not None:
                mem_str = str(mem_path).strip()
                if mem_str and mem_str != ":memory:":
                    return ProudMomentsLedger(Path(mem_str).resolve().parent / "proud_moments.db")
    return ProudMomentsLedger(DEFAULT_DB_PATH)


def _emit_proud_event(
    ctx: ToolContext,
    *,
    action: str,
    moment_id: int,
    category: str,
) -> None:
    if ctx.bus is None:
        return
    try:
        ctx.bus.emit_nowait(
            Event(
                topic="proud_moments.updated",
                payload={"action": action, "id": moment_id, "category": category},
                source="proud_moments",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        logger.debug("Failed emitting proud_moments.updated event", exc_info=True)


def register_proud_moments_tools(
    registry: ToolRegistry,
    *,
    db_path: Path | str | None = None,
    ledger: ProudMomentsLedger | None = None,
) -> None:
    """Register proud_add, proud_list, and proud_forget tools on the ToolRegistry."""

    async def _handle_proud_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        store = get_proud_moments_ledger(ctx, explicit_ledger=ledger, explicit_db_path=db_path)
        try:
            moment = await asyncio.to_thread(
                store.add,
                title=args.get("title"),  # type: ignore[arg-type]
                category=args.get("category"),
                reflection=args.get("reflection"),
                tags=args.get("tags"),
                impact=args.get("impact"),
                achieved_at=args.get("achieved_at"),
            )
        except ValueError as exc:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                summary=_clean_text(str(exc), max_len=120),
            )
        _emit_proud_event(ctx, action="add", moment_id=moment.id, category=moment.category)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "moment": moment.to_dict()}, ensure_ascii=False),
            summary=f"logged #{moment.id} [{moment.category}]: {moment.title[:60]}",
        )

    async def _handle_proud_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        store = get_proud_moments_ledger(ctx, explicit_ledger=ledger, explicit_db_path=db_path)
        raw_limit = args.get("limit")
        eff_limit = DEFAULT_LIST_LIMIT if raw_limit is None else raw_limit
        try:
            items, total = await asyncio.to_thread(
                store.list_moments,
                category=args.get("category"),
                tag=args.get("tag"),
                query=args.get("query"),
                min_impact=args.get("min_impact"),
                limit=eff_limit,  # type: ignore[arg-type]
            )
        except ValueError as exc:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                summary=_clean_text(str(exc), max_len=120),
            )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "count": len(items),
                    "total_matching": total,
                    "moments": [m.to_dict() for m in items],
                },
                ensure_ascii=False,
            ),
            summary=f"listed {len(items)} of {total} proud moment(s)",
        )

    async def _handle_proud_forget(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            entry_id = _parse_strict_int(
                args.get("id"),
                field_name="id",
                minimum=1,
                maximum=MAX_SQLITE_ID,
            )
        except ValueError as exc:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
                summary=_clean_text(str(exc), max_len=120),
            )
        if entry_id is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "id must be a positive integer."}),
                summary="missing id",
            )
        store = get_proud_moments_ledger(ctx, explicit_ledger=ledger, explicit_db_path=db_path)
        forgotten = await asyncio.to_thread(store.forget, entry_id)
        if forgotten is None:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"No active proud moment found with id {entry_id}."}),
                summary=f"proud moment #{entry_id} not found",
            )
        _emit_proud_event(ctx, action="forget", moment_id=forgotten.id, category=forgotten.category)
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "forgotten_id": forgotten.id,
                    "title": forgotten.title,
                    "category": forgotten.category,
                },
                ensure_ascii=False,
            ),
            summary=f"forgot proud moment #{forgotten.id}",
        )

    registry.register(
        ToolSpec(
            name="proud_add",
            description=(
                "Log a win, milestone, breakthrough, habit streak, or reflection in Kiri's persistent "
                "Proud Moments & Milestones SQLite ledger."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short headline for the win or milestone."},
                    "category": {
                        "type": ["string", "null"],
                        "enum": [*VALID_PROUD_CATEGORIES, None],
                        "description": "Entry category (defaults to 'win').",
                    },
                    "reflection": {
                        "type": ["string", "null"],
                        "description": "Optional note about what went well or why it mattered.",
                    },
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional short tags for filtering (up to 12).",
                    },
                    "impact": {
                        "type": ["integer", "null"],
                        "description": "Optional significance rating from 1 (small win) to 5 (major milestone); defaults to 3.",
                    },
                    "achieved_at": {
                        "type": ["string", "null"],
                        "description": "Optional ISO-8601 date (YYYY-MM-DD) or timestamp when achieved; defaults to current UTC time.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_proud_add,
            mutating=True,
            worker_allowed=False,
            source="proud_moments",
        )
    )
    registry.register(
        ToolSpec(
            name="proud_list",
            description=(
                "List or search active entries from Kiri's Proud Moments & Milestones ledger, "
                "with optional category, tag, keyword, minimum impact, and limit filters."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": ["string", "null"],
                        "enum": [*VALID_LIST_CATEGORIES, None],
                        "description": "Optional category filter ('all' or omitted for every category).",
                    },
                    "tag": {
                        "type": ["string", "null"],
                        "description": "Optional exact tag filter (case-insensitive).",
                    },
                    "query": {
                        "type": ["string", "null"],
                        "description": "Optional keyword search across title, reflection, and tags.",
                    },
                    "min_impact": {
                        "type": ["integer", "null"],
                        "description": "Optional minimum impact rating (1..5).",
                    },
                    "limit": {
                        "type": ["integer", "null"],
                        "description": "Maximum number of entries to return (1..100; defaults to 20).",
                    },
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_proud_list,
            mutating=False,
            worker_allowed=True,
            source="proud_moments",
        )
    )
    registry.register(
        ToolSpec(
            name="proud_forget",
            description="Soft-delete an entry from Kiri's Proud Moments & Milestones ledger by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Active proud moment ID to soft-delete."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_proud_forget,
            mutating=True,
            worker_allowed=False,
            source="proud_moments",
        )
    )
