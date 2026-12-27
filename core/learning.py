from __future__ import annotations

import asyncio
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator

from core.cognition.playbook_distiller import PlaybookDistiller, distill_verified_playbooks
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("kiri.learning")

DEFAULT_EXPERIENCE_DB_PATH = Path("data/experience_graph.db")

VALID_ENTITY_KINDS: frozenset[str] = frozenset(
    {"project", "repo", "person", "tool", "concept", "decision", "service", "file"}
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "have", "what", "when",
        "where", "which", "would", "could", "should", "about", "into", "your", "please",
        "can", "how", "why", "are", "was", "were", "been", "being", "will", "just",
        "then", "than", "them", "they", "there", "their", "some", "more", "most",
        "only", "also", "make", "made", "need", "want", "help", "fix", "run", "use",
    }
)

_KNOWN_SERVICES: dict[str, str] = {
    "sqlite": "service",
    "postgres": "service",
    "postgresql": "service",
    "redis": "service",
    "docker": "service",
    "fastapi": "service",
    "uvicorn": "service",
    "react": "concept",
    "vite": "tool",
    "typescript": "concept",
    "pytest": "tool",
    "playwright": "tool",
    "powershell": "tool",
    "github": "service",
    "openai": "service",
    "deepseek": "service",
    "gemini": "service",
    "anthropic": "service",
    "ollama": "service",
    "chromadb": "service",
    "pydantic": "concept",
    "asyncio": "concept",
    "websocket": "concept",
    "oauth": "concept",
    "oauth2": "concept",
    "jwt": "concept",
}

_FILE_PATH_RE = re.compile(
    r"(?<![\w/\\])((?:[\w.-]+[/\\])+[\w.-]+\.(?:py|ts|tsx|js|jsx|json|toml|yaml|yml|md|sql|ps1|sh|css|html|rs|go|java|cs|cpp|h|txt))(?![\w])",
    re.IGNORECASE,
)
_ROOT_FILE_RE = re.compile(
    r"(?<![\w/\\])([\w.-]+\.(?:py|ts|tsx|js|jsx|toml|yaml|yml|md|sql|ps1|sh))(?![\w])",
    re.IGNORECASE,
)
_GITHUB_REPO_RE = re.compile(
    r"(?:github\.com/|repo\s+)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_DECISION_RE = re.compile(
    r"\b(?:decided to|switched to|migrated to|standardized on|chose|using)\s+([A-Za-z0-9_./ -]{3,60})",
    re.IGNORECASE,
)
_BACKTICK_IDENT_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.-]{2,48})`")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,48}")
_NORM_WS_RE = re.compile(r"\s+")
_NORM_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_NORM_LINE_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_EPHEMERAL_ID_RE = re.compile(
    r"^(?:cmp|mtg|bill|law|disp|edict|prop|act|pred|run|ov|bb|aud|tw|ut|cp|ouro)[-_][0-9a-f]{4,}$",
    re.IGNORECASE,
)
_SHADE_TAG_RE = re.compile(r"</?shade-[a-z0-9_-]+[^>]*>", re.IGNORECASE)
_CELESTIA_THEATER_RE = re.compile(
    r"(?:\[(?:POLITICAL ESCALATION|AUTONOMOUS SHADE|Automation\s*#\d+)|\bExecute\s+Accord\b|\bBackground\s+agent\s+task\s*#\d+|</?shade-stance\b)",
    re.IGNORECASE,
)
_CELESTIA_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "propose_parliament_bill",
        "propose_crown_charter",
        "file_throne_complaint",
        "override_throne_veto",
        "celestia_blackboard",
        "shade_meeting",
        "shade_consult",
        "shade_handoff",
        "economy_ledger",
        "parliament_ledger",
        "request_token_bypass",
        "issue_token_advisory",
        "political_calculus",
    }
)
_NOISE_ENTITIES: frozenset[str] = frozenset(
    {"no_action", "political_escalation", "autonomous_pulse", "private_accord"}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_text(value: Any, *, max_len: int = 400) -> str:
    txt = _NORM_WS_RE.sub(" ", str(value or "").strip())
    if len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt


def _normalize_error_signature(raw_error: str) -> str:
    """Normalize volatile addresses/line numbers while preserving error identity."""
    txt = str(raw_error or "").strip()
    if not txt:
        return ""
    # Prefer the most informative error line (often the last non-empty traceback line)
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    picked = lines[-1] if lines else txt
    if len(picked) < 12 and len(lines) >= 2:
        picked = f"{lines[-2]} | {picked}"
    picked = _NORM_HEX_RE.sub("0xADDR", picked)
    picked = _NORM_LINE_RE.sub("line N", picked)
    return _clean_text(picked, max_len=260)


def _normalize_scope(scope: str | None) -> str:
    raw = str(scope or "global").strip()
    if not raw:
        return "global"
    if raw.lower() == "global":
        return "global"
    try:
        p = Path(raw)
        if p.is_absolute():
            return str(p.resolve())
    except OSError:
        pass
    return raw


def _normalize_relation(relation: str) -> str:
    rel = re.sub(r"[^a-z0-9]+", "_", str(relation or "related_to").strip().lower()).strip("_")
    return rel[:64] or "related_to"


def _normalize_kind(kind: str | None) -> str:
    k = str(kind or "concept").strip().lower()
    return k if k in VALID_ENTITY_KINDS else "concept"


def _extract_tokens(text: str, *, max_tokens: int = 12) -> list[str]:
    """Extract clean retrieval tokens, leveraging core.memory when available."""
    raw = str(text or "").strip()
    if not raw:
        return []
    tokens: list[str] = []
    try:
        from core.memory import extract_retrieval_query

        _clean, mem_tokens = extract_retrieval_query(raw)
        tokens.extend(mem_tokens)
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


def _summarize_args(args: Any, *, max_len: int = 120) -> str:
    if isinstance(args, str):
        return _clean_text(args, max_len=max_len)
    if not isinstance(args, dict) or not args:
        return ""
    parts: list[str] = []
    for k, v in list(args.items())[:4]:
        val = _clean_text(v, max_len=48)
        parts.append(f"{k}={val}")
    return _clean_text(", ".join(parts), max_len=max_len)


def _trace_name(trace: dict[str, Any]) -> str:
    return str(trace.get("tool_name") or trace.get("tool") or trace.get("name") or "").strip()


def _trace_ok(trace: dict[str, Any]) -> bool:
    if "ok" in trace:
        return bool(trace["ok"])
    if "success" in trace:
        return bool(trace["success"])
    if "status" in trace:
        st = str(trace.get("status") or "").strip().lower()
        if st in ("err", "error", "failed", "fail", "denied", "blocked", "timeout"):
            return False
        if st in ("ok", "success", "completed", "passed"):
            return True
    return not bool(trace.get("error"))


def _trace_error(trace: dict[str, Any]) -> str:
    err = str(trace.get("error") or "").strip()
    if err:
        return err
    if not _trace_ok(trace):
        for key in ("output", "output_preview", "result", "summary"):
            raw = str(trace.get(key) or "").strip()
            if not raw:
                continue
            if raw.startswith("{"):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and parsed.get("error"):
                        return str(parsed["error"]).strip()
                except Exception:
                    pass
            if raw.lower() not in ("err", "error", "failed"):
                return raw
    return ""


def _trace_duration_ms(trace: dict[str, Any]) -> float:
    raw = trace.get("duration_ms", trace.get("elapsed_ms", 0.0))
    try:
        return max(0.0, float(raw or 0.0))
    except (TypeError, ValueError):
        return 0.0


class ExperienceEngine:
    """Self-learning procedural memory (learned fixes + playbooks) & entity knowledge graph."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_EXPERIENCE_DB_PATH,
        *,
        bus: Any = None,
    ) -> None:
        self.db_path: Path | str = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
        self._bus = bus
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._playbook_distiller = PlaybookDistiller()
        self._recovery_trace_buffer: deque[dict[str, Any]] = deque(maxlen=64)
        self.initialize()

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

    def _emit_event(self, topic: str, payload: dict[str, Any]) -> None:
        bus = self._bus
        if bus is None:
            return
        try:
            from core.bus import Event, Priority

            bus.emit_nowait(
                Event(topic=topic, payload=payload, source="learning", priority=Priority.LOW)
            )
        except Exception:
            pass

    def initialize(self) -> None:
        """Create SQLite WAL tables, indexes, and FTS5 sync triggers."""
        with self._lock:
            conn = self._require_conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS learned_fixes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    error_signature TEXT NOT NULL,
                    tool_name TEXT NOT NULL DEFAULT '',
                    workspace_scope TEXT NOT NULL DEFAULT 'global',
                    root_cause TEXT NOT NULL DEFAULT '',
                    winning_fix TEXT NOT NULL,
                    success_count INTEGER NOT NULL DEFAULT 1,
                    last_seen_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learned_fixes_sig
                    ON learned_fixes(error_signature, tool_name, workspace_scope);
                CREATE INDEX IF NOT EXISTS idx_learned_fixes_recent
                    ON learned_fixes(success_count DESC, last_seen_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS learned_fixes_fts USING fts5(
                    error_signature,
                    tool_name,
                    root_cause,
                    winning_fix,
                    content='learned_fixes',
                    content_rowid='id',
                    tokenize="porter unicode61 tokenchars '_-./'"
                );
                CREATE TRIGGER IF NOT EXISTS learned_fixes_ai AFTER INSERT ON learned_fixes BEGIN
                    INSERT INTO learned_fixes_fts(rowid, error_signature, tool_name, root_cause, winning_fix)
                    VALUES (new.id, new.error_signature, new.tool_name, new.root_cause, new.winning_fix);
                END;
                CREATE TRIGGER IF NOT EXISTS learned_fixes_ad AFTER DELETE ON learned_fixes BEGIN
                    INSERT INTO learned_fixes_fts(learned_fixes_fts, rowid, error_signature, tool_name, root_cause, winning_fix)
                    VALUES ('delete', old.id, old.error_signature, old.tool_name, old.root_cause, old.winning_fix);
                END;
                CREATE TRIGGER IF NOT EXISTS learned_fixes_au AFTER UPDATE ON learned_fixes BEGIN
                    INSERT INTO learned_fixes_fts(learned_fixes_fts, rowid, error_signature, tool_name, root_cause, winning_fix)
                    VALUES ('delete', old.id, old.error_signature, old.tool_name, old.root_cause, old.winning_fix);
                    INSERT INTO learned_fixes_fts(rowid, error_signature, tool_name, root_cause, winning_fix)
                    VALUES (new.id, new.error_signature, new.tool_name, new.root_cause, new.winning_fix);
                END;

                CREATE TABLE IF NOT EXISTS procedural_playbooks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    trigger_pattern TEXT NOT NULL,
                    workspace_scope TEXT NOT NULL DEFAULT 'global',
                    steps_json TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    success_count INTEGER NOT NULL DEFAULT 1,
                    avg_duration_ms REAL NOT NULL DEFAULT 0.0,
                    last_used_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_playbooks_scope
                    ON procedural_playbooks(workspace_scope, success_count DESC, last_used_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS procedural_playbooks_fts USING fts5(
                    title,
                    trigger_pattern,
                    steps_json,
                    summary,
                    content='procedural_playbooks',
                    content_rowid='id',
                    tokenize="porter unicode61 tokenchars '_-./'"
                );
                CREATE TRIGGER IF NOT EXISTS procedural_playbooks_ai AFTER INSERT ON procedural_playbooks BEGIN
                    INSERT INTO procedural_playbooks_fts(rowid, title, trigger_pattern, steps_json, summary)
                    VALUES (new.id, new.title, new.trigger_pattern, new.steps_json, new.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS procedural_playbooks_ad AFTER DELETE ON procedural_playbooks BEGIN
                    INSERT INTO procedural_playbooks_fts(procedural_playbooks_fts, rowid, title, trigger_pattern, steps_json, summary)
                    VALUES ('delete', old.id, old.title, old.trigger_pattern, old.steps_json, old.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS procedural_playbooks_au AFTER UPDATE ON procedural_playbooks BEGIN
                    INSERT INTO procedural_playbooks_fts(procedural_playbooks_fts, rowid, title, trigger_pattern, steps_json, summary)
                    VALUES ('delete', old.id, old.title, old.trigger_pattern, old.steps_json, old.summary);
                    INSERT INTO procedural_playbooks_fts(rowid, title, trigger_pattern, steps_json, summary)
                    VALUES (new.id, new.title, new.trigger_pattern, new.steps_json, new.summary);
                END;

                CREATE TABLE IF NOT EXISTS entity_nodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    kind TEXT NOT NULL DEFAULT 'concept',
                    description TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    weight REAL NOT NULL DEFAULT 1.0,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_entity_nodes_weight
                    ON entity_nodes(weight DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS entity_edges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER NOT NULL REFERENCES entity_nodes(id) ON DELETE CASCADE,
                    target_id INTEGER NOT NULL REFERENCES entity_nodes(id) ON DELETE CASCADE,
                    relation TEXT NOT NULL,
                    evidence TEXT NOT NULL DEFAULT '',
                    weight REAL NOT NULL DEFAULT 1.0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source_id, target_id, relation)
                );
                CREATE INDEX IF NOT EXISTS idx_entity_edges_source ON entity_edges(source_id);
                CREATE INDEX IF NOT EXISTS idx_entity_edges_target ON entity_edges(target_id);
                """
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @staticmethod
    def _row_to_fix(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "error_signature": str(row["error_signature"]),
            "tool_name": str(row["tool_name"]),
            "workspace_scope": str(row["workspace_scope"]),
            "root_cause": str(row["root_cause"]),
            "winning_fix": str(row["winning_fix"]),
            "success_count": int(row["success_count"]),
            "last_seen_at": str(row["last_seen_at"]),
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def _row_to_playbook(row: sqlite3.Row) -> dict[str, Any]:
        raw_steps = str(row["steps_json"] or "[]")
        try:
            parsed_steps = json.loads(raw_steps)
            if not isinstance(parsed_steps, list):
                parsed_steps = [str(parsed_steps)]
        except Exception:
            parsed_steps = []
        return {
            "id": int(row["id"]),
            "title": str(row["title"]),
            "trigger_pattern": str(row["trigger_pattern"]),
            "workspace_scope": str(row["workspace_scope"]),
            "steps": [str(s) for s in parsed_steps],
            "steps_json": raw_steps,
            "summary": str(row["summary"]),
            "success_count": int(row["success_count"]),
            "avg_duration_ms": round(float(row["avg_duration_ms"] or 0.0), 2),
            "last_used_at": str(row["last_used_at"]),
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> dict[str, Any]:
        raw_meta = str(row["metadata_json"] or "{}")
        try:
            meta = json.loads(raw_meta)
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        return {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "kind": str(row["kind"]),
            "description": str(row["description"]),
            "metadata": meta,
            "weight": round(float(row["weight"] or 1.0), 3),
            "updated_at": str(row["updated_at"]),
        }

    @staticmethod
    def _row_to_edge(row: sqlite3.Row, name_map: dict[int, str] | None = None) -> dict[str, Any]:
        src_id = int(row["source_id"])
        tgt_id = int(row["target_id"])
        keys = row.keys()
        src_name = str(row["source_name"]) if "source_name" in keys else (name_map.get(src_id, "") if name_map else "")
        tgt_name = str(row["target_name"]) if "target_name" in keys else (name_map.get(tgt_id, "") if name_map else "")
        return {
            "id": int(row["id"]),
            "source_id": src_id,
            "target_id": tgt_id,
            "source": src_name,
            "target": tgt_name,
            "relation": str(row["relation"]),
            "evidence": str(row["evidence"]),
            "weight": round(float(row["weight"] or 1.0), 3),
            "updated_at": str(row["updated_at"]),
        }

    def record_error_fix(
        self,
        error_signature: str,
        winning_fix: str,
        *,
        tool_name: str = "",
        root_cause: str = "",
        workspace_scope: str = "global",
    ) -> dict[str, Any]:
        """Record a learned error->fix entry, deduplicating & incrementing success_count on matches."""
        sig = _normalize_error_signature(error_signature)
        fix = _clean_text(winning_fix, max_len=500)
        if not sig or not fix:
            raise ValueError("error_signature and winning_fix must be non-empty.")
        tool = _clean_text(tool_name, max_len=80)
        cause = _clean_text(root_cause, max_len=320)
        scope = _normalize_scope(workspace_scope)
        now = _utc_now_iso()

        with self._write_tx() as conn:
            existing = conn.execute(
                """
                SELECT * FROM learned_fixes
                WHERE LOWER(error_signature) = LOWER(?)
                  AND LOWER(tool_name) = LOWER(?)
                  AND LOWER(workspace_scope) = LOWER(?)
                LIMIT 1
                """,
                (sig, tool, scope),
            ).fetchone()
            if existing is not None:
                new_count = int(existing["success_count"]) + 1
                new_cause = cause or str(existing["root_cause"])
                conn.execute(
                    """
                    UPDATE learned_fixes
                    SET root_cause = ?, winning_fix = ?, success_count = ?, last_seen_at = ?
                    WHERE id = ?
                    """,
                    (new_cause, fix, new_count, now, int(existing["id"])),
                )
                row = conn.execute("SELECT * FROM learned_fixes WHERE id = ?", (int(existing["id"]),)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO learned_fixes (
                        error_signature, tool_name, workspace_scope, root_cause,
                        winning_fix, success_count, last_seen_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (sig, tool, scope, cause, fix, now, now),
                )
                row = conn.execute("SELECT * FROM learned_fixes WHERE id = ?", (int(cur.lastrowid),)).fetchone()

        result = self._row_to_fix(row)
        self._emit_event("experience.fix.recorded", {"fix": result})
        return result

    def record_playbook(
        self,
        title: str,
        trigger_pattern: str,
        steps: list[str],
        *,
        summary: str = "",
        workspace_scope: str = "global",
        duration_ms: float = 0.0,
    ) -> dict[str, Any]:
        """Record or reinforce a multi-step procedural playbook."""
        clean_title = _clean_text(title, max_len=160)
        clean_trigger = _clean_text(trigger_pattern, max_len=240)
        clean_steps = [_clean_text(s, max_len=240) for s in (steps or []) if str(s or "").strip()]
        if not clean_title or not clean_steps:
            raise ValueError("title and non-empty steps are required for record_playbook.")
        if not clean_trigger:
            clean_trigger = clean_title
        clean_summary = _clean_text(_SHADE_TAG_RE.sub("", str(summary or "")), max_len=360)
        scope = _normalize_scope(workspace_scope)
        steps_json = json.dumps(clean_steps, ensure_ascii=False)
        dur = max(0.0, float(duration_ms or 0.0))
        now = _utc_now_iso()

        with self._write_tx() as conn:
            existing = conn.execute(
                """
                SELECT * FROM procedural_playbooks
                WHERE LOWER(workspace_scope) = LOWER(?)
                  AND (LOWER(title) = LOWER(?) OR (LOWER(trigger_pattern) = LOWER(?) AND steps_json = ?))
                LIMIT 1
                """,
                (scope, clean_title, clean_trigger, steps_json),
            ).fetchone()
            if existing is not None:
                old_count = int(existing["success_count"])
                new_count = old_count + 1
                old_avg = float(existing["avg_duration_ms"] or 0.0)
                new_avg = ((old_avg * old_count) + dur) / new_count if dur > 0 else old_avg
                new_summary = clean_summary or str(existing["summary"])
                conn.execute(
                    """
                    UPDATE procedural_playbooks
                    SET trigger_pattern = ?, steps_json = ?, summary = ?,
                        success_count = ?, avg_duration_ms = ?, last_used_at = ?
                    WHERE id = ?
                    """,
                    (clean_trigger, steps_json, new_summary, new_count, new_avg, now, int(existing["id"])),
                )
                row = conn.execute("SELECT * FROM procedural_playbooks WHERE id = ?", (int(existing["id"]),)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO procedural_playbooks (
                        title, trigger_pattern, workspace_scope, steps_json,
                        summary, success_count, avg_duration_ms, last_used_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (clean_title, clean_trigger, scope, steps_json, clean_summary, dur, now, now),
                )
                row = conn.execute("SELECT * FROM procedural_playbooks WHERE id = ?", (int(cur.lastrowid),)).fetchone()

        result = self._row_to_playbook(row)
        self._emit_event("experience.playbook.recorded", {"playbook": result})
        return result

    def upsert_entity(
        self,
        name: str,
        *,
        kind: str = "concept",
        description: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert or reinforce an entity node in the knowledge graph."""
        clean_name = _clean_text(name, max_len=140)
        if not clean_name:
            raise ValueError("Entity name must not be empty.")
        clean_kind = _normalize_kind(kind)
        clean_desc = _clean_text(description, max_len=360)
        extra_meta = dict(metadata) if isinstance(metadata, dict) else {}
        now = _utc_now_iso()

        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM entity_nodes WHERE name = ? COLLATE NOCASE LIMIT 1",
                (clean_name,),
            ).fetchone()
            if existing is not None:
                try:
                    merged_meta = json.loads(str(existing["metadata_json"] or "{}"))
                    if not isinstance(merged_meta, dict):
                        merged_meta = {}
                except Exception:
                    merged_meta = {}
                merged_meta.update(extra_meta)
                existing_kind = str(existing["kind"] or "concept")
                eff_kind = clean_kind if (existing_kind == "concept" and clean_kind != "concept") else existing_kind
                eff_desc = clean_desc or str(existing["description"] or "")
                new_weight = float(existing["weight"] or 1.0) + 1.0
                conn.execute(
                    """
                    UPDATE entity_nodes
                    SET kind = ?, description = ?, metadata_json = ?, weight = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (eff_kind, eff_desc, json.dumps(merged_meta, ensure_ascii=False), new_weight, now, int(existing["id"])),
                )
                row = conn.execute("SELECT * FROM entity_nodes WHERE id = ?", (int(existing["id"]),)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO entity_nodes (name, kind, description, metadata_json, weight, updated_at)
                    VALUES (?, ?, ?, ?, 1.0, ?)
                    """,
                    (clean_name, clean_kind, clean_desc, json.dumps(extra_meta, ensure_ascii=False), now),
                )
                row = conn.execute("SELECT * FROM entity_nodes WHERE id = ?", (int(cur.lastrowid),)).fetchone()

        return self._row_to_node(row)

    def link_entities(
        self,
        source_name: str,
        relation: str,
        target_name: str,
        *,
        source_kind: str = "concept",
        target_kind: str = "concept",
        evidence: str = "",
    ) -> dict[str, Any]:
        """Upsert two entity nodes and connect/reinforce a directed relation edge between them."""
        src_node = self.upsert_entity(source_name, kind=source_kind)
        tgt_node = self.upsert_entity(target_name, kind=target_kind)
        rel = _normalize_relation(relation)
        clean_evidence = _clean_text(evidence, max_len=300)
        now = _utc_now_iso()

        with self._write_tx() as conn:
            existing = conn.execute(
                """
                SELECT * FROM entity_edges
                WHERE source_id = ? AND target_id = ? AND relation = ?
                LIMIT 1
                """,
                (src_node["id"], tgt_node["id"], rel),
            ).fetchone()
            if existing is not None:
                new_weight = float(existing["weight"] or 1.0) + 1.0
                eff_evidence = clean_evidence or str(existing["evidence"] or "")
                conn.execute(
                    """
                    UPDATE entity_edges
                    SET evidence = ?, weight = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (eff_evidence, new_weight, now, int(existing["id"])),
                )
                row = conn.execute(
                    """
                    SELECT e.*, s.name AS source_name, t.name AS target_name
                    FROM entity_edges e
                    JOIN entity_nodes s ON s.id = e.source_id
                    JOIN entity_nodes t ON t.id = e.target_id
                    WHERE e.id = ?
                    """,
                    (int(existing["id"]),),
                ).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO entity_edges (source_id, target_id, relation, evidence, weight, updated_at)
                    VALUES (?, ?, ?, ?, 1.0, ?)
                    """,
                    (src_node["id"], tgt_node["id"], rel, clean_evidence, now),
                )
                row = conn.execute(
                    """
                    SELECT e.*, s.name AS source_name, t.name AS target_name
                    FROM entity_edges e
                    JOIN entity_nodes s ON s.id = e.source_id
                    JOIN entity_nodes t ON t.id = e.target_id
                    WHERE e.id = ?
                    """,
                    (int(cur.lastrowid),),
                ).fetchone()

        edge = self._row_to_edge(row)
        self._emit_event("experience.graph.updated", {"edge": edge})
        return edge

    def distill_turn_experience(
        self,
        user_text: str,
        tool_traces: list[dict[str, Any]],
        final_reply: str,
        *,
        workspace_scope: str = "global",
    ) -> dict[str, Any]:
        """Fast zero-LLM heuristic distiller extracting error->fixes, playbooks, and graph entities."""
        scope = _normalize_scope(workspace_scope)
        traces = [t for t in (tool_traces or []) if isinstance(t, dict)]
        clean_reply_text = _SHADE_TAG_RE.sub("", str(final_reply or ""))
        if _CELESTIA_THEATER_RE.search(str(user_text or "")) or (
            traces and all(_trace_name(t).lower() in _CELESTIA_ONLY_TOOLS for t in traces if _trace_name(t))
            and any(_trace_name(t) for t in traces)
        ):
            return {"fixes": [], "playbooks": [], "entities": [], "edges": [], "skipped": "epistemic_quarantine"}
        fixes_recorded: list[dict[str, Any]] = []
        playbooks_recorded: list[dict[str, Any]] = []
        entities_upserted: list[dict[str, Any]] = []
        edges_linked: list[dict[str, Any]] = []

        # (a) Detect failed tool call followed by successful retry/recovery
        pending_failures: list[tuple[int, dict[str, Any]]] = []
        for idx, tr in enumerate(traces):
            tname = _trace_name(tr)
            if not tname:
                continue
            ok = _trace_ok(tr)
            if not ok:
                err = _trace_error(tr)
                if err:
                    pending_failures.append((idx, tr))
                continue

            # Successful trace: resolve matching earlier failures (same tool or immediate recovery)
            resolved_indices: list[int] = []
            for p_idx, (fail_pos, fail_tr) in enumerate(pending_failures):
                fail_tool = _trace_name(fail_tr)
                if fail_tool != tname and (idx - fail_pos) > 3:
                    continue
                err_sig = _normalize_error_signature(_trace_error(fail_tr))
                if not err_sig:
                    continue
                intervening = [
                    _trace_name(traces[k])
                    for k in range(fail_pos + 1, idx)
                    if _trace_name(traces[k]) and _trace_ok(traces[k])
                ]
                succ_args = _summarize_args(tr.get("args", tr.get("arguments", tr.get("args_preview"))))
                fail_args = _summarize_args(fail_tr.get("args", fail_tr.get("arguments", fail_tr.get("args_preview"))))
                fix_parts: list[str] = []
                if intervening:
                    fix_parts.append("Run " + " -> ".join(intervening[:3]))
                if succ_args:
                    fix_parts.append(f"Use {tname}({succ_args})")
                else:
                    fix_parts.append(f"Retry {tname} successfully")
                winning_fix = "; ".join(fix_parts)
                root_cause = f"Failed args: {fail_args}" if fail_args and fail_args != succ_args else ""
                rec = self.record_error_fix(
                    err_sig,
                    winning_fix,
                    tool_name=fail_tool,
                    root_cause=root_cause,
                    workspace_scope=scope,
                )
                fixes_recorded.append(rec)
                self._recovery_trace_buffer.append(
                    {"error": _trace_error(fail_tr), "fix_steps": list(fix_parts), "succeeded": True}
                )
                resolved_indices.append(p_idx)
            for p_idx in reversed(resolved_indices):
                pending_failures.pop(p_idx)

        if fixes_recorded:
            distilled = self._playbook_distiller.distill(
                list(self._recovery_trace_buffer), min_occurrences=2
            )
            for pb in distilled:
                playbooks_recorded.append(
                    self.record_playbook(
                        title=pb["title"],
                        trigger_pattern=pb["trigger_pattern"],
                        steps=pb["steps"],
                        summary=f"Verified causal playbook ({pb['occurrences']}x): {pb['error_signature']}",
                        workspace_scope=scope,
                    )
                )

        # (b) Detect successful multi-step procedural playbook (>= 2 successful tool calls)
        ok_traces = [tr for tr in traces if _trace_name(tr) and _trace_ok(tr)]
        if len(ok_traces) >= 2:
            steps: list[str] = []
            total_dur = 0.0
            for tr in ok_traces[:10]:
                tname = _trace_name(tr)
                s_args = _summarize_args(tr.get("args", tr.get("arguments", tr.get("args_preview"))), max_len=90)
                steps.append(f"{tname}({s_args})" if s_args else tname)
                total_dur += _trace_duration_ms(tr)
            trigger_tokens = _extract_tokens(user_text, max_tokens=8)
            trigger_pattern = " ".join(trigger_tokens) if trigger_tokens else _clean_text(user_text, max_len=120)
            clean_title = _clean_text(user_text, max_len=84) or (" -> ".join(_trace_name(t) for t in ok_traces[:4]))
            summary = _clean_text(clean_reply_text, max_len=240)
            pb = self.record_playbook(
                title=clean_title,
                trigger_pattern=trigger_pattern,
                steps=steps,
                summary=summary,
                workspace_scope=scope,
                duration_ms=total_dur,
            )
            playbooks_recorded.append(pb)

        # (c) Extract entities (project, files, repos, tools, services, decisions) and link them
        combined_text = "\n".join(
            part
            for part in (
                str(user_text or ""),
                clean_reply_text,
                " ".join(_summarize_args(tr.get("args", tr.get("arguments", tr.get("args_preview"))), max_len=160) for tr in traces[:8]),
            )
            if part
        )

        anchor_name = ""
        anchor_kind = "project"
        if scope != "global":
            anchor_name = Path(scope).name or scope
            entities_upserted.append(
                self.upsert_entity(anchor_name, kind="project", description=f"Workspace {scope}")
            )

        extracted: list[tuple[str, str]] = []
        seen_names: set[str] = set()

        def _add_entity(name: str, kind: str) -> None:
            clean = _clean_text(name, max_len=120)
            low = clean.casefold()
            if (
                not clean
                or len(clean) < 2
                or low in seen_names
                or low == anchor_name.casefold()
                or low in _NOISE_ENTITIES
                or low in _CELESTIA_ONLY_TOOLS
                or _EPHEMERAL_ID_RE.match(clean)
            ):
                return
            seen_names.add(low)
            extracted.append((clean, kind))

        # Files mentioned
        for m in _FILE_PATH_RE.finditer(combined_text):
            _add_entity(m.group(1).replace("\\", "/"), "file")
        if len(extracted) < 4:
            for m in _ROOT_FILE_RE.finditer(combined_text):
                _add_entity(m.group(1), "file")

        # Repos mentioned
        for m in _GITHUB_REPO_RE.finditer(combined_text):
            _add_entity(m.group(1).rstrip("."), "repo")

        # Tools used
        for tr in ok_traces[:6]:
            tname = _trace_name(tr)
            if tname:
                _add_entity(tname, "tool")

        # Known services / technologies
        low_text = combined_text.casefold()
        for tech, tkind in _KNOWN_SERVICES.items():
            if re.search(rf"\b{re.escape(tech)}\b", low_text):
                _add_entity(tech, tkind)

        # Backticked technical identifiers (classes/modules/symbols)
        for m in _BACKTICK_IDENT_RE.finditer(combined_text):
            ident = m.group(1)
            if "/" in ident or "." in ident:
                continue
            _add_entity(ident, "concept")

        # Explicit decisions
        for m in _DECISION_RE.finditer(combined_text):
            dec = _clean_text(m.group(1).rstrip(".,;:!?"), max_len=80)
            if len(dec) >= 4:
                _add_entity(dec, "decision")

        extracted = extracted[:14]
        evidence = _clean_text(user_text or final_reply, max_len=180)
        for ename, ekind in extracted:
            entities_upserted.append(self.upsert_entity(ename, kind=ekind))

        if anchor_name:
            for ename, ekind in extracted[:10]:
                rel = {
                    "file": "contains_file",
                    "tool": "uses_tool",
                    "repo": "tracks_repo",
                    "decision": "recorded_decision",
                    "service": "integrates_with",
                }.get(ekind, "related_to")
                edges_linked.append(
                    self.link_entities(
                        anchor_name,
                        rel,
                        ename,
                        source_kind=anchor_kind,
                        target_kind=ekind,
                        evidence=evidence,
                    )
                )
        elif len(extracted) >= 2:
            primary_name, primary_kind = extracted[0]
            for ename, ekind in extracted[1:7]:
                rel = "uses_tool" if ekind == "tool" else ("touches_file" if ekind == "file" else "related_to")
                edges_linked.append(
                    self.link_entities(
                        primary_name,
                        rel,
                        ename,
                        source_kind=primary_kind,
                        target_kind=ekind,
                        evidence=evidence,
                    )
                )

        # Link tools to files they operated on in this turn
        tool_entities = [(n, k) for n, k in extracted if k == "tool"]
        file_entities = [(n, k) for n, k in extracted if k == "file"]
        for tname, _tk in tool_entities[:3]:
            for fname, _fk in file_entities[:3]:
                edges_linked.append(
                    self.link_entities(
                        tname,
                        "operated_on",
                        fname,
                        source_kind="tool",
                        target_kind="file",
                        evidence=evidence,
                    )
                )

        return {
            "fixes": fixes_recorded,
            "playbooks": playbooks_recorded,
            "entities": entities_upserted,
            "edges": edges_linked,
        }

    def traverse_graph(
        self,
        seed_terms: list[str],
        *,
        max_hops: int = 2,
        max_nodes: int = 25,
    ) -> dict[str, Any]:
        """2-hop (configurable) bidirectional BFS over the entity knowledge graph."""
        clean_seeds = [str(s).strip() for s in (seed_terms or []) if str(s or "").strip()]
        eff_hops = max(0, min(4, int(max_hops)))
        eff_max = max(1, min(200, int(max_nodes)))
        if not clean_seeds:
            return {"nodes": [], "edges": []}

        with self._lock:
            conn = self._require_conn()
            seed_rows: list[sqlite3.Row] = []
            seen_ids: set[int] = set()

            # 1. Exact case-insensitive matches first
            for term in clean_seeds:
                r = conn.execute(
                    "SELECT * FROM entity_nodes WHERE name = ? COLLATE NOCASE LIMIT 1",
                    (term,),
                ).fetchone()
                if r is not None and int(r["id"]) not in seen_ids:
                    seen_ids.add(int(r["id"]))
                    seed_rows.append(r)

            # 2. Substring matches on name/description for remaining terms
            if len(seed_rows) < eff_max:
                for term in clean_seeds:
                    if len(term) < 2:
                        continue
                    pat = f"%{term}%"
                    rows = conn.execute(
                        """
                        SELECT * FROM entity_nodes
                        WHERE name LIKE ? COLLATE NOCASE OR description LIKE ? COLLATE NOCASE
                        ORDER BY weight DESC, updated_at DESC
                        LIMIT 8
                        """,
                        (pat, pat),
                    ).fetchall()
                    for r in rows:
                        nid = int(r["id"])
                        if nid not in seen_ids:
                            seen_ids.add(nid)
                            seed_rows.append(r)
                        if len(seed_rows) >= eff_max:
                            break
                    if len(seed_rows) >= eff_max:
                        break

            if not seed_rows:
                return {"nodes": [], "edges": []}

            node_map: dict[int, dict[str, Any]] = {}
            queue: deque[tuple[int, int]] = deque()
            for r in seed_rows[:eff_max]:
                nd = self._row_to_node(r)
                node_map[nd["id"]] = nd
                queue.append((nd["id"], 0))

            # Bidirectional BFS up to eff_hops
            while queue and len(node_map) < eff_max:
                cur_id, depth = queue.popleft()
                if depth >= eff_hops:
                    continue
                neighbors = conn.execute(
                    """
                    SELECT CASE WHEN source_id = ? THEN target_id ELSE source_id END AS nbr_id,
                           weight
                    FROM entity_edges
                    WHERE source_id = ? OR target_id = ?
                    ORDER BY weight DESC, updated_at DESC
                    LIMIT 20
                    """,
                    (cur_id, cur_id, cur_id),
                ).fetchall()
                new_ids = [int(n["nbr_id"]) for n in neighbors if int(n["nbr_id"]) not in node_map]
                if not new_ids:
                    continue
                room = eff_max - len(node_map)
                fetch_ids = new_ids[:room]
                placeholders = ",".join("?" for _ in fetch_ids)
                nbr_rows = conn.execute(
                    f"SELECT * FROM entity_nodes WHERE id IN ({placeholders})",
                    fetch_ids,
                ).fetchall()
                for nr in nbr_rows:
                    nd = self._row_to_node(nr)
                    node_map[nd["id"]] = nd
                    queue.append((nd["id"], depth + 1))

            all_ids = list(node_map.keys())
            placeholders = ",".join("?" for _ in all_ids)
            edge_rows = conn.execute(
                f"""
                SELECT e.*, s.name AS source_name, t.name AS target_name
                FROM entity_edges e
                JOIN entity_nodes s ON s.id = e.source_id
                JOIN entity_nodes t ON t.id = e.target_id
                WHERE e.source_id IN ({placeholders}) AND e.target_id IN ({placeholders})
                ORDER BY e.weight DESC, e.updated_at DESC
                """,
                [*all_ids, *all_ids],
            ).fetchall()

        nodes = sorted(node_map.values(), key=lambda n: (n["weight"], n["updated_at"]), reverse=True)
        edges = [self._row_to_edge(er) for er in edge_rows]
        return {"nodes": nodes, "edges": edges}

    def query_experience(
        self,
        query: str,
        *,
        workspace_scope: str | None = None,
        limit: int = 6,
    ) -> dict[str, Any]:
        """Search learned error fixes, procedural playbooks, and the 2-hop entity graph."""
        raw_q = str(query or "").strip()
        eff_limit = max(1, min(30, int(limit)))
        if not raw_q:
            return {"query": "", "fixes": [], "playbooks": [], "graph": {"nodes": [], "edges": []}}

        norm_scope = _normalize_scope(workspace_scope) if workspace_scope else None
        tokens = _extract_tokens(raw_q, max_tokens=10)
        quoted = [_fts_quote(t) for t in tokens if _fts_quote(t)]

        fixes: list[dict[str, Any]] = []
        playbooks: list[dict[str, Any]] = []

        with self._lock:
            conn = self._require_conn()

            # 1. Search learned_fixes (FTS5 AND -> OR -> LIKE fallback)
            fix_rows: list[sqlite3.Row] = []
            seen_fix_ids: set[int] = set()
            if quoted:
                exprs = ([" AND ".join(quoted[:5])] if len(quoted) >= 2 else []) + [" OR ".join(quoted)]
                for expr in exprs:
                    try:
                        rows = conn.execute(
                            """
                            SELECT f.*, bm25(learned_fixes_fts) AS rank_score
                            FROM learned_fixes_fts
                            JOIN learned_fixes f ON f.id = learned_fixes_fts.rowid
                            WHERE learned_fixes_fts MATCH ?
                            ORDER BY rank_score ASC, f.success_count DESC, f.last_seen_at DESC
                            LIMIT ?
                            """,
                            (expr, eff_limit * 3),
                        ).fetchall()
                        for r in rows:
                            fid = int(r["id"])
                            if fid not in seen_fix_ids:
                                seen_fix_ids.add(fid)
                                fix_rows.append(r)
                    except sqlite3.OperationalError:
                        pass
            if not fix_rows:
                like_terms = tokens[:4] or [raw_q]
                for term in like_terms:
                    pat = f"%{term}%"
                    rows = conn.execute(
                        """
                        SELECT * FROM learned_fixes
                        WHERE error_signature LIKE ? COLLATE NOCASE
                           OR winning_fix LIKE ? COLLATE NOCASE
                           OR tool_name LIKE ? COLLATE NOCASE
                           OR root_cause LIKE ? COLLATE NOCASE
                        ORDER BY success_count DESC, last_seen_at DESC
                        LIMIT ?
                        """,
                        (pat, pat, pat, pat, eff_limit * 2),
                    ).fetchall()
                    for r in rows:
                        fid = int(r["id"])
                        if fid not in seen_fix_ids:
                            seen_fix_ids.add(fid)
                            fix_rows.append(r)

            def _fix_sort_key(row: sqlite3.Row) -> tuple[int, int, str]:
                scope_boost = 1 if (norm_scope and str(row["workspace_scope"]).casefold() == norm_scope.casefold()) else 0
                return (scope_boost, int(row["success_count"]), str(row["last_seen_at"]))

            fix_rows.sort(key=_fix_sort_key, reverse=True)
            fixes = [self._row_to_fix(r) for r in fix_rows[:eff_limit]]

            # 2. Search procedural_playbooks (FTS5 AND -> OR -> LIKE fallback)
            pb_rows: list[sqlite3.Row] = []
            seen_pb_ids: set[int] = set()
            if quoted:
                exprs = ([" AND ".join(quoted[:5])] if len(quoted) >= 2 else []) + [" OR ".join(quoted)]
                for expr in exprs:
                    try:
                        rows = conn.execute(
                            """
                            SELECT p.*, bm25(procedural_playbooks_fts) AS rank_score
                            FROM procedural_playbooks_fts
                            JOIN procedural_playbooks p ON p.id = procedural_playbooks_fts.rowid
                            WHERE procedural_playbooks_fts MATCH ?
                            ORDER BY rank_score ASC, p.success_count DESC, p.last_used_at DESC
                            LIMIT ?
                            """,
                            (expr, eff_limit * 3),
                        ).fetchall()
                        for r in rows:
                            pid = int(r["id"])
                            if pid not in seen_pb_ids:
                                seen_pb_ids.add(pid)
                                pb_rows.append(r)
                    except sqlite3.OperationalError:
                        pass
            if not pb_rows:
                like_terms = tokens[:4] or [raw_q]
                for term in like_terms:
                    pat = f"%{term}%"
                    rows = conn.execute(
                        """
                        SELECT * FROM procedural_playbooks
                        WHERE title LIKE ? COLLATE NOCASE
                           OR trigger_pattern LIKE ? COLLATE NOCASE
                           OR summary LIKE ? COLLATE NOCASE
                           OR steps_json LIKE ? COLLATE NOCASE
                        ORDER BY success_count DESC, last_used_at DESC
                        LIMIT ?
                        """,
                        (pat, pat, pat, pat, eff_limit * 2),
                    ).fetchall()
                    for r in rows:
                        pid = int(r["id"])
                        if pid not in seen_pb_ids:
                            seen_pb_ids.add(pid)
                            pb_rows.append(r)

            def _pb_sort_key(row: sqlite3.Row) -> tuple[int, int, str]:
                scope_boost = 1 if (norm_scope and str(row["workspace_scope"]).casefold() == norm_scope.casefold()) else 0
                return (scope_boost, int(row["success_count"]), str(row["last_used_at"]))

            pb_rows.sort(key=_pb_sort_key, reverse=True)
            playbooks = [self._row_to_playbook(r) for r in pb_rows[:eff_limit]]

        # 3. Traverse entity knowledge graph
        seed_terms = [raw_q, *tokens]
        if norm_scope and norm_scope != "global":
            seed_terms.append(Path(norm_scope).name)
        graph = self.traverse_graph(seed_terms, max_hops=2, max_nodes=max(12, eff_limit * 3))
        return {
            "query": raw_q,
            "fixes": fixes,
            "playbooks": playbooks,
            "graph": graph,
        }

    def get_turn_context_block(
        self,
        user_text: str,
        *,
        workspace_scope: str | None = None,
        max_chars: int = 1400,
    ) -> str:
        """Build a compact `[LEARNED EXPERIENCE & GRAPH]` context block for Turn-0 prompt injection."""
        res = self.query_experience(user_text, workspace_scope=workspace_scope, limit=4)
        fixes = res["fixes"]
        playbooks = res["playbooks"]
        graph = res["graph"]
        nodes = graph.get("nodes") or []
        edges = graph.get("edges") or []

        if not fixes and not playbooks and not nodes:
            return ""

        lines: list[str] = ["[LEARNED EXPERIENCE & GRAPH]"]
        if fixes:
            lines.append("Learned Error Fixes:")
            for fx in fixes[:3]:
                tool_tag = f"[{fx['tool_name']}] " if fx["tool_name"] else ""
                lines.append(
                    f"- {tool_tag}{fx['error_signature']} -> {fx['winning_fix']} (verified x{fx['success_count']})"
                )
        if playbooks:
            lines.append("Procedural Playbooks:")
            for pb in playbooks[:3]:
                chain = " -> ".join(pb["steps"][:5])
                lines.append(f"- {pb['title']}: {chain} (x{pb['success_count']})")
        if edges:
            lines.append("Entity Graph Relations:")
            for ed in edges[:6]:
                ev = f" ({ed['evidence']})" if ed["evidence"] else ""
                lines.append(f"- {ed['source']} --[{ed['relation']}]--> {ed['target']}{ev}")
        elif nodes:
            lines.append("Known Entities:")
            for nd in nodes[:5]:
                desc = f": {nd['description']}" if nd["description"] else ""
                lines.append(f"- {nd['name']} [{nd['kind']}]{desc}")

        block = "\n".join(lines).strip()
        if len(block) > max_chars:
            block = block[: max(64, max_chars - 3)].rstrip() + "..."
        return block

    def list_fixes(self, limit: int = 40) -> list[dict[str, Any]]:
        eff = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM learned_fixes
                ORDER BY success_count DESC, last_seen_at DESC, id DESC
                LIMIT ?
                """,
                (eff,),
            ).fetchall()
        return [self._row_to_fix(r) for r in rows]

    def list_playbooks(self, limit: int = 40) -> list[dict[str, Any]]:
        eff = max(1, min(200, int(limit)))
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT * FROM procedural_playbooks
                ORDER BY success_count DESC, last_used_at DESC, id DESC
                LIMIT ?
                """,
                (eff,),
            ).fetchall()
        return [self._row_to_playbook(r) for r in rows]

    def get_graph_snapshot(self, limit_nodes: int = 60) -> dict[str, Any]:
        """Return nodes, edges, and global stats for the interactive Workbench Graph UI."""
        eff_limit = max(1, min(300, int(limit_nodes)))
        with self._lock:
            conn = self._require_conn()
            total_fixes = int(conn.execute("SELECT COUNT(*) FROM learned_fixes").fetchone()[0])
            total_playbooks = int(conn.execute("SELECT COUNT(*) FROM procedural_playbooks").fetchone()[0])
            total_nodes = int(conn.execute("SELECT COUNT(*) FROM entity_nodes").fetchone()[0])
            total_edges = int(conn.execute("SELECT COUNT(*) FROM entity_edges").fetchone()[0])

            node_rows = conn.execute(
                """
                SELECT * FROM entity_nodes
                ORDER BY weight DESC, updated_at DESC, id DESC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
            nodes = [self._row_to_node(r) for r in node_rows]
            edges: list[dict[str, Any]] = []
            if nodes:
                ids = [n["id"] for n in nodes]
                placeholders = ",".join("?" for _ in ids)
                edge_rows = conn.execute(
                    f"""
                    SELECT e.*, s.name AS source_name, t.name AS target_name
                    FROM entity_edges e
                    JOIN entity_nodes s ON s.id = e.source_id
                    JOIN entity_nodes t ON t.id = e.target_id
                    WHERE e.source_id IN ({placeholders}) AND e.target_id IN ({placeholders})
                    ORDER BY e.weight DESC, e.updated_at DESC
                    """,
                    [*ids, *ids],
                ).fetchall()
                edges = [self._row_to_edge(r) for r in edge_rows]

        return {
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "total_fixes": total_fixes,
                "total_playbooks": total_playbooks,
                "total_nodes": total_nodes,
                "total_edges": total_edges,
            },
        }


def register_learning_tools(registry: ToolRegistry, engine: ExperienceEngine) -> None:
    """Register `experience_query` and `experience_record` tools on `registry`."""

    async def _handle_experience_query(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult(ok=False, error="query must not be empty.")
        raw_ws = args.get("workspace")
        ws_scope = str(raw_ws).strip() if raw_ws else (str(getattr(ctx, "active_workspace_path", "") or "").strip() or None)
        try:
            limit = max(1, min(20, int(args.get("limit", 6) or 6)))
        except (TypeError, ValueError):
            limit = 6
        result = await asyncio.to_thread(engine.query_experience, query, workspace_scope=ws_scope, limit=limit)
        return ToolResult(ok=True, output=json.dumps({"ok": True, **result}, ensure_ascii=False))

    async def _handle_experience_record(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        kind = str(args.get("kind") or "").strip().lower()
        raw_ws = args.get("workspace")
        ws_scope = str(raw_ws).strip() if raw_ws else (str(getattr(ctx, "active_workspace_path", "") or "").strip() or "global")

        if kind == "fix":
            sig = str(args.get("error_signature") or "").strip()
            fix = str(args.get("winning_fix") or "").strip()
            if not sig or not fix:
                return ToolResult(ok=False, error="error_signature and winning_fix are required for kind='fix'.")
            rec = await asyncio.to_thread(
                engine.record_error_fix,
                sig,
                fix,
                tool_name=str(args.get("tool_name") or ""),
                root_cause=str(args.get("root_cause") or ""),
                workspace_scope=ws_scope,
            )
            return ToolResult(ok=True, output=json.dumps({"ok": True, "kind": "fix", "record": rec}, ensure_ascii=False))

        if kind == "playbook":
            title = str(args.get("title") or "").strip()
            trigger = str(args.get("trigger_pattern") or title).strip()
            raw_steps = args.get("steps")
            steps = [str(s).strip() for s in raw_steps if str(s).strip()] if isinstance(raw_steps, list) else []
            if not title or not steps:
                return ToolResult(ok=False, error="title and non-empty steps list are required for kind='playbook'.")
            try:
                dur = float(args.get("duration_ms", 0) or 0)
            except (TypeError, ValueError):
                dur = 0.0
            rec = await asyncio.to_thread(
                engine.record_playbook,
                title,
                trigger,
                steps,
                summary=str(args.get("summary") or ""),
                workspace_scope=ws_scope,
                duration_ms=dur,
            )
            return ToolResult(ok=True, output=json.dumps({"ok": True, "kind": "playbook", "record": rec}, ensure_ascii=False))

        if kind == "link":
            src = str(args.get("source") or "").strip()
            rel = str(args.get("relation") or "").strip()
            tgt = str(args.get("target") or "").strip()
            if not src or not rel or not tgt:
                return ToolResult(ok=False, error="source, relation, and target are required for kind='link'.")
            edge = await asyncio.to_thread(
                engine.link_entities,
                src,
                rel,
                tgt,
                source_kind=str(args.get("source_kind") or "concept"),
                target_kind=str(args.get("target_kind") or "concept"),
                evidence=str(args.get("evidence") or ""),
            )
            return ToolResult(ok=True, output=json.dumps({"ok": True, "kind": "link", "record": edge}, ensure_ascii=False))

        if kind == "playbook_replay":
            pb_id = str(args.get("playbook_id") or "").strip()
            if not pb_id or "succeeded" not in args:
                return ToolResult(ok=False, error="playbook_id and succeeded are required for kind='playbook_replay'.")
            succeeded = bool(args.get("succeeded"))

            def _apply_replay() -> tuple[dict[str, Any] | None, int]:
                upd = engine._playbook_distiller.record_replay_outcome(pb_id, succeeded=succeeded)
                if upd is not None and not upd["active"]:
                    with engine._write_tx() as conn:
                        conn.execute(
                            "DELETE FROM procedural_playbooks WHERE LOWER(title) = LOWER(?)",
                            (upd["title"],),
                        )
                    engine._emit_event("experience.playbook.evicted", {"playbook": upd})
                return upd, len(engine._playbook_distiller.active_playbooks())

            updated, active_count = await asyncio.to_thread(_apply_replay)
            return ToolResult(
                ok=True,
                output=json.dumps(
                    {"ok": True, "kind": "playbook_replay", "updated": updated, "active_count": active_count},
                    ensure_ascii=False,
                ),
            )

        if kind == "distill_playbooks":
            raw_traces = args.get("traces")
            traces = [t for t in raw_traces if isinstance(t, dict)] if isinstance(raw_traces, list) else []
            try:
                min_occ = max(1, int(args.get("min_occurrences", 2) or 2))
            except (TypeError, ValueError):
                min_occ = 2
            dry_run = bool(args.get("dry_run"))

            def _run_distill() -> list[dict[str, Any]]:
                if dry_run:
                    return distill_verified_playbooks(traces, min_occurrences=min_occ)
                items = engine._playbook_distiller.distill(traces, min_occurrences=min_occ)
                for pb in items:
                    engine.record_playbook(
                        title=pb["title"],
                        trigger_pattern=pb["trigger_pattern"],
                        steps=pb["steps"],
                        summary=f"Verified causal playbook ({pb['occurrences']}x): {pb['error_signature']}",
                        workspace_scope=ws_scope,
                    )
                return items

            playbooks = await asyncio.to_thread(_run_distill)
            return ToolResult(
                ok=True,
                output=json.dumps(
                    {"ok": True, "kind": "distill_playbooks", "playbooks": playbooks, "dry_run": dry_run},
                    ensure_ascii=False,
                ),
            )

        return ToolResult(
            ok=False,
            error=f"Unsupported kind {kind!r}. Use 'fix', 'playbook', 'link', 'playbook_replay', or 'distill_playbooks'.",
        )

    registry.register(
        ToolSpec(
            name="experience_query",
            description=(
                "Query Kiri's self-learning procedural memory (past error->fix recipes, proven multi-step playbooks) "
                "and 2-hop entity knowledge graph for relevant context."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Problem, error, workflow, or entity to look up."},
                    "workspace": {"type": "string", "description": "Optional workspace path to prioritize."},
                    "limit": {"type": "integer", "description": "Max fixes/playbooks to return (1-20, default 6)."},
                },
                "required": ["query"],
            },
            handler=_handle_experience_query,
            tier=ToolTier.READ_ONLY,
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="experience_record",
            description=(
                "Persist a learned error fix (kind='fix'), reusable procedural playbook (kind='playbook'), "
                "or entity graph relation (kind='link') into Kiri's experience graph."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["fix", "playbook", "link", "playbook_replay", "distill_playbooks"],
                        "description": "Type of experience record to persist.",
                    },
                    "playbook_id": {"type": "string", "description": "Distilled playbook id (kind='playbook_replay')."},
                    "succeeded": {"type": "boolean", "description": "Replay success flag (kind='playbook_replay')."},
                    "traces": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Recovery traces to distill (kind='distill_playbooks').",
                    },
                    "min_occurrences": {"type": "integer", "description": "Minimum cluster size (kind='distill_playbooks')."},
                    "dry_run": {"type": "boolean", "description": "Preview distilled playbooks without persisting."},
                    "error_signature": {"type": "string", "description": "Error message/signature (kind='fix')."},
                    "winning_fix": {"type": "string", "description": "Fix that resolved the error (kind='fix')."},
                    "tool_name": {"type": "string", "description": "Optional tool name associated with the fix."},
                    "root_cause": {"type": "string", "description": "Optional root cause notes."},
                    "title": {"type": "string", "description": "Playbook title (kind='playbook')."},
                    "trigger_pattern": {"type": "string", "description": "Keywords/pattern that triggers the playbook."},
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered steps for the playbook (kind='playbook').",
                    },
                    "summary": {"type": "string", "description": "Short playbook outcome summary."},
                    "duration_ms": {"type": "number", "description": "Optional execution duration in ms."},
                    "source": {"type": "string", "description": "Source entity name (kind='link')."},
                    "relation": {"type": "string", "description": "Directed relation label (kind='link')."},
                    "target": {"type": "string", "description": "Target entity name (kind='link')."},
                    "source_kind": {"type": "string", "description": "Entity kind for source node."},
                    "target_kind": {"type": "string", "description": "Entity kind for target node."},
                    "evidence": {"type": "string", "description": "Short evidence string for the link."},
                    "workspace": {"type": "string", "description": "Optional workspace scope."},
                },
                "required": ["kind"],
            },
            handler=_handle_experience_record,
            tier=ToolTier.SAFE_WRITE,
            worker_allowed=True,
        )
    )
