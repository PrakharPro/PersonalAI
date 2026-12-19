from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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

DEFAULT_FLASHCARD_DB_FILENAME: str = "flashcards.db"
DEFAULT_DECK: str = "general"
MAX_DECK_CHARS: int = 80
MAX_FRONT_CHARS: int = 2000
MAX_BACK_CHARS: int = 4000
MAX_TAG_CHARS: int = 40
MAX_TAGS_PER_CARD: int = 12
DEFAULT_LIST_LIMIT: int = 25
MAX_LIST_LIMIT: int = 100

VALID_REVIEW_GRADES: tuple[str, ...] = ("again", "hard", "good", "easy")
DEFAULT_EASE_FACTOR: float = 2.5
MIN_EASE_FACTOR: float = 1.3
MAX_INTERVAL_DAYS: int = 36500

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


def _normalize_deck(raw: Any, *, allow_default: bool) -> str | None:
    if raw is None:
        return DEFAULT_DECK if allow_default else None
    if not isinstance(raw, str):
        raise ValueError("deck must be a string or null.")
    cleaned = _clean_single_line(raw, max_len=MAX_DECK_CHARS).lower()
    if not cleaned:
        return DEFAULT_DECK if allow_default else None
    return cleaned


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
        if len(normalized) >= MAX_TAGS_PER_CARD:
            break
    return tuple(normalized)


def _normalize_grade(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("grade must be one of: again, hard, good, easy.")
    cleaned = raw.strip().lower()
    if cleaned not in VALID_REVIEW_GRADES:
        raise ValueError("grade must be one of: again, hard, good, easy.")
    return cleaned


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
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_sm2_schedule(
    *,
    repetitions: int,
    interval_days: int,
    ease_factor: float,
    grade: str,
    now_utc: datetime,
) -> tuple[int, int, float, datetime, int]:
    """Compute the next lightweight SM-2 schedule for a flashcard review.

    Returns ``(new_repetitions, new_interval_days, new_ease_factor, next_due_dt, lapse_delta)``.
    """
    norm_grade = _normalize_grade(grade)
    ef = max(MIN_EASE_FACTOR, float(ease_factor))
    reps = max(0, int(repetitions))
    prev_interval = max(0, int(interval_days))

    if norm_grade == "again":
        new_reps = 0
        new_interval = 1
        new_ef = max(MIN_EASE_FACTOR, round(ef - 0.2, 4))
        lapse_delta = 1
    elif norm_grade == "hard":
        new_ef = max(MIN_EASE_FACTOR, round(ef - 0.15, 4))
        if reps == 0:
            new_reps = 1
            new_interval = 1
        elif reps == 1:
            new_reps = 2
            new_interval = 3
        else:
            new_reps = reps + 1
            new_interval = max(prev_interval + 1, int(round(prev_interval * 1.2)))
        lapse_delta = 0
    elif norm_grade == "good":
        new_ef = max(MIN_EASE_FACTOR, round(ef, 4))
        if reps == 0:
            new_reps = 1
            new_interval = 1
        elif reps == 1:
            new_reps = 2
            new_interval = 6
        else:
            new_reps = reps + 1
            new_interval = max(prev_interval + 1, int(round(prev_interval * ef)))
        lapse_delta = 0
    else:  # easy
        new_ef = max(MIN_EASE_FACTOR, round(ef + 0.15, 4))
        if reps == 0:
            new_reps = 1
            new_interval = 4
        elif reps == 1:
            new_reps = 2
            new_interval = 8
        else:
            new_reps = reps + 1
            new_interval = max(prev_interval + 1, int(round(prev_interval * new_ef * 1.3)))
        lapse_delta = 0

    new_interval = min(MAX_INTERVAL_DAYS, max(1, new_interval))
    if now_utc.tzinfo is None:
        base_dt = now_utc.replace(tzinfo=timezone.utc)
    else:
        base_dt = now_utc.astimezone(timezone.utc)
    next_due_dt = base_dt + timedelta(days=new_interval)
    return new_reps, new_interval, new_ef, next_due_dt, lapse_delta


@dataclass(frozen=True, slots=True)
class FlashcardRecord:
    """Immutable spaced-repetition flashcard entry persisted in SQLite."""

    id: int
    deck: str
    front: str
    back: str
    tags: tuple[str, ...]
    repetitions: int
    interval_days: int
    ease_factor: float
    lapses: int
    review_count: int
    due_at: str
    last_reviewed_at: str | None
    created_at: str
    updated_at: str
    is_deleted: bool = False
    deleted_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "deck": self.deck,
            "front": self.front,
            "back": self.back,
            "tags": list(self.tags),
            "repetitions": self.repetitions,
            "interval_days": self.interval_days,
            "ease_factor": self.ease_factor,
            "lapses": self.lapses,
            "review_count": self.review_count,
            "due_at": self.due_at,
            "last_reviewed_at": self.last_reviewed_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class FlashcardStore:
    """Standalone WAL SQLite store for Kiri's Spaced-Repetition Flashcard Deck."""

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
                CREATE TABLE IF NOT EXISTS flashcards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    deck TEXT NOT NULL DEFAULT 'general',
                    front TEXT NOT NULL,
                    back TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    repetitions INTEGER NOT NULL DEFAULT 0,
                    interval_days INTEGER NOT NULL DEFAULT 0,
                    ease_factor REAL NOT NULL DEFAULT 2.5,
                    lapses INTEGER NOT NULL DEFAULT 0,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    due_at TEXT NOT NULL,
                    last_reviewed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS flashcard_tags (
                    card_id INTEGER NOT NULL,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (card_id, tag),
                    FOREIGN KEY (card_id) REFERENCES flashcards(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_flashcards_active_due
                    ON flashcards (is_deleted, due_at ASC, id ASC);

                CREATE INDEX IF NOT EXISTS idx_flashcards_active_deck
                    ON flashcards (is_deleted, deck, id DESC);

                CREATE INDEX IF NOT EXISTS idx_flashcard_tags_tag
                    ON flashcard_tags (tag, card_id);
                """
            )

    def _row_to_record(self, row: sqlite3.Row) -> FlashcardRecord:
        try:
            raw_tags = json.loads(row["tags_json"] or "[]")
            tags = tuple(str(t) for t in raw_tags if isinstance(t, str) and t)
        except Exception:
            tags = ()
        return FlashcardRecord(
            id=int(row["id"]),
            deck=str(row["deck"] or DEFAULT_DECK),
            front=str(row["front"] or ""),
            back=str(row["back"] or ""),
            tags=tags,
            repetitions=int(row["repetitions"]),
            interval_days=int(row["interval_days"]),
            ease_factor=float(row["ease_factor"]),
            lapses=int(row["lapses"]),
            review_count=int(row["review_count"]),
            due_at=str(row["due_at"] or ""),
            last_reviewed_at=(
                str(row["last_reviewed_at"]) if row["last_reviewed_at"] is not None else None
            ),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
            is_deleted=bool(row["is_deleted"]),
            deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    def __enter__(self) -> FlashcardStore:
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
                logger.debug("Error closing FlashcardStore connection", exc_info=True)

    def add(
        self,
        *,
        front: str,
        back: str,
        deck: str | None = None,
        tags: Sequence[str] | None = None,
    ) -> FlashcardRecord:
        if not isinstance(front, str):
            raise ValueError("front must be a non-empty string.")
        cleaned_front = _clean_multiline(front, max_len=MAX_FRONT_CHARS)
        if not cleaned_front:
            raise ValueError("front must not be empty.")

        if not isinstance(back, str):
            raise ValueError("back must be a non-empty string.")
        cleaned_back = _clean_multiline(back, max_len=MAX_BACK_CHARS)
        if not cleaned_back:
            raise ValueError("back must not be empty.")

        norm_deck = _normalize_deck(deck, allow_default=True) or DEFAULT_DECK
        norm_tags = _normalize_tags(tags)

        now_iso = _format_utc_iso(self._now_utc())
        tags_json = json.dumps(list(norm_tags), ensure_ascii=False)

        with self._lock:
            if self._closed:
                raise RuntimeError("FlashcardStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO flashcards (
                        deck, front, back, tags_json,
                        repetitions, interval_days, ease_factor,
                        lapses, review_count, due_at, last_reviewed_at,
                        created_at, updated_at, is_deleted, deleted_at
                    )
                    VALUES (?, ?, ?, ?, 0, 0, ?, 0, 0, ?, NULL, ?, ?, 0, NULL)
                    """,
                    (
                        norm_deck,
                        cleaned_front,
                        cleaned_back,
                        tags_json,
                        DEFAULT_EASE_FACTOR,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
                card_id = int(cur.lastrowid)
                if norm_tags:
                    self._conn.executemany(
                        "INSERT INTO flashcard_tags (card_id, tag) VALUES (?, ?)",
                        [(card_id, tag) for tag in norm_tags],
                    )
        return FlashcardRecord(
            id=card_id,
            deck=norm_deck,
            front=cleaned_front,
            back=cleaned_back,
            tags=norm_tags,
            repetitions=0,
            interval_days=0,
            ease_factor=DEFAULT_EASE_FACTOR,
            lapses=0,
            review_count=0,
            due_at=now_iso,
            last_reviewed_at=None,
            created_at=now_iso,
            updated_at=now_iso,
            is_deleted=False,
            deleted_at=None,
        )

    def get(self, card_id: int, *, include_deleted: bool = False) -> FlashcardRecord | None:
        cid = _parse_positive_int(card_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("FlashcardStore is closed.")
            if include_deleted:
                row = self._conn.execute(
                    "SELECT * FROM flashcards WHERE id = ?",
                    (cid,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM flashcards WHERE id = ? AND is_deleted = 0",
                    (cid,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_cards(
        self,
        *,
        deck: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        include_deleted: bool = False,
    ) -> list[FlashcardRecord]:
        eff_limit = _parse_limit(limit)
        eff_deck = _normalize_deck(deck, allow_default=False)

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

        if not include_deleted:
            clauses.append("c.is_deleted = 0")
        if eff_deck is not None:
            clauses.append("c.deck = ?")
            params.append(eff_deck)
        if eff_tag is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM flashcard_tags ft WHERE ft.card_id = c.id AND ft.tag = ?)"
            )
            params.append(eff_tag)
        if eff_query is not None:
            like_pat = f"%{_escape_like(eff_query)}%"
            clauses.append(
                "("
                "LOWER(c.front) LIKE ? ESCAPE '\\' "
                "OR LOWER(c.back) LIKE ? ESCAPE '\\' "
                "OR LOWER(c.deck) LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM flashcard_tags ft2 WHERE ft2.card_id = c.id AND ft2.tag LIKE ? ESCAPE '\\')"
                ")"
            )
            params.extend([like_pat, like_pat, like_pat, like_pat])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT c.* FROM flashcards c {where_sql} "
            "ORDER BY c.created_at DESC, c.id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("FlashcardStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def due_cards(
        self,
        *,
        deck: str | None = None,
        tag: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> tuple[list[FlashcardRecord], int, str]:
        eff_limit = _parse_limit(limit)
        eff_deck = _normalize_deck(deck, allow_default=False)

        eff_tag: str | None = None
        if tag is not None:
            norm = _normalize_tag(tag)
            if norm:
                eff_tag = norm

        now_iso = _format_utc_iso(self._now_utc())
        clauses: list[str] = ["c.is_deleted = 0", "c.due_at <= ?"]
        params: list[Any] = [now_iso]

        if eff_deck is not None:
            clauses.append("c.deck = ?")
            params.append(eff_deck)
        if eff_tag is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM flashcard_tags ft WHERE ft.card_id = c.id AND ft.tag = ?)"
            )
            params.append(eff_tag)

        where_sql = f"WHERE {' AND '.join(clauses)}"
        count_sql = f"SELECT COUNT(*) AS cnt FROM flashcards c {where_sql}"
        list_sql = (
            f"SELECT c.* FROM flashcards c {where_sql} "
            "ORDER BY c.due_at ASC, c.id ASC LIMIT ?"
        )

        with self._lock:
            if self._closed:
                raise RuntimeError("FlashcardStore is closed.")
            count_row = self._conn.execute(count_sql, params).fetchone()
            total_due = int(count_row["cnt"]) if count_row is not None else 0
            rows = self._conn.execute(list_sql, [*params, eff_limit]).fetchall()
        return [self._row_to_record(row) for row in rows], total_due, now_iso

    def review(self, card_id: int, *, grade: str) -> FlashcardRecord | None:
        cid = _parse_positive_int(card_id, field_name="id")
        norm_grade = _normalize_grade(grade)
        now_dt = self._now_utc()
        now_iso = _format_utc_iso(now_dt)

        with self._lock:
            if self._closed:
                raise RuntimeError("FlashcardStore is closed.")
            row = self._conn.execute(
                "SELECT * FROM flashcards WHERE id = ? AND is_deleted = 0",
                (cid,),
            ).fetchone()
            if row is None:
                return None

            new_reps, new_interval, new_ef, next_due_dt, lapse_delta = compute_sm2_schedule(
                repetitions=int(row["repetitions"]),
                interval_days=int(row["interval_days"]),
                ease_factor=float(row["ease_factor"]),
                grade=norm_grade,
                now_utc=now_dt,
            )
            new_lapses = int(row["lapses"]) + lapse_delta
            new_review_count = int(row["review_count"]) + 1
            due_iso = _format_utc_iso(next_due_dt)

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE flashcards
                    SET repetitions = ?,
                        interval_days = ?,
                        ease_factor = ?,
                        lapses = ?,
                        review_count = ?,
                        due_at = ?,
                        last_reviewed_at = ?,
                        updated_at = ?
                    WHERE id = ? AND is_deleted = 0
                    """,
                    (
                        new_reps,
                        new_interval,
                        new_ef,
                        new_lapses,
                        new_review_count,
                        due_iso,
                        now_iso,
                        now_iso,
                        cid,
                    ),
                )
                updated_row = self._conn.execute(
                    "SELECT * FROM flashcards WHERE id = ?",
                    (cid,),
                ).fetchone()
        return self._row_to_record(updated_row) if updated_row is not None else None

    def delete(self, card_id: int) -> FlashcardRecord | None:
        cid = _parse_positive_int(card_id, field_name="id")
        now_iso = _format_utc_iso(self._now_utc())
        with self._lock:
            if self._closed:
                raise RuntimeError("FlashcardStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE flashcards
                    SET is_deleted = 1, deleted_at = ?, updated_at = ?
                    WHERE id = ? AND is_deleted = 0
                    """,
                    (now_iso, now_iso, cid),
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM flashcards WHERE id = ?",
                    (cid,),
                ).fetchone()
        return self._row_to_record(row) if row is not None else None


def _resolve_db_path(ctx: ToolContext) -> Path:
    for cfg_obj in (ctx.config, ctx.global_config):
        if isinstance(cfg_obj, Mapping):
            fc_cfg = cfg_obj.get("flashcard")
            if isinstance(fc_cfg, Mapping):
                raw_path = fc_cfg.get("db_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    return Path(raw_path.strip())

    mem = getattr(ctx, "memory", None)
    mem_db = getattr(mem, "db_path", None) if mem is not None else None
    if mem_db is not None and str(mem_db).strip() and str(mem_db).strip() != ":memory:":
        return Path(str(mem_db)).resolve().parent / DEFAULT_FLASHCARD_DB_FILENAME

    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_FLASHCARD_DB_FILENAME


def _acquire_store(
    ctx: ToolContext,
    bound_store: FlashcardStore | None,
    bound_db_path: str | Path | None,
) -> tuple[FlashcardStore, bool]:
    if bound_store is not None:
        return bound_store, False
    if bound_db_path is not None:
        return FlashcardStore(db_path=bound_db_path), True
    state = getattr(ctx, "state", None)
    if state is not None:
        existing = getattr(state, "flashcard_store", None)
        if isinstance(existing, FlashcardStore):
            return existing, False
    return FlashcardStore(db_path=_resolve_db_path(ctx)), True


def _err_result(message: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
        summary=summary or message[:120],
    )


def _emit_flashcard_event(
    ctx: ToolContext,
    *,
    action: str,
    card_id: int,
    deck: str,
    extra: Mapping[str, Any] | None = None,
) -> None:
    if ctx.bus is None:
        return
    payload: dict[str, Any] = {"action": action, "id": card_id, "deck": deck}
    if extra:
        payload.update(extra)
    try:
        ctx.bus.emit_nowait(
            Event(
                topic="flashcard.updated",
                payload=payload,
                source="flashcard",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        logger.debug("Failed emitting flashcard.updated event", exc_info=True)


def register_flashcard_tools(
    registry: ToolRegistry,
    *,
    store: FlashcardStore | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Register Kiri's Spaced-Repetition Flashcard Deck tools."""

    async def _handle_flashcard_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> FlashcardRecord:
            fc_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return fc_store.add(
                    front=args.get("front"),  # type: ignore[arg-type]
                    back=args.get("back"),  # type: ignore[arg-type]
                    deck=args.get("deck"),
                    tags=args.get("tags"),
                )
            finally:
                if should_close:
                    fc_store.close()

        try:
            rec = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid flashcard input")

        _emit_flashcard_event(ctx, action="add", card_id=rec.id, deck=rec.deck)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "card": rec.to_dict()}, ensure_ascii=False),
            summary=f"added flashcard #{rec.id} ({rec.deck})",
        )

    async def _handle_flashcard_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> list[FlashcardRecord]:
            fc_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return fc_store.list_cards(
                    deck=args.get("deck"),
                    tag=args.get("tag"),
                    query=args.get("query"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    fc_store.close()

        try:
            records = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid flashcard filter")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "cards": items}, ensure_ascii=False),
            summary=f"listed {len(items)} flashcard(s)",
        )

    async def _handle_flashcard_due(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[list[FlashcardRecord], int, str]:
            fc_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return fc_store.due_cards(
                    deck=args.get("deck"),
                    tag=args.get("tag"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    fc_store.close()

        try:
            records, total_due, as_of = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid flashcard filter")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "as_of": as_of,
                    "count": len(items),
                    "total_due": total_due,
                    "cards": items,
                },
                ensure_ascii=False,
            ),
            summary=f"{total_due} flashcard(s) due",
        )

    async def _handle_flashcard_review(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, str, FlashcardRecord | None]:
            cid = _parse_positive_int(args.get("id"), field_name="id")
            norm_grade = _normalize_grade(args.get("grade"))
            fc_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return cid, norm_grade, fc_store.review(cid, grade=norm_grade)
            finally:
                if should_close:
                    fc_store.close()

        try:
            cid, norm_grade, reviewed = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid flashcard review input")

        if reviewed is None:
            return _err_result(
                f"No active flashcard found with id {cid}.",
                summary=f"flashcard #{cid} not found",
            )
        _emit_flashcard_event(
            ctx,
            action="review",
            card_id=reviewed.id,
            deck=reviewed.deck,
            extra={
                "grade": norm_grade,
                "interval_days": reviewed.interval_days,
                "ease_factor": reviewed.ease_factor,
                "due_at": reviewed.due_at,
            },
        )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "grade": norm_grade, "card": reviewed.to_dict()},
                ensure_ascii=False,
            ),
            summary=(
                f"reviewed flashcard #{reviewed.id} ({norm_grade}) -> "
                f"{reviewed.interval_days}d"
            ),
        )

    async def _handle_flashcard_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, FlashcardRecord | None]:
            cid = _parse_positive_int(args.get("id"), field_name="id")
            fc_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return cid, fc_store.delete(cid)
            finally:
                if should_close:
                    fc_store.close()

        try:
            cid, deleted = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid flashcard id")

        if deleted is None:
            return _err_result(
                f"No active flashcard found with id {cid}.",
                summary=f"flashcard #{cid} not found",
            )
        _emit_flashcard_event(ctx, action="delete", card_id=deleted.id, deck=deleted.deck)
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "deleted_id": deleted.id,
                    "deck": deleted.deck,
                    "deleted_at": deleted.deleted_at,
                },
                ensure_ascii=False,
            ),
            summary=f"deleted flashcard #{deleted.id}",
        )

    registry.register(
        ToolSpec(
            name="flashcard_add",
            description="Add a new spaced-repetition flashcard with front prompt, back answer, optional deck, and optional tags.",
            parameters={
                "type": "object",
                "properties": {
                    "front": {"type": "string", "description": "Question or prompt shown on the front of the card."},
                    "back": {"type": "string", "description": "Answer or explanation shown on the back of the card."},
                    "deck": {"type": ["string", "null"], "description": f"Optional deck name (defaults to '{DEFAULT_DECK}')."},
                    "tags": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Optional list of tags for organizing and filtering flashcards.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_flashcard_add,
            mutating=True,
            worker_allowed=False,
            source="flashcard",
        )
    )
    registry.register(
        ToolSpec(
            name="flashcard_list",
            description="List active flashcards with optional deck, tag, and literal text search filters.",
            parameters={
                "type": "object",
                "properties": {
                    "deck": {"type": ["string", "null"], "description": "Exact case-insensitive deck filter."},
                    "tag": {"type": ["string", "null"], "description": "Exact case-insensitive tag filter."},
                    "query": {"type": ["string", "null"], "description": "Case-insensitive literal search across front, back, deck, and tags."},
                    "limit": {"type": ["integer", "null"], "description": f"Maximum cards to return (1..{MAX_LIST_LIMIT})."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_flashcard_list,
            mutating=False,
            worker_allowed=True,
            source="flashcard",
        )
    )
    registry.register(
        ToolSpec(
            name="flashcard_due",
            description="List active flashcards currently due for spaced-repetition review, ordered oldest-due first.",
            parameters={
                "type": "object",
                "properties": {
                    "deck": {"type": ["string", "null"], "description": "Exact case-insensitive deck filter."},
                    "tag": {"type": ["string", "null"], "description": "Exact case-insensitive tag filter."},
                    "limit": {"type": ["integer", "null"], "description": f"Maximum due cards to return (1..{MAX_LIST_LIMIT})."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_flashcard_due,
            mutating=False,
            worker_allowed=True,
            source="flashcard",
        )
    )
    registry.register(
        ToolSpec(
            name="flashcard_review",
            description="Record a spaced-repetition review grade (again, hard, good, easy) for a flashcard using lightweight SM-2 scheduling.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the active flashcard to review."},
                    "grade": {
                        "type": "string",
                        "enum": list(VALID_REVIEW_GRADES),
                        "description": "Recall grade: again (forgot), hard, good, or easy.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_flashcard_review,
            mutating=True,
            worker_allowed=False,
            source="flashcard",
        )
    )
    registry.register(
        ToolSpec(
            name="flashcard_delete",
            description="Soft-delete an active flashcard by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the flashcard to soft-delete."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_flashcard_delete,
            mutating=True,
            worker_allowed=False,
            source="flashcard",
        )
    )
