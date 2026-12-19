from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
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

DEFAULT_EXPENSE_DB_FILENAME: str = "expenses.db"
OVERALL_BUDGET_KEY: str = "__overall__"
MAX_CATEGORY_CHARS: int = 48
MAX_NOTE_CHARS: int = 500
MAX_AMOUNT_CENTS: int = 100_000_000_000
MAX_AMOUNT_DECIMAL: Decimal = Decimal("1000000000.00")
DEFAULT_LIST_LIMIT: int = 25
MAX_LIST_LIMIT: int = 100

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")
_CENT_QUANT = Decimal("0.01")
_HUNDRED = Decimal(100)


def _clean_single_line(raw: str, *, max_len: int) -> str:
    cleaned = " ".join(_CTRL_ALL_RE.sub(" ", raw).split())
    return cleaned[:max_len].strip()


def _clean_note(raw: str, *, max_len: int = MAX_NOTE_CHARS) -> str:
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_KEEP_NEWLINE_RE.sub("", normalized).strip()
    return cleaned[:max_len].strip()


def _normalize_category(
    raw: Any,
    *,
    field_name: str = "category",
    disallow_overall: bool = False,
) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a non-empty string.")
    cleaned = _clean_single_line(raw, max_len=MAX_CATEGORY_CHARS).lower()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty.")
    if cleaned == OVERALL_BUDGET_KEY:
        raise ValueError(f"{field_name} cannot be the reserved value {OVERALL_BUDGET_KEY!r}.")
    if disallow_overall and cleaned == "overall":
        raise ValueError(f"{field_name} cannot be 'overall' for individual expenses.")
    return cleaned


def _parse_amount_cents(raw: Any, *, field_name: str = "amount") -> int:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a positive finite number with at most 2 decimal places.")
    if isinstance(raw, int):
        dec = Decimal(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            raise ValueError(f"{field_name} must be a finite number.")
        dec = Decimal(str(raw))
    elif isinstance(raw, Decimal):
        if not raw.is_finite():
            raise ValueError(f"{field_name} must be a finite number.")
        dec = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or "_" in text:
            raise ValueError(f"{field_name} must be a positive finite decimal number.")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid {field_name}: {raw!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"{field_name} must be a finite number.")
    else:
        raise ValueError(f"{field_name} must be a positive finite number with at most 2 decimal places.")

    if dec <= 0:
        raise ValueError(f"{field_name} must be greater than 0.")
    if dec > MAX_AMOUNT_DECIMAL:
        raise ValueError(f"{field_name} exceeds maximum allowed value ({MAX_AMOUNT_DECIMAL}).")

    exp = dec.as_tuple().exponent
    if isinstance(exp, int) and exp < -2:
        raise ValueError(f"{field_name} must have at most 2 decimal places.")

    scaled = dec * _HUNDRED
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{field_name} must have at most 2 decimal places.")

    cents = int(scaled.to_integral_exact())
    if cents <= 0 or cents > MAX_AMOUNT_CENTS:
        raise ValueError(f"{field_name} must be between 0.01 and {MAX_AMOUNT_DECIMAL}.")
    return cents


def _cents_to_decimal(cents: int) -> Decimal:
    return (Decimal(cents) / _HUNDRED).quantize(_CENT_QUANT)


def _cents_to_str(cents: int) -> str:
    return f"{_cents_to_decimal(cents):.2f}"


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


def _validate_iso_month(raw: Any, *, field_name: str = "month") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be an ISO month string (YYYY-MM).")
    text = raw.strip()
    if not _ISO_MONTH_RE.fullmatch(text):
        raise ValueError(f"Invalid {field_name} format (expected YYYY-MM): {raw!r}")
    try:
        datetime.strptime(text, "%Y-%m")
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
class ExpenseRecord:
    """Immutable expense entry persisted in SQLite."""

    id: int
    amount_cents: int
    category: str
    note: str
    date: str
    created_at: str
    is_deleted: bool = False
    deleted_at: str | None = None

    @property
    def amount(self) -> Decimal:
        return _cents_to_decimal(self.amount_cents)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "amount": _cents_to_str(self.amount_cents),
            "amount_cents": self.amount_cents,
            "category": self.category,
            "note": self.note,
            "date": self.date,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class BudgetRecord:
    """Immutable monthly budget limit persisted in SQLite."""

    category: str | None
    monthly_limit_cents: int
    updated_at: str

    @property
    def scope(self) -> str:
        return "overall" if self.category is None else "category"

    @property
    def monthly_limit(self) -> Decimal:
        return _cents_to_decimal(self.monthly_limit_cents)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "category": self.category,
            "monthly_limit": _cents_to_str(self.monthly_limit_cents),
            "monthly_limit_cents": self.monthly_limit_cents,
            "updated_at": self.updated_at,
        }


def _build_budget_status_entry(budget: BudgetRecord, spent_cents: int) -> dict[str, Any]:
    limit_cents = budget.monthly_limit_cents
    remaining_cents = limit_cents - spent_cents
    util_pct = float(
        (Decimal(spent_cents) * _HUNDRED / Decimal(limit_cents)).quantize(
            _CENT_QUANT,
            rounding=ROUND_HALF_UP,
        )
    )
    if spent_cents > limit_cents:
        status = "over"
    elif spent_cents == limit_cents:
        status = "at_limit"
    else:
        status = "under"
    return {
        "scope": budget.scope,
        "category": budget.category,
        "monthly_limit": _cents_to_str(limit_cents),
        "monthly_limit_cents": limit_cents,
        "spent": _cents_to_str(spent_cents),
        "spent_cents": spent_cents,
        "remaining": _cents_to_str(remaining_cents),
        "remaining_cents": remaining_cents,
        "utilization_pct": util_pct,
        "status": status,
        "over_budget": spent_cents > limit_cents,
    }


class ExpenseStore:
    """Standalone WAL SQLite store for Kiri's Personal Expense and Budget Tracker."""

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
                CREATE TABLE IF NOT EXISTS expenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                    category TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    expense_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS budgets (
                    category TEXT PRIMARY KEY,
                    monthly_limit_cents INTEGER NOT NULL CHECK (monthly_limit_cents > 0),
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_expenses_active_date
                    ON expenses (is_deleted, expense_date DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_expenses_active_cat_date
                    ON expenses (is_deleted, category, expense_date DESC);
                """
            )

    def _row_to_expense(self, row: sqlite3.Row) -> ExpenseRecord:
        return ExpenseRecord(
            id=int(row["id"]),
            amount_cents=int(row["amount_cents"]),
            category=str(row["category"] or ""),
            note=str(row["note"] or ""),
            date=str(row["expense_date"] or ""),
            created_at=str(row["created_at"] or ""),
            is_deleted=bool(row["is_deleted"]),
            deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    def _row_to_budget(self, row: sqlite3.Row) -> BudgetRecord:
        raw_cat = str(row["category"] or "")
        return BudgetRecord(
            category=None if raw_cat == OVERALL_BUDGET_KEY else raw_cat,
            monthly_limit_cents=int(row["monthly_limit_cents"]),
            updated_at=str(row["updated_at"] or ""),
        )

    def __enter__(self) -> ExpenseStore:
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
                logger.debug("Error closing ExpenseStore connection", exc_info=True)

    def add(
        self,
        *,
        amount: Any,
        category: str,
        note: str | None = None,
        date: str | None = None,
    ) -> ExpenseRecord:
        amount_cents = _parse_amount_cents(amount, field_name="amount")
        norm_category = _normalize_category(category, field_name="category", disallow_overall=True)

        if note is None:
            cleaned_note = ""
        elif isinstance(note, str):
            cleaned_note = _clean_note(note)
        else:
            raise ValueError("note must be a string or null.")

        now_dt = self._now_utc()
        if date is None or (isinstance(date, str) and not date.strip()):
            expense_date = now_dt.strftime("%Y-%m-%d")
        else:
            expense_date = _validate_iso_date(date, field_name="date")
        created_at = _format_utc_iso(now_dt)

        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO expenses (amount_cents, category, note, expense_date, created_at, is_deleted, deleted_at)
                    VALUES (?, ?, ?, ?, ?, 0, NULL)
                    """,
                    (amount_cents, norm_category, cleaned_note, expense_date, created_at),
                )
                expense_id = int(cur.lastrowid)
        return ExpenseRecord(
            id=expense_id,
            amount_cents=amount_cents,
            category=norm_category,
            note=cleaned_note,
            date=expense_date,
            created_at=created_at,
            is_deleted=False,
            deleted_at=None,
        )

    def get(self, expense_id: int, *, include_deleted: bool = False) -> ExpenseRecord | None:
        eid = _parse_positive_int(expense_id, field_name="id")
        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            if include_deleted:
                row = self._conn.execute(
                    "SELECT * FROM expenses WHERE id = ?",
                    (eid,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM expenses WHERE id = ? AND is_deleted = 0",
                    (eid,),
                ).fetchone()
        return self._row_to_expense(row) if row is not None else None

    def list_expenses(
        self,
        *,
        category: str | None = None,
        month: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        include_deleted: bool = False,
    ) -> list[ExpenseRecord]:
        eff_limit = _parse_limit(limit)

        eff_category: str | None = None
        if category is not None:
            if not isinstance(category, str):
                raise ValueError("category must be a string or null.")
            if category.strip():
                eff_category = _normalize_category(category, field_name="category", disallow_overall=True)

        eff_month: str | None = None
        if month is not None:
            if not isinstance(month, str):
                raise ValueError("month must be an ISO month string (YYYY-MM).")
            if month.strip():
                eff_month = _validate_iso_month(month, field_name="month")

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
            clauses.append("is_deleted = 0")
        if eff_category is not None:
            clauses.append("category = ?")
            params.append(eff_category)
        if eff_month is not None:
            clauses.append("substr(expense_date, 1, 7) = ?")
            params.append(eff_month)
        if eff_from is not None:
            clauses.append("expense_date >= ?")
            params.append(eff_from)
        if eff_to is not None:
            clauses.append("expense_date <= ?")
            params.append(eff_to)
        if eff_query is not None:
            like_pat = f"%{_escape_like(eff_query)}%"
            clauses.append(
                "(LOWER(category) LIKE ? ESCAPE '\\' OR LOWER(note) LIKE ? ESCAPE '\\')"
            )
            params.extend([like_pat, like_pat])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM expenses {where_sql} "
            "ORDER BY expense_date DESC, id DESC LIMIT ?"
        )
        params.append(eff_limit)

        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_expense(row) for row in rows]

    def delete(self, expense_id: int) -> ExpenseRecord | None:
        eid = _parse_positive_int(expense_id, field_name="id")
        deleted_at = _format_utc_iso(self._now_utc())
        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE expenses SET is_deleted = 1, deleted_at = ? WHERE id = ? AND is_deleted = 0",
                    (deleted_at, eid),
                )
                if cur.rowcount == 0:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM expenses WHERE id = ?",
                    (eid,),
                ).fetchone()
        return self._row_to_expense(row) if row is not None else None

    def set_budget(
        self,
        *,
        monthly_limit: Any,
        category: str | None = None,
    ) -> BudgetRecord:
        limit_cents = _parse_amount_cents(monthly_limit, field_name="monthly_limit")

        if category is None:
            storage_key = OVERALL_BUDGET_KEY
            out_category: str | None = None
        else:
            if not isinstance(category, str):
                raise ValueError("category must be a string or null.")
            cleaned = _clean_single_line(category, max_len=MAX_CATEGORY_CHARS).lower()
            if not cleaned or cleaned == "overall":
                storage_key = OVERALL_BUDGET_KEY
                out_category = None
            elif cleaned == OVERALL_BUDGET_KEY:
                raise ValueError(f"category cannot be the reserved value {OVERALL_BUDGET_KEY!r}.")
            else:
                storage_key = cleaned
                out_category = cleaned

        updated_at = _format_utc_iso(self._now_utc())
        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO budgets (category, monthly_limit_cents, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        monthly_limit_cents = excluded.monthly_limit_cents,
                        updated_at = excluded.updated_at
                    """,
                    (storage_key, limit_cents, updated_at),
                )
        return BudgetRecord(
            category=out_category,
            monthly_limit_cents=limit_cents,
            updated_at=updated_at,
        )

    def list_budgets(self) -> list[BudgetRecord]:
        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            rows = self._conn.execute(
                "SELECT category, monthly_limit_cents, updated_at FROM budgets"
            ).fetchall()
        records = [self._row_to_budget(row) for row in rows]
        records.sort(key=lambda b: (0 if b.category is None else 1, b.category or ""))
        return records

    def summary(
        self,
        *,
        month: str | None = None,
        category: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        eff_month: str | None = None
        if month is not None:
            if not isinstance(month, str):
                raise ValueError("month must be an ISO month string (YYYY-MM).")
            if month.strip():
                eff_month = _validate_iso_month(month, field_name="month")

        eff_category: str | None = None
        if category is not None:
            if not isinstance(category, str):
                raise ValueError("category must be a string or null.")
            if category.strip():
                eff_category = _normalize_category(category, field_name="category", disallow_overall=True)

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

        clauses = ["is_deleted = 0"]
        params: list[Any] = []
        if eff_category is not None:
            clauses.append("category = ?")
            params.append(eff_category)
        if eff_month is not None:
            clauses.append("substr(expense_date, 1, 7) = ?")
            params.append(eff_month)
        if eff_from is not None:
            clauses.append("expense_date >= ?")
            params.append(eff_from)
        if eff_to is not None:
            clauses.append("expense_date <= ?")
            params.append(eff_to)
        where_sql = f"WHERE {' AND '.join(clauses)}"

        if eff_month is not None:
            budget_month = eff_month
        elif eff_to is not None:
            budget_month = eff_to[:7]
        elif eff_from is not None:
            budget_month = eff_from[:7]
        else:
            budget_month = self._now_utc().strftime("%Y-%m")

        with self._lock:
            if self._closed:
                raise RuntimeError("ExpenseStore is closed.")
            totals_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS total_cents FROM expenses {where_sql}",
                params,
            ).fetchone()
            cat_rows = self._conn.execute(
                f"""
                SELECT category, COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS total_cents
                FROM expenses {where_sql}
                GROUP BY category
                ORDER BY total_cents DESC, category ASC
                """,
                params,
            ).fetchall()
            month_rows = self._conn.execute(
                f"""
                SELECT substr(expense_date, 1, 7) AS month, COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS total_cents
                FROM expenses {where_sql}
                GROUP BY month
                ORDER BY month DESC
                """,
                params,
            ).fetchall()
            budget_rows = self._conn.execute(
                "SELECT category, monthly_limit_cents, updated_at FROM budgets"
            ).fetchall()
            bm_cat_rows = self._conn.execute(
                """
                SELECT category, COALESCE(SUM(amount_cents), 0) AS total_cents
                FROM expenses
                WHERE is_deleted = 0 AND substr(expense_date, 1, 7) = ?
                GROUP BY category
                """,
                (budget_month,),
            ).fetchall()

        total_count = int(totals_row["cnt"]) if totals_row is not None else 0
        total_cents = int(totals_row["total_cents"]) if totals_row is not None else 0

        by_category = [
            {
                "category": str(r["category"]),
                "count": int(r["cnt"]),
                "total": _cents_to_str(int(r["total_cents"])),
                "total_cents": int(r["total_cents"]),
            }
            for r in cat_rows
        ]
        by_month = [
            {
                "month": str(r["month"]),
                "count": int(r["cnt"]),
                "total": _cents_to_str(int(r["total_cents"])),
                "total_cents": int(r["total_cents"]),
            }
            for r in month_rows
        ]

        bm_spent_by_cat: dict[str, int] = {
            str(r["category"]): int(r["total_cents"]) for r in bm_cat_rows
        }
        bm_total_cents = sum(bm_spent_by_cat.values())

        overall_budget: BudgetRecord | None = None
        cat_budgets: list[BudgetRecord] = []
        for brow in budget_rows:
            rec = self._row_to_budget(brow)
            if rec.category is None:
                overall_budget = rec
            else:
                cat_budgets.append(rec)
        cat_budgets.sort(key=lambda b: b.category or "")

        overall_status: dict[str, Any] | None = None
        if overall_budget is not None:
            overall_status = _build_budget_status_entry(overall_budget, bm_total_cents)

        category_statuses: list[dict[str, Any]] = []
        for cb in cat_budgets:
            if eff_category is not None and cb.category != eff_category:
                continue
            assert cb.category is not None
            spent = bm_spent_by_cat.get(cb.category, 0)
            category_statuses.append(_build_budget_status_entry(cb, spent))

        any_over = bool(
            (overall_status is not None and overall_status["over_budget"])
            or any(entry["over_budget"] for entry in category_statuses)
        )

        return {
            "count": total_count,
            "total": _cents_to_str(total_cents),
            "total_cents": total_cents,
            "filters": {
                "month": eff_month,
                "category": eff_category,
                "date_from": eff_from,
                "date_to": eff_to,
            },
            "by_category": by_category,
            "by_month": by_month,
            "budget_month": budget_month,
            "budget_status": {
                "overall": overall_status,
                "by_category": category_statuses,
                "any_over_budget": any_over,
            },
        }


def _resolve_db_path(ctx: ToolContext) -> Path:
    for cfg_obj in (ctx.config, ctx.global_config):
        if isinstance(cfg_obj, Mapping):
            exp_cfg = cfg_obj.get("expense")
            if isinstance(exp_cfg, Mapping):
                raw_path = exp_cfg.get("db_path")
                if isinstance(raw_path, str) and raw_path.strip():
                    return Path(raw_path.strip())

    mem = getattr(ctx, "memory", None)
    mem_db = getattr(mem, "db_path", None) if mem is not None else None
    if mem_db is not None and str(mem_db).strip() and str(mem_db).strip() != ":memory:":
        return Path(str(mem_db)).resolve().parent / DEFAULT_EXPENSE_DB_FILENAME

    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_EXPENSE_DB_FILENAME


def _acquire_store(
    ctx: ToolContext,
    bound_store: ExpenseStore | None,
    bound_db_path: str | Path | None,
) -> tuple[ExpenseStore, bool]:
    if bound_store is not None:
        return bound_store, False
    if bound_db_path is not None:
        return ExpenseStore(db_path=bound_db_path), True
    state = getattr(ctx, "state", None)
    if state is not None:
        existing = getattr(state, "expense_store", None)
        if isinstance(existing, ExpenseStore):
            return existing, False
    return ExpenseStore(db_path=_resolve_db_path(ctx)), True


def _emit_expense_event(ctx: ToolContext, *, topic: str, payload: dict[str, Any]) -> None:
    if ctx.bus is None:
        return
    try:
        ctx.bus.emit_nowait(
            Event(
                topic=topic,
                payload=payload,
                source="expense",
                priority=Priority.NORMAL,
            )
        )
    except Exception:
        logger.debug("Failed emitting %s event", topic, exc_info=True)


def _err_result(message: str, *, summary: str | None = None) -> ToolResult:
    return ToolResult(
        ok=False,
        output=json.dumps({"ok": False, "error": message}, ensure_ascii=False),
        summary=summary or message[:120],
    )


def register_expense_tools(
    registry: ToolRegistry,
    *,
    store: ExpenseStore | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Register Kiri's Personal Expense and Budget Tracker tools."""

    async def _handle_expense_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> ExpenseRecord:
            exp_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return exp_store.add(
                    amount=args.get("amount"),
                    category=args.get("category"),  # type: ignore[arg-type]
                    note=args.get("note"),
                    date=args.get("date"),
                )
            finally:
                if should_close:
                    exp_store.close()

        try:
            rec = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid expense input")

        _emit_expense_event(
            ctx,
            topic="expense.added",
            payload={
                "id": rec.id,
                "amount": _cents_to_str(rec.amount_cents),
                "amount_cents": rec.amount_cents,
                "category": rec.category,
                "date": rec.date,
            },
        )
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "expense": rec.to_dict()}, ensure_ascii=False),
            summary=f"added expense #{rec.id} ({_cents_to_str(rec.amount_cents)} {rec.category})",
        )

    async def _handle_expense_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> list[ExpenseRecord]:
            exp_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return exp_store.list_expenses(
                    category=args.get("category"),
                    month=args.get("month"),
                    date_from=args.get("date_from"),
                    date_to=args.get("date_to"),
                    query=args.get("query"),
                    limit=args.get("limit"),  # type: ignore[arg-type]
                )
            finally:
                if should_close:
                    exp_store.close()

        try:
            records = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid expense filter")

        items = [r.to_dict() for r in records]
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "expenses": items}, ensure_ascii=False),
            summary=f"listed {len(items)} expense(s)",
        )

    async def _handle_expense_summary(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> dict[str, Any]:
            exp_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return exp_store.summary(
                    month=args.get("month"),
                    category=args.get("category"),
                    date_from=args.get("date_from"),
                    date_to=args.get("date_to"),
                )
            finally:
                if should_close:
                    exp_store.close()

        try:
            summary_data = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid expense summary filter")

        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "summary": summary_data}, ensure_ascii=False),
            summary=f"summary: {summary_data['total']} across {summary_data['count']} expense(s)",
        )

    async def _handle_budget_set(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> BudgetRecord:
            exp_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return exp_store.set_budget(
                    monthly_limit=args.get("monthly_limit"),
                    category=args.get("category"),
                )
            finally:
                if should_close:
                    exp_store.close()

        try:
            budget = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid budget input")

        _emit_expense_event(
            ctx,
            topic="expense.budget_set",
            payload={
                "scope": budget.scope,
                "category": budget.category,
                "monthly_limit": _cents_to_str(budget.monthly_limit_cents),
                "monthly_limit_cents": budget.monthly_limit_cents,
            },
        )
        label = "overall" if budget.category is None else budget.category
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "budget": budget.to_dict()}, ensure_ascii=False),
            summary=f"set {label} monthly budget to {_cents_to_str(budget.monthly_limit_cents)}",
        )

    async def _handle_expense_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def _run() -> tuple[int, ExpenseRecord | None]:
            eid = _parse_positive_int(args.get("id"), field_name="id")
            exp_store, should_close = _acquire_store(ctx, store, db_path)
            try:
                return eid, exp_store.delete(eid)
            finally:
                if should_close:
                    exp_store.close()

        try:
            eid, deleted = await asyncio.to_thread(_run)
        except ValueError as exc:
            return _err_result(str(exc), summary="invalid expense id")

        if deleted is None:
            return _err_result(
                f"No active expense found with id {eid}.",
                summary=f"expense #{eid} not found",
            )

        _emit_expense_event(
            ctx,
            topic="expense.deleted",
            payload={
                "id": deleted.id,
                "category": deleted.category,
                "amount": _cents_to_str(deleted.amount_cents),
                "amount_cents": deleted.amount_cents,
                "deleted_at": deleted.deleted_at,
            },
        )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {
                    "ok": True,
                    "deleted_id": deleted.id,
                    "deleted_at": deleted.deleted_at,
                },
                ensure_ascii=False,
            ),
            summary=f"deleted expense #{deleted.id}",
        )

    registry.register(
        ToolSpec(
            name="expense_add",
            description="Record an expense with a positive finite amount (up to 2 decimal places), category, optional note, and ISO date (YYYY-MM-DD).",
            parameters={
                "type": "object",
                "properties": {
                    "amount": {
                        "type": ["number", "string"],
                        "description": "Positive finite amount with at most 2 decimal places (e.g., 12.50 or '12.50').",
                    },
                    "category": {
                        "type": "string",
                        "description": "Expense category (normalized to lowercase, e.g., 'food', 'transport').",
                    },
                    "note": {
                        "type": ["string", "null"],
                        "description": "Optional note describing the expense.",
                    },
                    "date": {
                        "type": ["string", "null"],
                        "description": "Optional ISO date (YYYY-MM-DD). Defaults to today's UTC date.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_expense_add,
            mutating=True,
            worker_allowed=False,
            source="expense",
        )
    )
    registry.register(
        ToolSpec(
            name="expense_list",
            description="List recorded expenses with optional category, month, date range, and text search filters.",
            parameters={
                "type": "object",
                "properties": {
                    "category": {"type": ["string", "null"], "description": "Exact case-insensitive category filter."},
                    "month": {"type": ["string", "null"], "description": "Optional ISO month filter (YYYY-MM)."},
                    "date_from": {"type": ["string", "null"], "description": "Inclusive start date (YYYY-MM-DD)."},
                    "date_to": {"type": ["string", "null"], "description": "Inclusive end date (YYYY-MM-DD)."},
                    "query": {"type": ["string", "null"], "description": "Case-insensitive literal search across category and note."},
                    "limit": {"type": ["integer", "null"], "description": f"Maximum entries to return (1..{MAX_LIST_LIMIT})."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_expense_list,
            mutating=False,
            worker_allowed=True,
            source="expense",
        )
    )
    registry.register(
        ToolSpec(
            name="expense_summary",
            description="Summarize expenses by category and by month using exact decimal arithmetic, plus monthly budget status.",
            parameters={
                "type": "object",
                "properties": {
                    "month": {"type": ["string", "null"], "description": "Optional ISO month filter (YYYY-MM)."},
                    "category": {"type": ["string", "null"], "description": "Optional exact case-insensitive category filter."},
                    "date_from": {"type": ["string", "null"], "description": "Inclusive start date (YYYY-MM-DD)."},
                    "date_to": {"type": ["string", "null"], "description": "Inclusive end date (YYYY-MM-DD)."},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_expense_summary,
            mutating=False,
            worker_allowed=True,
            source="expense",
        )
    )
    registry.register(
        ToolSpec(
            name="budget_set",
            description="Set or update a monthly spending budget limit for a specific category or overall (category null/'overall').",
            parameters={
                "type": "object",
                "properties": {
                    "monthly_limit": {
                        "type": ["number", "string"],
                        "description": "Positive finite monthly budget limit with at most 2 decimal places.",
                    },
                    "category": {
                        "type": ["string", "null"],
                        "description": "Category name, or null/'overall' for the overall monthly budget.",
                    },
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_budget_set,
            mutating=True,
            worker_allowed=False,
            source="expense",
        )
    )
    registry.register(
        ToolSpec(
            name="expense_delete",
            description="Soft-delete an active expense entry by its numeric ID.",
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Numeric ID of the expense to soft-delete."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_expense_delete,
            mutating=True,
            worker_allowed=False,
            source="expense",
        )
    )
