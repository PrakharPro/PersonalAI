from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
from typing import Any, Iterator, Mapping, Sequence
import uuid

from core.synapses.council_foresight_synapse import council_foresight_synapse
from core.synapses.foresight_indexer_synapse import foresight_indexer_synapse
from core.synapses.venv_foresight_prune_synapse import venv_foresight_prune_synapse
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from plugins.senses.semantic_clipboard import ForesightClipboardAdapter, SemanticClipboardSense

logger = logging.getLogger("kiri.foresight")

DEFAULT_FORESIGHT_DB_PATH = Path("data/foresight.db")

DEFAULT_WEIGHT = 1.0
MIN_WEIGHT = 0.25
MAX_WEIGHT = 1.80

_ERROR_PATTERNS = re.compile(
    r"(Traceback \(most recent call last\)|[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception):|FAILED\s+tests/|"
    r"AssertionError|ModuleNotFoundError|ImportError|SyntaxError|TypeError|ValueError|OperationalError|"
    r"Command exited with code [1-9]|exit code [1-9])",
    re.IGNORECASE,
)
_FILE_REF_RE = re.compile(r"([\w.-]+[/\\][\w.-]+\.(?:py|ts|tsx|js|jsx|rs|go|md|json|toml))", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_text(value: Any, *, max_len: int = 240) -> str:
    txt = _WS_RE.sub(" ", str(value or "").strip())
    if len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt


def _norm_ws(path: Path | str | None) -> str:
    if not path:
        return ""
    try:
        p = Path(path)
        return str(p.resolve()) if p.exists() else str(p)
    except OSError:
        return str(path).strip()


def _extract_error_headline(text: str) -> str:
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if _ERROR_PATTERNS.search(ln):
            return _clean_text(ln, max_len=140)
    return _clean_text(lines[-1] if lines else text, max_len=140)


def _git_dirty_files(workspace_path: str) -> list[tuple[str, str]]:
    """Fast non-blocking `git status --porcelain` check returning [(status_code, rel_path), ...]."""
    if not workspace_path:
        return []
    ws = Path(workspace_path)
    if not ws.exists() or not ws.is_dir():
        return []
    if not (ws / ".git").exists():
        # Avoid walking up into an accidental parent/home `.git` repository
        try:
            top = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if top.returncode != 0 or not top.stdout.strip():
                return []
            top_path = Path(top.stdout.strip()).resolve()
            if top_path == Path.home().resolve() and ws.resolve() != top_path:
                return []
            # Only consider nested subdirs up to 2 levels below repo root
            rel_depth = len(ws.resolve().relative_to(top_path).parts)
            if rel_depth > 2:
                return []
        except Exception:
            return []
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(ws),
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    out: list[tuple[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        code = raw_line[:2].strip() or "M"
        rel = raw_line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel:
            out.append((code, rel))
    return out


class ForesightEngine:
    """Predictive Neural Foresight engine synthesizing multi-signal context with learned user weights."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_FORESIGHT_DB_PATH,
        *,
        bus: Any = None,
        clipboard_adapter: ForesightClipboardAdapter | None = None,
    ) -> None:
        self.db_path: Path | str = ":memory:" if str(db_path) == ":memory:" else Path(db_path)
        self._bus = bus
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._last_prewarm: dict[str, Any] | None = None
        self._last_council_review: dict[str, Any] | None = None
        self._last_venv_prune: dict[str, Any] | None = None
        self._clipboard_adapter: ForesightClipboardAdapter = (
            clipboard_adapter if clipboard_adapter is not None else ForesightClipboardAdapter(bus=bus)
        )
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

    def initialize(self) -> None:
        with self._lock:
            conn = self._require_conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS foresight_weights (
                    action_kind TEXT PRIMARY KEY,
                    weight REAL NOT NULL DEFAULT 1.0,
                    accepted INTEGER NOT NULL DEFAULT 0,
                    dismissed INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS foresight_history (
                    id TEXT PRIMARY KEY,
                    action_kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    rationale TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    signals_json TEXT NOT NULL DEFAULT '[]',
                    prompt_payload TEXT NOT NULL DEFAULT '',
                    route_hint TEXT NOT NULL DEFAULT 'chat',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    feedback TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_foresight_history_created
                    ON foresight_history(created_at DESC);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._clipboard_adapter.close()
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def _emit_event(self, topic: str, payload: dict[str, Any], *, bus: Any = None) -> None:
        target_bus = bus if bus is not None else self._bus
        if target_bus is None:
            return
        try:
            from core.bus import Event, Priority

            target_bus.emit_nowait(
                Event(topic=topic, payload=payload, source="foresight", priority=Priority.LOW)
            )
        except Exception:
            pass

    def _weight_map(self) -> dict[str, float]:
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute("SELECT action_kind, weight FROM foresight_weights").fetchall()
        return {str(r["action_kind"]): float(r["weight"]) for r in rows}

    def get_last_prewarm(self) -> dict[str, Any] | None:
        """Return a shallow copy of the most recent Foresight-to-RAG pre-warm report."""
        with self._lock:
            return dict(self._last_prewarm) if self._last_prewarm is not None else None

    def get_weights(self) -> list[dict[str, Any]]:
        """Return all learned per-action_kind anticipation weights."""
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT action_kind, weight, accepted, dismissed, updated_at
                FROM foresight_weights
                ORDER BY weight DESC, accepted DESC, action_kind ASC
                """
            ).fetchall()
        return [
            {
                "action_kind": str(r["action_kind"]),
                "weight": round(float(r["weight"]), 4),
                "accepted": int(r["accepted"]),
                "dismissed": int(r["dismissed"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in rows
        ]

    def record_feedback(
        self,
        prediction_id: str,
        action_kind: str,
        accepted: bool,
        *,
        bus: Any = None,
    ) -> dict[str, Any]:
        """Update personal anticipation weights immediately from accept/dismiss feedback."""
        clean_kind = str(action_kind or "").strip().lower()
        if not clean_kind:
            raise ValueError("action_kind must not be empty.")
        clean_pid = str(prediction_id or "").strip()
        is_accepted = bool(accepted)
        now = _utc_now_iso()

        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT weight, accepted, dismissed FROM foresight_weights WHERE action_kind = ?",
                (clean_kind,),
            ).fetchone()
            old_w = float(row["weight"]) if row is not None else DEFAULT_WEIGHT
            old_acc = int(row["accepted"]) if row is not None else 0
            old_dis = int(row["dismissed"]) if row is not None else 0

            if is_accepted:
                new_w = min(MAX_WEIGHT, round(old_w * 1.15 + 0.05, 4))
                new_acc = old_acc + 1
                new_dis = old_dis
            else:
                new_w = max(MIN_WEIGHT, round(old_w * 0.80 - 0.04, 4))
                new_acc = old_acc
                new_dis = old_dis + 1

            conn.execute(
                """
                INSERT INTO foresight_weights (action_kind, weight, accepted, dismissed, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(action_kind) DO UPDATE SET
                    weight = excluded.weight,
                    accepted = excluded.accepted,
                    dismissed = excluded.dismissed,
                    updated_at = excluded.updated_at
                """,
                (clean_kind, new_w, new_acc, new_dis, now),
            )
            if clean_pid:
                conn.execute(
                    "UPDATE foresight_history SET feedback = ? WHERE id = ?",
                    ("accepted" if is_accepted else "dismissed", clean_pid),
                )

        result = {
            "prediction_id": clean_pid,
            "action_kind": clean_kind,
            "accepted_flag": is_accepted,
            "weight": new_w,
            "accepted": new_acc,
            "dismissed": new_dis,
            "updated_at": now,
        }
        self._emit_event("foresight.feedback.recorded", result, bus=bus)
        return result

    def predict(
        self,
        workspace_path: Path | str | None = None,
        *,
        recall_engine: Any = None,
        experience_engine: Any = None,
        mission_engine: Any = None,
        memory_store: Any = None,
        indexer: Any = None,
        state: Any = None,
        bus: Any = None,
        limit: int = 6,
        clipboard_text: str | None = None,
        clipboard_window_title: str = "",
        clipboard_app_name: str = "",
        clipboard_sense: SemanticClipboardSense | None = None,
        read_clipboard: bool = False,
    ) -> dict[str, Any]:
        """Synthesize multi-signal local context into ranked anticipated next actions (zero cloud latency)."""
        ws_str = _norm_ws(workspace_path)
        eff_limit = max(1, min(20, int(limit)))
        weights = self._weight_map()
        candidates: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()

        def _add_candidate(
            *,
            action_kind: str,
            title: str,
            rationale: str,
            base_score: float,
            signals: list[str],
            prompt_payload: str,
            route_hint: str = "chat",
        ) -> None:
            ck = (action_kind, title.casefold())
            if ck in seen_keys:
                return
            seen_keys.add(ck)
            w = float(weights.get(action_kind, DEFAULT_WEIGHT))
            eff = max(0.01, float(base_score) * w)
            conf = round(min(0.99, max(0.05, eff)), 3)
            candidates.append(
                {
                    "id": f"pred_{uuid.uuid4().hex[:12]}",
                    "action_kind": action_kind,
                    "title": _clean_text(title, max_len=140),
                    "rationale": _clean_text(rationale, max_len=240),
                    "confidence": conf,
                    "_sort_score": eff,
                    "base_score": round(float(base_score), 3),
                    "weight": round(w, 4),
                    "signals": list(dict.fromkeys(signals)),
                    "prompt_payload": _clean_text(prompt_payload, max_len=500),
                    "route_hint": route_hint,
                }
            )

        # 1. Workspace Git Signal
        dirty = _git_dirty_files(ws_str)
        if dirty:
            sample_files = [rel for _code, rel in dirty[:4]]
            files_preview = ", ".join(sample_files) + (f" (+{len(dirty) - 4} more)" if len(dirty) > 4 else "")
            _add_candidate(
                action_kind="git_test_review",
                title="Run targeted tests & diff review",
                rationale=f"{len(dirty)} uncommitted change(s) detected in git ({files_preview}).",
                base_score=0.78,
                signals=["git"],
                prompt_payload=f"Review my uncommitted git diff ({files_preview}) and run the relevant pytest/typecheck suite.",
                route_hint="chat",
            )
            if len(dirty) >= 3:
                _add_candidate(
                    action_kind="git_checkpoint",
                    title="Create Time-Travel Checkpoint before refactoring",
                    rationale=f"{len(dirty)} files are modified — snapshotting now gives instant 1-click rollback.",
                    base_score=0.70,
                    signals=["git"],
                    prompt_payload="Create a workspace Time-Travel Checkpoint labeled 'pre-refactor' before making further edits.",
                    route_hint="checkpoints",
                )
            _add_candidate(
                action_kind="git_commit_push",
                title="Commit & Push clean changes",
                rationale=f"Stage, verify, and commit {len(dirty)} pending workspace change(s).",
                base_score=0.61,
                signals=["git"],
                prompt_payload=f"Inspect git status/diff for {files_preview}, verify tests pass, and prepare a conventional commit.",
                route_hint="chat",
            )

        # 2. Temporal Recall / Error + Experience Fix Signal
        recent_snaps: list[dict[str, Any]] = []
        if recall_engine is not None:
            try:
                recent_snaps = list(recall_engine.get_timeline(since_hours=8.0, limit=18) or [])
            except Exception as exc:
                logger.debug("Foresight recall read failed: %s", exc)

        active_file_hint = ""
        latest_browser: dict[str, Any] | None = None
        error_snap: dict[str, Any] | None = None

        for snap in recent_snaps:
            kind = str(snap.get("kind") or "")
            content = str(snap.get("content") or "")
            title = str(snap.get("window_title") or "")
            if not active_file_hint:
                m_file = _FILE_REF_RE.search(f"{title} {content}")
                if m_file:
                    active_file_hint = m_file.group(1).replace("\\", "/")
            if latest_browser is None and kind == "browser" and (snap.get("url") or title):
                latest_browser = snap
            if error_snap is None and kind in ("terminal", "ocr", "window", "note"):
                if _ERROR_PATTERNS.search(content):
                    error_snap = snap

        if error_snap is not None:
            err_headline = _extract_error_headline(str(error_snap.get("content") or ""))
            matched_fix: dict[str, Any] | None = None
            if experience_engine is not None:
                try:
                    exp_res = experience_engine.query_experience(
                        err_headline,
                        workspace_scope=ws_str or None,
                        limit=3,
                    )
                    fixes = exp_res.get("fixes") if isinstance(exp_res, dict) else None
                    if fixes:
                        matched_fix = fixes[0]
                except Exception as exc:
                    logger.debug("Foresight experience lookup failed: %s", exc)

            if matched_fix is not None:
                winning_fix = _clean_text(matched_fix.get("winning_fix") or "", max_len=160)
                _add_candidate(
                    action_kind="apply_learned_fix",
                    title=f"Apply Learned Fix for {err_headline[:72]}",
                    rationale=f"Matched proven fix (x{matched_fix.get('success_count', 1)}): {winning_fix}",
                    base_score=0.91,
                    signals=["recall", "fix"],
                    prompt_payload=(
                        f"Recent error detected: {err_headline}. Apply our learned fix: {winning_fix} "
                        f"and verify the issue is resolved."
                    ),
                    route_hint="chat",
                )
            else:
                _add_candidate(
                    action_kind="debug_recent_error",
                    title=f"Diagnose & fix error: {err_headline[:76]}",
                    rationale="Recent terminal/window capture contains a live error trace.",
                    base_score=0.81,
                    signals=["recall"],
                    prompt_payload=f"Diagnose and fix this recent error: {err_headline}",
                    route_hint="chat",
                )

        if latest_browser is not None:
            doc_topic = _clean_text(
                latest_browser.get("window_title") or latest_browser.get("url") or "active browser doc",
                max_len=64,
            )
            target_label = active_file_hint or (Path(ws_str).name if ws_str else "current workspace")
            _add_candidate(
                action_kind="integrate_browser_doc",
                title=f"Explain & integrate {doc_topic} into {target_label}",
                rationale=f"You recently viewed {latest_browser.get('url') or doc_topic} while working on {target_label}.",
                base_score=0.64,
                signals=["recall", "browser"],
                prompt_payload=(
                    f"Using the documentation from '{doc_topic}' ({latest_browser.get('url') or ''}), "
                    f"explain how to integrate it cleanly into {target_label}."
                ),
                route_hint="chat",
            )

        # 2b. Secret-Redacted Semantic Clipboard Signal
        clipboard_signal = self._clipboard_adapter.resolve_signal(
            clipboard_text=clipboard_text,
            clipboard_window_title=clipboard_window_title,
            clipboard_app_name=clipboard_app_name,
            clipboard_sense=clipboard_sense,
            recent_snaps=recent_snaps,
            recall_engine=recall_engine,
            read_clipboard=read_clipboard,
        )
        if clipboard_signal is not None:
            cb_cand = self._clipboard_adapter.build_candidate(clipboard_signal)
            if cb_cand is not None:
                _add_candidate(**cb_cand)

        # 3. Autonomous Missions & Open Loops Signal
        if mission_engine is not None:
            try:
                findings = list(mission_engine.list_findings(limit=15) or [])
                unacked = [f for f in findings if not f.get("acknowledged")]
                urgency_rank = {"actionable": 0, "important": 1, "info": 2}
                unacked.sort(key=lambda f: (urgency_rank.get(str(f.get("urgency") or "info").lower(), 3), -int(f.get("id") or 0)))
                for finding in unacked[:2]:
                    urg = str(finding.get("urgency") or "info").lower()
                    ftitle = _clean_text(finding.get("title") or "Mission finding", max_len=84)
                    fsummary = _clean_text(finding.get("summary") or "", max_len=160)
                    base = 0.87 if urg == "actionable" else (0.74 if urg == "important" else 0.58)
                    _add_candidate(
                        action_kind="resolve_mission_finding",
                        title=f"Resolve {urg} finding: {ftitle}",
                        rationale=fsummary or f"Unacknowledged {urg} autonomous mission finding.",
                        base_score=base,
                        signals=["mission"],
                        prompt_payload=f"Investigate and resolve autonomous mission finding '{ftitle}': {fsummary}",
                        route_hint="missions",
                    )
            except Exception as exc:
                logger.debug("Foresight mission read failed: %s", exc)

        open_loops: list[Any] = []
        if memory_store is not None:
            for attr in ("get_open_loops", "list_open_loops"):
                fn = getattr(memory_store, attr, None)
                if callable(fn):
                    try:
                        open_loops.extend(list(fn() or []))
                        break
                    except Exception:
                        pass
        if not open_loops and state is not None:
            raw_loops = getattr(state, "open_loops", None) if not isinstance(state, dict) else state.get("open_loops")
            if isinstance(raw_loops, list):
                open_loops.extend(raw_loops)

        for loop in open_loops[:2]:
            ltitle = _clean_text(
                loop.get("title") or loop.get("text") or loop.get("summary") if isinstance(loop, dict) else str(loop),
                max_len=84,
            )
            if ltitle:
                _add_candidate(
                    action_kind="resolve_open_loop",
                    title=f"Close open loop: {ltitle}",
                    rationale="Unresolved open loop carried over from previous sessions.",
                    base_score=0.69,
                    signals=["memory"],
                    prompt_payload=f"Help me finish this open loop: {ltitle}",
                    route_hint="chat",
                )

        # 4. Knowledge RAG Signal
        if indexer is not None and ws_str and Path(ws_str).exists():
            try:
                status = indexer.get_status()
                folders = status.get("folders") if isinstance(status, dict) else []
                ws_indexed = any(
                    _norm_ws(f.get("path")).casefold() == ws_str.casefold() and int(f.get("chunk_count") or 0) > 0
                    for f in (folders or [])
                    if isinstance(f, dict)
                )
                if not ws_indexed:
                    ws_name = Path(ws_str).name or ws_str
                    _add_candidate(
                        action_kind="index_workspace_rag",
                        title="Index workspace for instant @codebase semantic search",
                        rationale=f"Workspace '{ws_name}' is not indexed in Knowledge RAG yet.",
                        base_score=0.67,
                        signals=["rag"],
                        prompt_payload=f"Index workspace {ws_str} using knowledge_manage(action='index_workspace').",
                        route_hint="knowledge",
                    )
            except Exception as exc:
                logger.debug("Foresight indexer status check failed: %s", exc)

        # 5. Always-useful Celestia fallback
        ws_label = Path(ws_str).name if ws_str else "active workspace"
        _add_candidate(
            action_kind="celestia_architecture_check",
            title=f"Run Celestia Tree-of-Thought review on {ws_label}",
            rationale="Deep branching analysis to spot architectural bottlenecks, edge cases, and high-leverage upgrades.",
            base_score=0.48,
            signals=["celestia"],
            prompt_payload=f"Run a Celestia Tree-of-Thought architectural & reliability audit on {ws_label}.",
            route_hint="celestia",
        )

        # Rank by learned-weight-adjusted score descending
        candidates.sort(key=lambda c: (c["_sort_score"], c["base_score"], c["title"]), reverse=True)
        top_preds: list[dict[str, Any]] = []
        now = _utc_now_iso()
        for c in candidates[:eff_limit]:
            item = {k: v for k, v in c.items() if k != "_sort_score"}
            top_preds.append(item)

        # Persist recent predictions into foresight_history
        with self._write_tx() as conn:
            for item in top_preds:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO foresight_history (
                        id, action_kind, title, rationale, confidence, signals_json,
                        prompt_payload, route_hint, workspace_path, feedback, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                    """,
                    (
                        item["id"],
                        item["action_kind"],
                        item["title"],
                        item["rationale"],
                        item["confidence"],
                        json.dumps(item["signals"], ensure_ascii=False),
                        item["prompt_payload"],
                        item["route_hint"],
                        ws_str,
                        now,
                    ),
                )
            conn.execute(
                """
                DELETE FROM foresight_history
                WHERE id NOT IN (
                    SELECT id FROM foresight_history ORDER BY created_at DESC LIMIT 200
                )
                """
            )

        prewarm_report: dict[str, Any] | None = None
        try:
            prewarm_report = foresight_indexer_synapse(
                top_preds,
                indexer=indexer,
                workspace_root=ws_str or None,
                bus=bus if bus is not None else self._bus,
            )
            self._last_prewarm = prewarm_report
        except Exception as exc:
            logger.warning("Foresight indexer pre-warm failed: %s", exc)

        all_signals = sorted({sig for p in top_preds for sig in p["signals"]})
        payload = {
            "predictions": top_preds,
            "signals_detected": all_signals,
            "weights": self.get_weights(),
            "workspace_path": ws_str,
            "generated_at": now,
        }
        if prewarm_report is not None:
            payload["prewarm"] = prewarm_report
        if clipboard_signal is not None:
            payload["clipboard_signal"] = clipboard_signal
        updated_payload: dict[str, Any] = {
            "count": len(top_preds),
            "signals_detected": all_signals,
            "predictions": top_preds,
            "workspace_path": ws_str,
            "generated_at": now,
        }
        if prewarm_report is not None:
            updated_payload["prewarm"] = prewarm_report
        if clipboard_signal is not None:
            updated_payload["clipboard_signal"] = clipboard_signal
        self._emit_event(
            "foresight.predictions.updated",
            updated_payload,
            bus=bus,
        )
        return payload

    def get_upgrade_candidates(
        self,
        context: Mapping[str, Any] | None = None,
        *,
        recent_merged_runs: Sequence[Mapping[str, Any]] | None = None,
        existing_pile: Sequence[Mapping[str, Any]] | None = None,
        blackboard_open_items: Sequence[Any] | None = None,
        capability_scorecard: Mapping[str, Any] | None = None,
        arena_vulnerable_targets: Sequence[Mapping[str, Any]] | None = None,
        extra_candidates: Sequence[Mapping[str, Any]] | None = None,
        memory_store: Any = None,
        celestia_autonomy: Any = None,
        blackboard: Any = None,
        simulation_arena: Any = None,
        indexer: Any = None,
        user_twin: Any = None,
        steward_engine: Any = None,
        token_optimizer: Any = None,
        repo_root: Path | str | None = None,
        data_dir: Path | str | None = None,
        scope_mode: str = "celestia_first",
        limit: int = 5,
        domain_quota: Mapping[str, Any] | None = None,
        bus: Any = None,
        council_engine: Any = None,
        enable_council_review: bool = True,
        include_challenged: bool = False,
        venv_path: Path | str | None = None,
        enable_venv_prune: bool = True,
    ) -> list[dict[str, Any]]:
        """Discover disjoint, non-duplicative next-stage RSI blueprint candidates."""
        candidates = get_upgrade_candidates(
            context,
            recent_merged_runs=recent_merged_runs,
            existing_pile=existing_pile,
            blackboard_open_items=blackboard_open_items,
            capability_scorecard=capability_scorecard,
            arena_vulnerable_targets=arena_vulnerable_targets,
            extra_candidates=extra_candidates,
            memory_store=memory_store,
            celestia_autonomy=celestia_autonomy,
            blackboard=blackboard,
            simulation_arena=simulation_arena,
            indexer=indexer,
            user_twin=user_twin,
            steward_engine=steward_engine,
            token_optimizer=token_optimizer,
            repo_root=repo_root,
            data_dir=data_dir,
            scope_mode=scope_mode,
            limit=limit,
            domain_quota=domain_quota,
            council_engine=council_engine,
            include_challenged=include_challenged,
            _prewarm=False,
            _council_review=False,
        )
        eff_bus = bus if bus is not None else self._bus
        venv_prune_report: dict[str, Any] | None = None
        if enable_venv_prune:
            try:
                candidates, venv_prune_report = venv_foresight_prune_synapse.prune_candidates_by_venv(
                    candidates,
                    venv_path=venv_path,
                    repo_root=repo_root,
                    bus=eff_bus,
                )
                self._last_venv_prune = venv_prune_report
            except Exception as exc:
                logger.warning("Foresight venv candidate pruning failed: %s", exc)
        council_report: dict[str, Any] | None = None
        if enable_council_review:
            try:
                candidates, council_report = _apply_council_gate(
                    candidates,
                    council_engine=council_engine,
                    repo_root=repo_root,
                    include_challenged=include_challenged,
                    bus=eff_bus,
                )
                self._last_council_review = council_report
            except Exception as exc:
                logger.warning("Foresight council counter-argument check failed: %s", exc)
        prewarm_report: dict[str, Any] | None = None
        try:
            prewarm_report = foresight_indexer_synapse(
                candidates,
                indexer=indexer,
                workspace_root=repo_root,
                bus=eff_bus,
            )
            self._last_prewarm = prewarm_report
        except Exception as exc:
            logger.warning("Foresight horizon pre-warm failed: %s", exc)
        horizon_payload: dict[str, Any] = {
            "count": len(candidates),
            "slugs": [str(c.get("slug") or "") for c in candidates],
            "scope_mode": scope_mode,
        }
        if venv_prune_report is not None:
            horizon_payload["venv_prune"] = venv_prune_report
            horizon_payload["pruned_venv_slugs"] = list(venv_prune_report.get("pruned_slugs") or ())
        if council_report is not None:
            horizon_payload["council_review"] = council_report
            horizon_payload["mean_risk_score"] = council_report.get("mean_risk_score", 0.0)
            horizon_payload["challenged_count"] = council_report.get("challenged_count", 0)
            horizon_payload["filtered_challenged_slugs"] = list(
                council_report.get("filtered_challenged_slugs") or ()
            )
        if prewarm_report is not None:
            horizon_payload["prewarm"] = prewarm_report
        self._emit_event(
            "foresight.horizon.scanned",
            horizon_payload,
            bus=bus,
        )
        return candidates


def _apply_council_gate(
    candidates: Sequence[Mapping[str, Any]],
    *,
    council_engine: Any = None,
    repo_root: Path | str | None = None,
    include_challenged: bool = False,
    bus: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run Council stress test once, filter challenged items unless overridden, and rank by adjusted_gap_score."""
    reviewed, report = council_foresight_synapse(
        candidates,
        council_engine=council_engine,
        repo_root=repo_root,
        reorder=False,
        bus=bus,
    )
    filtered_slugs: list[str] = []
    kept: list[dict[str, Any]] = []
    for cand in reviewed:
        crev = cand.get("council_review") if isinstance(cand.get("council_review"), Mapping) else {}
        if not include_challenged and str(crev.get("verdict") or "") == "challenged":
            filtered_slugs.append(str(cand.get("slug") or ""))
            continue
        kept.append(cand)
    kept.sort(
        key=lambda c: (
            float((c.get("council_review") or {}).get("adjusted_gap_score", c.get("gap_score", 0.0))),
            -float((c.get("council_review") or {}).get("risk_score", 0.0)),
        ),
        reverse=True,
    )
    report["filtered_challenged_slugs"] = filtered_slugs
    return kept, report


def get_upgrade_candidates(
    context: Mapping[str, Any] | None = None,
    *,
    recent_merged_runs: Sequence[Mapping[str, Any]] | None = None,
    existing_pile: Sequence[Mapping[str, Any]] | None = None,
    blackboard_open_items: Sequence[Any] | None = None,
    capability_scorecard: Mapping[str, Any] | None = None,
    arena_vulnerable_targets: Sequence[Mapping[str, Any]] | None = None,
    extra_candidates: Sequence[Mapping[str, Any]] | None = None,
    memory_store: Any = None,
    celestia_autonomy: Any = None,
    blackboard: Any = None,
    simulation_arena: Any = None,
    indexer: Any = None,
    user_twin: Any = None,
    steward_engine: Any = None,
    token_optimizer: Any = None,
    repo_root: Path | str | None = None,
    data_dir: Path | str | None = None,
    scope_mode: str = "celestia_first",
    limit: int = 5,
    domain_quota: Mapping[str, Any] | None = None,
    council_engine: Any = None,
    include_challenged: bool = False,
    _prewarm: bool = True,
    _council_review: bool = True,
) -> list[dict[str, Any]]:
    """Run `HorizonScanner` and return disjoint next-stage RSI blueprint candidates."""
    from core.foresight_scanner import HorizonScanner

    scanner = HorizonScanner(repo_root=repo_root)
    has_explicit_context = context is not None or any(
        val is not None
        for val in (
            recent_merged_runs,
            existing_pile,
            blackboard_open_items,
            capability_scorecard,
            arena_vulnerable_targets,
            extra_candidates,
        )
    )
    if has_explicit_context:
        candidates = scanner.scan(
            context,
            recent_merged_runs=recent_merged_runs,
            existing_pile=existing_pile,
            blackboard_open_items=blackboard_open_items,
            capability_scorecard=capability_scorecard,
            arena_vulnerable_targets=arena_vulnerable_targets,
            extra_candidates=extra_candidates,
            scope_mode=scope_mode,
            limit=limit,
            domain_quota=domain_quota,
        )
    else:
        candidates = scanner.scan_from_sources(
            memory=memory_store,
            celestia_autonomy=celestia_autonomy,
            blackboard=blackboard,
            simulation_arena=simulation_arena,
            indexer=indexer,
            user_twin=user_twin,
            steward_engine=steward_engine,
            token_optimizer=token_optimizer,
            data_dir=data_dir,
            scope_mode=scope_mode,
            limit=limit,
            domain_quota=domain_quota,
        )
    if _council_review:
        try:
            candidates, _ = _apply_council_gate(
                candidates,
                council_engine=council_engine,
                repo_root=repo_root,
                include_challenged=include_challenged,
            )
        except Exception as exc:
            logger.warning("Foresight council counter-argument check failed: %s", exc)
    if _prewarm and indexer is not None:
        try:
            foresight_indexer_synapse(candidates, indexer=indexer, workspace_root=repo_root)
        except Exception as exc:
            logger.warning("Foresight indexer pre-warm failed: %s", exc)
    return candidates


def register_foresight_tools(
    registry: ToolRegistry,
    engine: ForesightEngine,
    *,
    recall_engine: Any = None,
    experience_engine: Any = None,
    mission_engine: Any = None,
    memory_store: Any = None,
    indexer: Any = None,
) -> None:
    """Register `foresight_predict` and `foresight_feedback` on `registry`."""

    async def _handle_foresight_predict(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_ws = args.get("workspace")
        ws = str(raw_ws).strip() if raw_ws else (str(getattr(ctx, "active_workspace_path", "") or "").strip() or None)
        try:
            limit = max(1, min(15, int(args.get("limit", 6) or 6)))
        except (TypeError, ValueError):
            limit = 6
        result = await asyncio.to_thread(
            engine.predict,
            ws,
            recall_engine=recall_engine or getattr(ctx, "recall_engine", None),
            experience_engine=experience_engine or getattr(ctx, "experience_engine", None),
            mission_engine=mission_engine or getattr(ctx, "mission_engine", None),
            memory_store=memory_store or getattr(ctx, "memory_store", None),
            indexer=indexer or getattr(ctx, "indexer", None),
            bus=getattr(ctx, "bus", None),
            limit=limit,
            clipboard_text=str(args["clipboard_text"]) if "clipboard_text" in args and args["clipboard_text"] is not None else None,
            clipboard_window_title=str(args.get("clipboard_window_title") or ""),
            clipboard_app_name=str(args.get("clipboard_app_name") or ""),
            read_clipboard=bool(args.get("read_clipboard", False)),
        )
        return ToolResult(ok=True, output=json.dumps({"ok": True, **result}, ensure_ascii=False))

    async def _handle_foresight_feedback(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        pid = str(args.get("prediction_id") or "").strip()
        kind = str(args.get("action_kind") or "").strip()
        if not kind:
            return ToolResult(ok=False, error="action_kind is required for foresight_feedback.")
        if "accepted" not in args:
            return ToolResult(ok=False, error="accepted (boolean) is required for foresight_feedback.")
        accepted = bool(args["accepted"])
        res = await asyncio.to_thread(
            engine.record_feedback,
            pid,
            kind,
            accepted,
            bus=getattr(ctx, "bus", None),
        )
        return ToolResult(ok=True, output=json.dumps({"ok": True, **res}, ensure_ascii=False))

    registry.register(
        ToolSpec(
            name="foresight_predict",
            description=(
                "Synthesize live workspace git state, temporal recall errors/tabs, learned fixes, "
                "autonomous mission findings, and RAG status into ranked predicted next actions."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "workspace": {"type": "string", "description": "Optional workspace path to analyze."},
                    "limit": {"type": "integer", "description": "Maximum predicted intents to return (1-15, default 6)."},
                    "clipboard_text": {"type": "string", "description": "Optional copied snippet to classify with secret redaction."},
                    "clipboard_window_title": {"type": "string", "description": "Optional active window title for privacy filtering."},
                    "clipboard_app_name": {"type": "string", "description": "Optional active app name for privacy filtering."},
                    "read_clipboard": {"type": "boolean", "description": "Read the live OS clipboard on demand when no cached signal exists."},
                },
            },
            handler=_handle_foresight_predict,
            tier=ToolTier.READ_ONLY,
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="foresight_feedback",
            description=(
                "Record user accept/dismiss feedback on a Foresight prediction so Kiri's anticipation "
                "weights adapt immediately to personal workflow habits."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "prediction_id": {"type": "string", "description": "ID of the prediction acted on."},
                    "action_kind": {"type": "string", "description": "Action kind key of the prediction."},
                    "accepted": {"type": "boolean", "description": "True if executed/accepted, False if dismissed."},
                },
                "required": ["action_kind", "accepted"],
            },
            handler=_handle_foresight_feedback,
            tier=ToolTier.SAFE_WRITE,
            worker_allowed=True,
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    from core.foresight_scanner import main as _scanner_main

    return _scanner_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
