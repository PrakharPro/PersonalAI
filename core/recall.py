from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator
from urllib.parse import urlparse

from core.cognition import rem_consolidation_recall_hook, rem_failure_consolidation_synapse
from core.rag import rem_recall_synapse
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("kiri.recall")

DEFAULT_RECALL_DB_PATH = Path("data/temporal_recall.db")

VALID_RECALL_KINDS: frozenset[str] = frozenset(
    {"window", "browser", "clipboard", "terminal", "ocr", "note"}
)
_MAX_RECALL_HOURS = 24.0 * 365.0 * 100.0
_MAX_RECALL_DAYS = 365.0 * 100.0
_MAX_DEDUP_WINDOW_S = 31_536_000.0


def _validate_positive_int(
    value: Any,
    *,
    name: str,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    if value is None or isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    if maximum is not None and value > maximum:
        return maximum
    return value


def _validate_finite_float(
    value: Any,
    *,
    name: str,
    min_value: float = 0.0,
    max_value: float,
    exclusive_min: bool = False,
) -> float:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number.")
    if (val <= min_value if exclusive_min else val < min_value) or val > max_value:
        raise ValueError(f"{name} out of range.")
    return val

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,48}")
_WS_RE = re.compile(r"\s+")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "have", "what", "when",
        "where", "which", "would", "could", "should", "about", "into", "your", "please",
        "was", "were", "been", "being", "will", "just", "then", "than", "them", "they",
    }
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    cur = dt if dt is not None else _utc_now()
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    return cur.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _parse_iso(raw: str) -> datetime:
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return _utc_now()


def _normalize_kind(kind: str | None) -> str:
    k = str(kind or "note").strip().lower()
    return k if k in VALID_RECALL_KINDS else "note"


def _clean_field(value: Any, *, max_len: int = 500) -> str:
    txt = str(value or "").strip()
    if len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt


def _make_snippet(content: str, *, max_len: int = 240) -> str:
    flat = _WS_RE.sub(" ", str(content or "").strip())
    if len(flat) <= max_len:
        return flat
    return flat[: max_len - 3].rstrip() + "..."


def _content_hash(kind: str, content: str, app_name: str, window_title: str, url: str) -> str:
    norm_body = _WS_RE.sub(" ", content.strip())
    if not norm_body:
        norm_body = _WS_RE.sub(" ", f"{app_name}|{window_title}|{url}".strip())
    payload = f"{kind}\x1f{norm_body}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()


def _extract_tokens(query: str, *, max_tokens: int = 10) -> list[str]:
    raw = str(query or "").strip()
    if not raw:
        return []
    tokens: list[str] = []
    try:
        from core.memory import extract_retrieval_query

        _clean, mem_toks = extract_retrieval_query(raw)
        tokens.extend(mem_toks)
    except Exception:
        pass
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        t = tok.strip().strip('"').strip("'")
        low = t.casefold()
        if len(low) >= 2 and low not in _STOPWORDS and low not in seen:
            seen.add(low)
            out.append(t)
    if len(out) < max_tokens:
        for m in _TOKEN_RE.finditer(raw):
            t = m.group(0).strip("._-")
            low = t.casefold()
            if len(low) >= 2 and low not in _STOPWORDS and low not in seen:
                seen.add(low)
                out.append(t)
            if len(out) >= max_tokens:
                break
    return out[:max_tokens]


def _fts_quote(token: str) -> str:
    safe = token.replace('"', "").strip()
    return f'"{safe}"' if safe else ""


def _extract_domain(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = (parsed.netloc or "").strip().lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def _is_low_signal_window(app_name: str, window_title: str, content: str = "") -> bool:
    app_low = str(app_name or "").strip().lower()
    title_low = str(window_title or "").strip().lower()
    body_low = str(content or "").strip().lower()
    if app_low == "explorer.exe" and title_low in ("", "program manager", "system tray overflow window."):
        return True
    if app_low == "pythonw.exe" and title_low in ("", "pythonw"):
        return True
    if body_low in ("explorer.exe", "explorer.exe — program manager", "explorer.exe — system tray overflow window.", "pythonw.exe — pythonw"):
        return True
    return False


class TemporalRecallEngine:
    """Photographic temporal recall timeline & clipboard vault backed by SQLite WAL + FTS5."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_RECALL_DB_PATH,
        *,
        bus: Any = None,
        workspace_root: Path | str | None = None,
        memory_store: Any = None,
        autopsy_engine: Any = None,
    ) -> None:
        if db_path is None or isinstance(db_path, bool) or not isinstance(db_path, (str, Path)):
            raise ValueError("db_path must be a non-empty path or ':memory:'.")
        raw_db_path = str(db_path)
        if not raw_db_path.strip() or "\x00" in raw_db_path:
            raise ValueError("db_path must be a non-empty path or ':memory:'.")
        cleaned_db_path = raw_db_path.strip()
        self.db_path: Path | str = ":memory:" if cleaned_db_path == ":memory:" else Path(cleaned_db_path)
        self.workspace_root: Path | None = Path(workspace_root) if workspace_root is not None else Path.cwd()
        self._memory_store: Any = memory_store
        self._autopsy_engine: Any = autopsy_engine
        self._last_avoidance_report: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._bus: Any = None
        self._attached_bus_id: int | None = None
        self.initialize()
        if bus is not None:
            self.attach_bus(bus)

    def _open_conn(self) -> sqlite3.Connection:
        if isinstance(self.db_path, Path):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self._open_conn()
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def initialize(self) -> None:
        """Create SQLite WAL schema, indexes, and FTS5 sync triggers."""
        with self._lock:
            conn = self._require_conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS recall_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    app_name TEXT NOT NULL DEFAULT '',
                    window_title TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recall_created
                    ON recall_snapshots(created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_recall_kind_created
                    ON recall_snapshots(kind, created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_recall_dedup
                    ON recall_snapshots(kind, content_hash, id DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS recall_snapshots_fts USING fts5(
                    app_name,
                    window_title,
                    url,
                    content,
                    content='recall_snapshots',
                    content_rowid='id',
                    tokenize="porter unicode61 tokenchars '_-./'"
                );
                CREATE TRIGGER IF NOT EXISTS recall_snapshots_ai AFTER INSERT ON recall_snapshots BEGIN
                    INSERT INTO recall_snapshots_fts(rowid, app_name, window_title, url, content)
                    VALUES (new.id, new.app_name, new.window_title, new.url, new.content);
                END;
                CREATE TRIGGER IF NOT EXISTS recall_snapshots_ad AFTER DELETE ON recall_snapshots BEGIN
                    INSERT INTO recall_snapshots_fts(recall_snapshots_fts, rowid, app_name, window_title, url, content)
                    VALUES ('delete', old.id, old.app_name, old.window_title, old.url, old.content);
                END;
                CREATE TRIGGER IF NOT EXISTS recall_snapshots_au AFTER UPDATE ON recall_snapshots BEGIN
                    INSERT INTO recall_snapshots_fts(recall_snapshots_fts, rowid, app_name, window_title, url, content)
                    VALUES ('delete', old.id, old.app_name, old.window_title, old.url, old.content);
                    INSERT INTO recall_snapshots_fts(rowid, app_name, window_title, url, content)
                    VALUES (new.id, new.app_name, new.window_title, new.url, new.content);
                END;
                """
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def _emit_snapshot(self, snap: dict[str, Any]) -> None:
        bus = self._bus
        if bus is None:
            return
        try:
            from core.bus import Event, Priority

            bus.emit_nowait(
                Event(
                    topic="recall.snapshot.recorded",
                    payload={"snapshot": snap},
                    source="recall",
                    priority=Priority.LOW,
                )
            )
        except Exception:
            pass

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        content = str(row["content"] or "")
        return {
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "app_name": str(row["app_name"]),
            "window_title": str(row["window_title"]),
            "url": str(row["url"]),
            "content": content,
            "snippet": _make_snippet(content),
            "content_hash": str(row["content_hash"]),
            "created_at": str(row["created_at"]),
        }

    def record_snapshot(
        self,
        kind: str,
        content: str,
        *,
        app_name: str = "",
        window_title: str = "",
        url: str = "",
        dedup_window_s: float = 300.0,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Record a temporal snapshot, skipping consecutive identical (kind, content_hash) within dedup_window_s."""
        window_s = _validate_finite_float(
            dedup_window_s,
            name="dedup_window_s",
            min_value=0.0,
            max_value=_MAX_DEDUP_WINDOW_S,
        )
        clean_kind = _normalize_kind(kind)
        clean_app = _clean_field(app_name, max_len=160)
        clean_title = _clean_field(window_title, max_len=300)
        clean_url = _clean_field(url, max_len=1000)
        clean_content = str(content or "").strip()
        if len(clean_content) > 24_000:
            clean_content = clean_content[:24_000].rstrip() + "..."
        if not clean_content and (clean_title or clean_url or clean_app):
            clean_content = " | ".join(p for p in (clean_app, clean_title, clean_url) if p)
        if not clean_content:
            raise ValueError("Snapshot requires non-empty content or metadata (app_name, window_title, or url).")

        chash = _content_hash(clean_kind, clean_content, clean_app, clean_title, clean_url)
        now_dt = _parse_iso(created_at) if created_at else _utc_now()
        now_iso = _utc_iso(now_dt)

        with self._write_tx() as conn:
            if window_s > 0.0:
                recent_rows = conn.execute(
                    "SELECT * FROM recall_snapshots WHERE kind = ? ORDER BY id DESC LIMIT 5",
                    (clean_kind,),
                ).fetchall()
                for latest in recent_rows:
                    if str(latest["content_hash"]) == chash:
                        prev_dt = _parse_iso(str(latest["created_at"]))
                        delta_s = abs((now_dt - prev_dt).total_seconds())
                        if delta_s <= window_s:
                            snap = self._row_to_snapshot(latest)
                            snap["deduped"] = True
                            return snap

            cur = conn.execute(
                """
                INSERT INTO recall_snapshots (
                    kind, app_name, window_title, url, content, content_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (clean_kind, clean_app, clean_title, clean_url, clean_content, chash, now_iso),
            )
            row = conn.execute("SELECT * FROM recall_snapshots WHERE id = ?", (int(cur.lastrowid),)).fetchone()

        snap = self._row_to_snapshot(row)
        snap["deduped"] = False
        self._emit_snapshot(snap)
        return snap

    def record_clipboard(
        self,
        text: str,
        *,
        app_name: str = "",
        window_title: str = "",
        dedup_window_s: float = 300.0,
    ) -> dict[str, Any]:
        """Shorthand to record a clipboard entry into the vault."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Clipboard text must be a non-empty string.")
        return self.record_snapshot(
            "clipboard",
            text,
            app_name=app_name,
            window_title=window_title,
            dedup_window_s=dedup_window_s,
        )

    def attach_bus(self, bus: Any) -> None:
        """Subscribe to desktop window & active browser tab sense events to auto-populate recall."""
        if bus is None:
            return
        bus_id = id(bus)
        if self._attached_bus_id == bus_id:
            return
        self._bus = bus
        self._attached_bus_id = bus_id

        def _on_window_changed(ev: Any) -> None:
            try:
                payload = getattr(ev, "payload", None)
                if not isinstance(payload, dict):
                    return
                app = str(
                    payload.get("app_name")
                    or payload.get("app")
                    or payload.get("process")
                    or payload.get("exe")
                    or ""
                ).strip()
                title = str(payload.get("window_title") or payload.get("title") or "").strip()
                body = str(payload.get("content") or payload.get("text") or payload.get("ocr_text") or "").strip()
                if not body:
                    body = " — ".join(p for p in (app, title) if p)
                if not body or _is_low_signal_window(app, title, body):
                    return
                self.record_snapshot("window", body, app_name=app, window_title=title)
            except Exception as exc:
                logger.debug("recall window handler error: %s", exc)

        def _on_browser_tab(ev: Any) -> None:
            try:
                payload = getattr(ev, "payload", None)
                if not isinstance(payload, dict):
                    return
                url = str(payload.get("url") or payload.get("href") or "").strip()
                title = str(payload.get("title") or payload.get("tab_title") or payload.get("window_title") or "").strip()
                app = str(payload.get("app_name") or payload.get("browser") or "Browser").strip()
                body = str(payload.get("content") or payload.get("snippet") or payload.get("text") or "").strip()
                if not body:
                    body = "\n".join(p for p in (title, url) if p)
                if not body and not url:
                    return
                self.record_snapshot("browser", body, app_name=app, window_title=title, url=url)
            except Exception as exc:
                logger.debug("recall browser handler error: %s", exc)

        try:
            bus.subscribe("sense.window.changed", _on_window_changed)
            bus.subscribe("sense.browser.active_tab", _on_browser_tab)
        except Exception as exc:
            logger.debug("Failed to attach TemporalRecallEngine to bus: %s", exc)

    def _fetch_candidates(
        self,
        raw_q: str,
        *,
        kind: str | None = None,
        since_hours: float | None = 168.0,
        candidate_limit: int = 60,
        now_dt: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch raw FTS5 / LIKE candidate snapshots scored by relevance + recency."""
        eff_now = now_dt if now_dt is not None else _utc_now()
        eff_kind = _normalize_kind(kind) if (kind and str(kind).strip().lower() not in ("", "all")) else None
        cutoff_iso: str | None = None
        if since_hours is not None and since_hours > 0:
            cutoff_iso = _utc_iso(eff_now - timedelta(hours=since_hours))

        where_clauses: list[str] = []
        where_params: list[Any] = []
        if eff_kind:
            where_clauses.append("s.kind = ?")
            where_params.append(eff_kind)
        if cutoff_iso:
            where_clauses.append("s.created_at >= ?")
            where_params.append(cutoff_iso)
        and_where = f"AND {' AND '.join(where_clauses)}" if where_clauses else ""

        tokens = _extract_tokens(raw_q, max_tokens=10)
        quoted = [_fts_quote(t) for t in tokens if _fts_quote(t)]

        scored_rows: dict[int, tuple[float, sqlite3.Row]] = {}
        with self._lock:
            conn = self._require_conn()

            # 1. FTS5 AND (higher weight) -> OR
            if quoted:
                tiers: list[tuple[str, float]] = []
                if len(quoted) >= 2:
                    tiers.append((" AND ".join(quoted[:5]), 1.35))
                tiers.append((" OR ".join(quoted), 1.0))

                for expr, tier_boost in tiers:
                    try:
                        rows = conn.execute(
                            f"""
                            SELECT s.*, bm25(recall_snapshots_fts) AS bm25_score
                            FROM recall_snapshots_fts
                            JOIN recall_snapshots s ON s.id = recall_snapshots_fts.rowid
                            WHERE recall_snapshots_fts MATCH ? {and_where}
                            ORDER BY bm25_score ASC, s.created_at DESC
                            LIMIT ?
                            """,
                            [expr, *where_params, candidate_limit],
                        ).fetchall()
                        for rank_i, r in enumerate(rows, start=1):
                            sid = int(r["id"])
                            if sid in scored_rows:
                                continue
                            age_h = max(0.0, (eff_now - _parse_iso(str(r["created_at"]))).total_seconds() / 3600.0)
                            recency = 1.0 / (1.0 + age_h / 24.0)
                            rel = tier_boost * (1.0 / (1.0 + 0.15 * (rank_i - 1)))
                            score = round(0.72 * rel + 0.28 * recency, 5)
                            scored_rows[sid] = (score, r)
                    except sqlite3.OperationalError:
                        pass

            # 2. LIKE fallback (handles partial URLs, symbols, punctuation, short strings)
            if not scored_rows:
                like_terms = tokens[:4] or [raw_q]
                plain_where = f"({' AND '.join(where_clauses)}) AND " if where_clauses else ""
                for term in like_terms:
                    pat = f"%{term}%"
                    rows = conn.execute(
                        f"""
                        SELECT s.* FROM recall_snapshots s
                        WHERE {plain_where} (
                            s.content LIKE ? COLLATE NOCASE
                            OR s.window_title LIKE ? COLLATE NOCASE
                            OR s.app_name LIKE ? COLLATE NOCASE
                            OR s.url LIKE ? COLLATE NOCASE
                        )
                        ORDER BY s.created_at DESC, s.id DESC
                        LIMIT ?
                        """,
                        [*where_params, pat, pat, pat, pat, candidate_limit],
                    ).fetchall()
                    for r in rows:
                        sid = int(r["id"])
                        if sid in scored_rows:
                            continue
                        age_h = max(0.0, (eff_now - _parse_iso(str(r["created_at"]))).total_seconds() / 3600.0)
                        recency = 1.0 / (1.0 + age_h / 24.0)
                        scored_rows[sid] = (round(0.45 + 0.35 * recency, 5), r)

        ranked = sorted(
            scored_rows.values(),
            key=lambda item: (item[0], str(item[1]["created_at"]), int(item[1]["id"])),
            reverse=True,
        )
        candidates: list[dict[str, Any]] = []
        for score, r in ranked[:candidate_limit]:
            d = self._row_to_snapshot(r)
            d["score"] = score
            candidates.append(d)
        return candidates

    def retrieve_context(
        self,
        query: str,
        *,
        kind: str | None = None,
        since_hours: float = 168.0,
        limit: int = 20,
        consolidate: bool = True,
        include_superseded: bool = False,
        workspace_root: Path | str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve temporal recall context, surfacing REM-consolidated episodes before final ranking."""
        if query is not None and not isinstance(query, str):
            raise ValueError("query must be a string.")
        eff_limit = _validate_positive_int(limit, name="limit", minimum=1, maximum=100)
        candidate_limit = max(eff_limit * 4, 60)
        eff_hours = (
            _validate_finite_float(since_hours, name="since_hours", min_value=0.0, max_value=_MAX_RECALL_HOURS)
            if since_hours is not None
            else None
        )
        raw_q = (query or "").strip()
        if not raw_q:
            return self.get_timeline(kind=kind, since_hours=eff_hours, limit=eff_limit)

        now_dt = now if now is not None else _utc_now()
        candidates = self._fetch_candidates(
            raw_q,
            kind=kind,
            since_hours=eff_hours,
            candidate_limit=candidate_limit,
            now_dt=now_dt,
        )
        if consolidate and candidates:
            eff_root = workspace_root if workspace_root is not None else self.workspace_root
            surfaced = rem_recall_synapse.surface_consolidated_recall(
                candidates,
                query=raw_q,
                workspace_root=eff_root,
                include_superseded=include_superseded,
                now=now_dt,
            )
            ranked = sorted(
                surfaced,
                key=lambda item: (
                    float(item.get("score") or 0.0),
                    1 if item.get("rem_consolidated") else 0,
                    float(item.get("rem_salience") or 0.0),
                    str(item.get("created_at") or ""),
                    int(item.get("id") or 0),
                ),
                reverse=True,
            )
            final_results = ranked[:eff_limit]
        else:
            ranked = sorted(
                candidates,
                key=lambda item: (
                    float(item.get("score") or 0.0),
                    str(item.get("created_at") or ""),
                    int(item.get("id") or 0),
                ),
                reverse=True,
            )
            final_results = ranked[:eff_limit]
        prev_loops = list(self._last_avoidance_report.get("persisted_loops") or ())
        prev_markers = list(self._last_avoidance_report.get("markers") or ())
        try:
            report = dict(
                rem_failure_consolidation_synapse.persist_avoidance_to_episodic(
                    query=raw_q,
                    recall_results=final_results,
                    autopsy_engine=self._autopsy_engine,
                    memory_store=self._memory_store,
                    now=now_dt,
                )
            )
            report["ok"] = True
            self._last_avoidance_report = report
            surfaced_rules = report.get("surfaced_rules") or ()
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.warning("REM failure consolidation persist hook failed: %s", exc)
            self._last_avoidance_report = {
                "ok": False,
                "error": err_msg,
                "persisted_count": len(prev_loops),
                "persisted_loops": prev_loops,
                "surfaced_rules": [],
                "markers": prev_markers,
                "checked_rules": 0,
            }
            fallback_meta = {
                "error": err_msg,
                "persisted_loops": prev_loops,
                "markers": prev_markers,
            }
            return [
                {**item, "rem_avoidance_fallback": fallback_meta}
                for item in final_results
            ]
        if surfaced_rules:
            try:
                final_results = rem_failure_consolidation_synapse.merge_surfaced_avoidance(
                    final_results, surfaced_rules, limit=eff_limit
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                logger.warning("REM failure consolidation merge hook failed: %s", exc)
                self._last_avoidance_report["ok"] = False
                self._last_avoidance_report["error"] = err_msg
                fallback_meta = {
                    "error": err_msg,
                    "persisted_loops": list(report.get("persisted_loops") or ()),
                    "markers": list(report.get("markers") or ()),
                }
                combined = [dict(r) for r in surfaced_rules] + [dict(r) for r in final_results]
                final_results = [
                    {**item, "rem_avoidance_fallback": fallback_meta}
                    for item in combined[:eff_limit]
                ]
        return final_results

    def retrieve(
        self, query: str, *, kind: str | None = None, since_hours: float = 168.0,
        limit: int = 20, consolidate: bool = True, include_superseded: bool = False,
        workspace_root: Path | str | None = None, now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve temporal recall results filtered by REM consolidation supersede state."""
        eff_root = workspace_root if workspace_root is not None else self.workspace_root
        raw = self.retrieve_context(
            query, kind=kind, since_hours=since_hours, limit=limit,
            consolidate=consolidate, include_superseded=include_superseded,
            workspace_root=eff_root, now=now,
        )
        if not raw:
            return []
        return rem_consolidation_recall_hook.filter_superseded_memories(
            raw, workspace_root=eff_root, include_superseded=include_superseded, now=now,
        )

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        since_hours: float = 168.0,
        limit: int = 20,
        consolidate: bool = True,
        include_superseded: bool = False,
        workspace_root: Path | str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Full-text FTS5 (AND -> OR -> LIKE fallback) search ranked by relevance + recency + REM markers."""
        eff_root = workspace_root if workspace_root is not None else self.workspace_root
        return self.retrieve(
            query,
            kind=kind,
            since_hours=since_hours,
            limit=limit,
            consolidate=consolidate,
            include_superseded=include_superseded,
            workspace_root=eff_root,
            now=now,
        )

    def get_timeline(
        self,
        *,
        kind: str | None = None,
        since_hours: float | None = 24.0,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        """Return reverse-chronological timeline snapshots within `since_hours`."""
        eff_limit = _validate_positive_int(limit, name="limit", minimum=1, maximum=300)
        eff_hours = (
            _validate_finite_float(since_hours, name="since_hours", min_value=0.0, max_value=_MAX_RECALL_HOURS)
            if since_hours is not None
            else None
        )
        eff_kind = _normalize_kind(kind) if (kind and str(kind).strip().lower() not in ("", "all")) else None
        clauses: list[str] = []
        params: list[Any] = []
        if eff_kind:
            clauses.append("kind = ?")
            params.append(eff_kind)
        if eff_hours is not None and eff_hours > 0:
            cutoff_iso = _utc_iso(_utc_now() - timedelta(hours=eff_hours))
            clauses.append("created_at >= ?")
            params.append(cutoff_iso)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                f"SELECT * FROM recall_snapshots {where_sql} ORDER BY created_at DESC, id DESC LIMIT ?",
                [*params, eff_limit],
            ).fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def get_clipboard_history(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return most recent clipboard vault entries."""
        eff_limit = _validate_positive_int(limit, name="limit", minimum=1, maximum=200)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM recall_snapshots
                WHERE kind = 'clipboard'
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    def summarize_activity(self, hours: float = 24.0) -> dict[str, Any]:
        """Summarize captured activity over the last `hours` window."""
        eff_hours = _validate_finite_float(
            hours,
            name="hours",
            min_value=0.0,
            max_value=_MAX_RECALL_HOURS,
            exclusive_min=True,
        )
        cutoff_iso = _utc_iso(_utc_now() - timedelta(hours=eff_hours))
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM recall_snapshots
                WHERE created_at >= ?
                ORDER BY created_at DESC, id DESC
                """,
                (cutoff_iso,),
            ).fetchall()

        by_kind: Counter[str] = Counter()
        app_counts: Counter[str] = Counter()
        domain_counts: Counter[str] = Counter()
        highlights: list[dict[str, Any]] = []
        seen_highlight_keys: set[tuple[str, str]] = set()

        for r in rows:
            k = str(r["kind"])
            app = str(r["app_name"] or "").strip()
            url = str(r["url"] or "").strip()
            by_kind[k] += 1
            if app:
                app_counts[app] += 1
            dom = _extract_domain(url)
            if dom:
                domain_counts[dom] += 1
            if len(highlights) < 10:
                hkey = (k, str(r["content_hash"]))
                if hkey not in seen_highlight_keys:
                    seen_highlight_keys.add(hkey)
                    highlights.append(self._row_to_snapshot(r))

        return {
            "hours": eff_hours,
            "total_snapshots": len(rows),
            "by_kind": dict(by_kind),
            "top_apps": [{"app_name": name, "count": cnt} for name, cnt in app_counts.most_common(8)],
            "top_domains": [{"domain": dom, "count": cnt} for dom, cnt in domain_counts.most_common(8)],
            "recent_highlights": highlights,
        }

    def prune_older_than(self, days: float = 30.0) -> int:
        """Delete snapshots older than `days` and return number of deleted rows."""
        eff_days = _validate_finite_float(days, name="days", min_value=0.0, max_value=_MAX_RECALL_DAYS)
        cutoff_iso = _utc_iso(_utc_now() - timedelta(days=eff_days))
        with self._write_tx() as conn:
            cur = conn.execute("DELETE FROM recall_snapshots WHERE created_at < ?", (cutoff_iso,))
            return int(cur.rowcount or 0)


def register_recall_tools(registry: ToolRegistry, engine: TemporalRecallEngine) -> None:
    """Register `recall_search`, `recall_timeline`, and `recall_clipboard` on `registry`."""
    if registry is None:
        raise ValueError("registry must not be None.")
    if engine is None:
        raise ValueError("engine must not be None.")

    def _err(msg: str, *, summary: str = "invalid argument") -> ToolResult:
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": msg}, ensure_ascii=False), summary=summary)

    async def _handle_recall_search(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        raw_query = safe_args.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return _err("query must not be empty.", summary="empty query")
        query = raw_query.strip()
        raw_kind = safe_args.get("kind")
        kind = str(raw_kind).strip().lower() if raw_kind else None
        raw_since = safe_args.get("since_hours")
        raw_workspace_root = safe_args.get("workspace_root")
        raw_include_superseded = safe_args.get("include_superseded")
        if raw_include_superseded is not None and not isinstance(raw_include_superseded, bool):
            return _err("include_superseded must be a boolean.")
        include_superseded = bool(raw_include_superseded) if raw_include_superseded is not None else False
        if raw_workspace_root is not None and not isinstance(raw_workspace_root, str):
            return _err("workspace_root must be a string.")
        eff_workspace_root = (
            raw_workspace_root.strip()
            if isinstance(raw_workspace_root, str) and raw_workspace_root.strip()
            else (_ctx.active_workspace_path or None)
        )
        try:
            since_hours = (
                168.0
                if raw_since is None
                else _validate_finite_float(raw_since, name="since_hours", min_value=0.0, max_value=_MAX_RECALL_HOURS)
            )
            raw_limit = safe_args.get("limit")
            limit = 15 if raw_limit is None else _validate_positive_int(raw_limit, name="limit", minimum=1, maximum=50)
        except ValueError as exc:
            return _err(str(exc))
        hits = await asyncio.to_thread(
            engine.search,
            query,
            kind=kind,
            since_hours=since_hours,
            limit=limit,
            include_superseded=include_superseded,
            workspace_root=eff_workspace_root,
        )
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "query": query, "kind": kind or "all", "count": len(hits), "results": hits},
                ensure_ascii=False,
            ),
        )

    async def _handle_recall_timeline(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        raw_kind = safe_args.get("kind")
        kind = str(raw_kind).strip().lower() if raw_kind else None
        raw_since = safe_args.get("since_hours")
        try:
            since_hours = (
                24.0
                if raw_since is None
                else _validate_finite_float(raw_since, name="since_hours", min_value=0.0, max_value=_MAX_RECALL_HOURS)
            )
            raw_limit = safe_args.get("limit")
            limit = 30 if raw_limit is None else _validate_positive_int(raw_limit, name="limit", minimum=1, maximum=100)
        except ValueError as exc:
            return _err(str(exc))
        items = await asyncio.to_thread(engine.get_timeline, kind=kind, since_hours=since_hours, limit=limit)
        return ToolResult(
            ok=True,
            output=json.dumps(
                {"ok": True, "kind": kind or "all", "since_hours": since_hours, "count": len(items), "items": items},
                ensure_ascii=False,
            ),
        )

    async def _handle_recall_clipboard(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        try:
            raw_limit = safe_args.get("limit")
            limit = 20 if raw_limit is None else _validate_positive_int(raw_limit, name="limit", minimum=1, maximum=100)
        except ValueError as exc:
            return _err(str(exc))
        items = await asyncio.to_thread(engine.get_clipboard_history, limit=limit)
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=False),
        )

    registry.register(
        ToolSpec(
            name="recall_search",
            description=(
                "Search Kiri's photographic temporal recall vault across past desktop windows, browser tabs, "
                "clipboard history, terminal logs, OCR captures, and notes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keywords, URL, app name, or error text to find."},
                    "kind": {
                        "type": "string",
                        "enum": ["window", "browser", "clipboard", "terminal", "ocr", "note"],
                        "description": "Optional snapshot kind filter.",
                    },
                    "since_hours": {"type": "number", "description": "Lookback window in hours (default 168 = 7 days)."},
                    "limit": {"type": "integer", "description": "Maximum results to return (1-50, default 15)."},
                    "workspace_root": {
                        "type": "string",
                        "description": "Optional workspace directory root used for disk-verified stale-path superseding.",
                    },
                    "include_superseded": {
                        "type": "boolean",
                        "description": "Include superseded stale/conflicting records in the results (default false).",
                    },
                },
                "required": ["query"],
            },
            handler=_handle_recall_search,
            tier=ToolTier.READ_ONLY,
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="recall_timeline",
            description="Fetch recent reverse-chronological desktop, browser, terminal, and clipboard activity snapshots.",
            parameters={
                "type": "object",
                "properties": {
                    "since_hours": {"type": "number", "description": "Lookback window in hours (default 24)."},
                    "kind": {
                        "type": "string",
                        "enum": ["window", "browser", "clipboard", "terminal", "ocr", "note"],
                        "description": "Optional snapshot kind filter.",
                    },
                    "limit": {"type": "integer", "description": "Maximum snapshots to return (1-100, default 30)."},
                },
            },
            handler=_handle_recall_timeline,
            tier=ToolTier.READ_ONLY,
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="recall_clipboard",
            description="Retrieve recent entries from Kiri's persistent Clipboard Vault.",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Maximum clipboard items to return (1-100, default 20)."},
                },
            },
            handler=_handle_recall_clipboard,
            tier=ToolTier.READ_ONLY,
            worker_allowed=True,
        )
    )
