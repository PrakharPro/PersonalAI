from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterator

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.missions")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MISSIONS_DB = PROJECT_ROOT / "data" / "missions.db"

VALID_MISSION_STATUSES: tuple[str, ...] = ("active", "paused", "completed")
VALID_FINDING_URGENCIES: tuple[str, ...] = ("info", "important", "actionable")

CycleRunnerFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class MissionEngine:
    """Persistent Autonomous Missions OS with SQLite WAL storage, incremental scratchpad, and live findings."""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_MISSIONS_DB,
        *,
        bus: Any = None,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        state: Any = None,
        cycle_runner: CycleRunnerFn | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._is_memory = str(db_path) == ":memory:"
        self._bus = bus
        self._brain = brain
        self._registry = registry
        self._state = state
        self._cycle_runner = cycle_runner
        self._clock = clock
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._running_ids: set[int] = set()
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            ":memory:" if self._is_memory else str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        self._conn = conn
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def initialize(self) -> None:
        with self._tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS missions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    objective_criteria TEXT NOT NULL DEFAULT '',
                    workspace_path TEXT NOT NULL DEFAULT '',
                    cadence_s REAL NOT NULL DEFAULT 1800.0,
                    status TEXT NOT NULL DEFAULT 'active',
                    scratchpad_md TEXT NOT NULL DEFAULT '',
                    run_count INTEGER NOT NULL DEFAULT 0,
                    last_run_at REAL NOT NULL DEFAULT 0.0,
                    next_run_at REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_missions_status_next
                    ON missions(status, next_run_at);

                CREATE TABLE IF NOT EXISTS mission_findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id INTEGER NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    urgency TEXT NOT NULL DEFAULT 'info',
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    artifact_html TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_findings_mission_created
                    ON mission_findings(mission_id, created_at DESC);
                """
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="missions", priority=priority)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def wake(self) -> None:
        self._wake_event.set()

    @staticmethod
    def _row_to_mission(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "goal": str(row["goal"]),
            "objective_criteria": str(row["objective_criteria"] or ""),
            "workspace_path": str(row["workspace_path"] or ""),
            "cadence_s": float(row["cadence_s"]),
            "status": str(row["status"]),
            "scratchpad_md": str(row["scratchpad_md"] or ""),
            "run_count": int(row["run_count"]),
            "last_run_at": float(row["last_run_at"] or 0.0),
            "next_run_at": float(row["next_run_at"] or 0.0),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    @staticmethod
    def _row_to_finding(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "mission_id": int(row["mission_id"]),
            "urgency": str(row["urgency"]),
            "title": str(row["title"]),
            "summary": str(row["summary"] or ""),
            "artifact_html": str(row["artifact_html"] or ""),
            "created_at": float(row["created_at"]),
            "acknowledged": bool(row["acknowledged"]),
        }

    def create_mission(
        self,
        name: str,
        goal: str,
        *,
        objective_criteria: str = "",
        workspace_path: str = "",
        cadence_s: float = 1800.0,
        status: str = "active",
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        clean_goal = str(goal or "").strip()
        if not clean_name:
            raise ValueError("Mission name must not be empty.")
        if not clean_goal:
            raise ValueError("Mission goal must not be empty.")
        st = str(status or "active").strip().lower()
        if st not in VALID_MISSION_STATUSES:
            raise ValueError(f"Invalid mission status {status!r}; expected one of: {', '.join(VALID_MISSION_STATUSES)}")
        cad = max(10.0, float(cadence_s or 1800.0))
        now = float(self._clock())
        next_at = now + cad if st == "active" else 0.0
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO missions (
                    name, goal, objective_criteria, workspace_path, cadence_s,
                    status, scratchpad_md, run_count, last_run_at, next_run_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '', 0, 0.0, ?, ?, ?)
                """,
                (clean_name, clean_goal, str(objective_criteria or "").strip(), str(workspace_path or "").strip(), cad, st, next_at, now, now),
            )
            mid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM missions WHERE id = ?", (mid,)).fetchone()
        self.wake()
        return self._row_to_mission(row)

    def get_mission(self, mission_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._connect().execute("SELECT * FROM missions WHERE id = ?", (int(mission_id),)).fetchone()
        return self._row_to_mission(row) if row is not None else None

    def list_missions(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._connect().execute(
                    "SELECT * FROM missions WHERE status = ? ORDER BY updated_at DESC, id DESC",
                    (str(status).strip().lower(),),
                ).fetchall()
            else:
                rows = self._connect().execute(
                    "SELECT * FROM missions ORDER BY updated_at DESC, id DESC"
                ).fetchall()
        return [self._row_to_mission(r) for r in rows]

    def update_mission(self, mission_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "name",
            "goal",
            "objective_criteria",
            "workspace_path",
            "cadence_s",
            "status",
            "scratchpad_md",
            "next_run_at",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k == "status":
                st = str(v).strip().lower()
                if st not in VALID_MISSION_STATUSES:
                    raise ValueError(f"Invalid mission status: {v!r}")
                updates[k] = st
            elif k == "cadence_s":
                updates[k] = max(10.0, float(v))
            elif k == "next_run_at":
                updates[k] = float(v)
            else:
                updates[k] = str(v)

        existing = self.get_mission(mission_id)
        if existing is None:
            return None
        now = float(self._clock())
        if updates.get("status") == "active" and "next_run_at" not in updates:
            eff_cad = float(updates.get("cadence_s", existing["cadence_s"]))
            updates["next_run_at"] = now + eff_cad
        updates["updated_at"] = now

        cols = ", ".join(f"{k} = ?" for k in updates.keys())
        vals = list(updates.values()) + [int(mission_id)]
        with self._tx() as conn:
            conn.execute(f"UPDATE missions SET {cols} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM missions WHERE id = ?", (int(mission_id),)).fetchone()
        self.wake()
        return self._row_to_mission(row) if row is not None else None

    def delete_mission(self, mission_id: int) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM missions WHERE id = ?", (int(mission_id),))
        self.wake()
        return cur.rowcount > 0

    def add_finding(
        self,
        mission_id: int,
        *,
        title: str,
        summary: str = "",
        urgency: str = "info",
        artifact_html: str = "",
    ) -> dict[str, Any]:
        urg = str(urgency or "info").strip().lower()
        if urg not in VALID_FINDING_URGENCIES:
            urg = "info"
        now = float(self._clock())
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO mission_findings (mission_id, urgency, title, summary, artifact_html, created_at, acknowledged)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (int(mission_id), urg, str(title or "Finding").strip()[:200], str(summary or "").strip(), str(artifact_html or ""), now),
            )
            fid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM mission_findings WHERE id = ?", (fid,)).fetchone()
        finding = self._row_to_finding(row)
        self._emit("mission.finding", finding, priority=Priority.HIGH if urg == "actionable" else Priority.NORMAL)
        return finding

    def list_findings(self, mission_id: int | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
        lim = max(1, int(limit))
        with self._lock:
            if mission_id is not None:
                rows = self._connect().execute(
                    "SELECT * FROM mission_findings WHERE mission_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (int(mission_id), lim),
                ).fetchall()
            else:
                rows = self._connect().execute(
                    "SELECT * FROM mission_findings ORDER BY created_at DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [self._row_to_finding(r) for r in rows]

    def acknowledge_finding(self, finding_id: int) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE mission_findings SET acknowledged = 1 WHERE id = ?",
                (int(finding_id),),
            )
        return cur.rowcount > 0

    async def _default_cycle_runner(self, mission: dict[str, Any]) -> dict[str, Any]:
        if self._brain is None:
            return {
                "summary": f"Cycle #{mission['run_count'] + 1} recorded (no LLM brain attached).",
                "scratchpad_md": (mission["scratchpad_md"] + f"\n- Cycle #{mission['run_count'] + 1} checked.").strip(),
                "findings": [],
                "completed": False,
            }
        from core.brain import BrainContext

        prompt = (
            f"[AUTONOMOUS MISSION #{mission['id']}: {mission['name']}]\n"
            f"Goal: {mission['goal']}\n"
            f"Objective Criteria: {mission['objective_criteria'] or '(continuous monitoring)'}\n"
            f"Workspace: {mission['workspace_path'] or '(global)'}\n"
            f"Previous Cycle Count: {mission['run_count']}\n\n"
            f"Persistent Scratchpad (build incrementally on prior findings, do NOT repeat already-logged work):\n"
            f"{mission['scratchpad_md'] or '(empty — first cycle)'}\n\n"
            "Execute this mission cycle using tools if needed, then return a concise JSON object:\n"
            '{"summary": "...", "scratchpad_md": "updated full cumulative scratchpad in Markdown", '
            '"completed": false, "findings": [{"urgency": "info|important|actionable", "title": "...", "summary": "..."}]}'
        )
        bctx = BrainContext(
            surface="chat_window",
            thread_id=f"mission_{mission['id']}",
            workspace_path=mission["workspace_path"],
            trust_mode="full_auto",
        )
        if self._registry is not None and hasattr(self._brain, "respond_with_tools"):
            tctx = ToolContext(
                state=self._state,
                brain=self._brain,
                bus=self._bus,
                registry=self._registry,
                active_workspace_path=mission["workspace_path"],
                thread_id=f"mission_{mission['id']}",
            )
            resp = await self._brain.respond_with_tools(
                prompt,
                context=bctx,
                registry=self._registry,
                tool_ctx=tctx,
                mode="tutor",
                is_user_reply=False,
                is_worker=True,
                scope="worker",
            )
        else:
            resp = await self._brain.respond(prompt, context=bctx, mode="tutor", is_user_reply=False)

        raw_txt = str(getattr(resp, "bubble", "") or getattr(resp, "raw_text", "")).strip()
        parsed: dict[str, Any] | None = None
        try:
            from core.brain import _parse_json_object

            parsed = _parse_json_object(raw_txt)
        except Exception:
            parsed = None

        if isinstance(parsed, Mapping):
            return {
                "summary": str(parsed.get("summary") or raw_txt[:300]),
                "scratchpad_md": str(parsed.get("scratchpad_md") or mission["scratchpad_md"]),
                "completed": bool(parsed.get("completed", False)),
                "findings": list(parsed.get("findings") or []) if isinstance(parsed.get("findings"), list) else [],
            }
        new_pad = (mission["scratchpad_md"] + f"\n\n### Cycle #{mission['run_count'] + 1}\n{raw_txt}").strip()
        return {
            "summary": raw_txt[:300] or f"Mission #{mission['id']} cycle completed.",
            "scratchpad_md": new_pad[-12000:],
            "completed": False,
            "findings": [{"urgency": "info", "title": f"{mission['name']} — Cycle #{mission['run_count'] + 1}", "summary": raw_txt[:800]}] if raw_txt else [],
        }

    async def run_mission_now(self, mission_id: int) -> dict[str, Any]:
        mid = int(mission_id)
        mission = await asyncio.to_thread(self.get_mission, mid)
        if mission is None:
            return {"ok": False, "error": f"Mission #{mid} not found."}
        if mid in self._running_ids:
            return {"ok": False, "error": f"Mission #{mid} is already running."}

        self._running_ids.add(mid)
        started_at = float(self._clock())
        self._emit(
            "mission.run.started",
            {"mission_id": mid, "name": mission["name"], "run_number": mission["run_count"] + 1},
            priority=Priority.NORMAL,
        )
        created_findings: list[dict[str, Any]] = []
        status_out = "ok"
        error_text = ""
        summary = ""
        try:
            runner = self._cycle_runner or self._default_cycle_runner
            res = await runner(dict(mission))
            summary = str(res.get("summary") or "").strip()
            new_pad = str(res.get("scratchpad_md") if res.get("scratchpad_md") is not None else mission["scratchpad_md"])
            completed_flag = bool(res.get("completed", False))
            now = float(self._clock())
            new_status = "completed" if completed_flag else mission["status"]
            next_run = (now + mission["cadence_s"]) if new_status == "active" else 0.0

            def _commit_run() -> dict[str, Any]:
                with self._tx() as conn:
                    conn.execute(
                        """
                        UPDATE missions
                        SET scratchpad_md = ?, run_count = run_count + 1, last_run_at = ?,
                            next_run_at = ?, status = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_pad, now, next_run, new_status, now, mid),
                    )
                    row = conn.execute("SELECT * FROM missions WHERE id = ?", (mid,)).fetchone()
                return self._row_to_mission(row)

            updated_mission = await asyncio.to_thread(_commit_run)

            for raw_f in (res.get("findings") or []):
                if not isinstance(raw_f, Mapping):
                    continue
                f_rec = await asyncio.to_thread(
                    self.add_finding,
                    mid,
                    title=str(raw_f.get("title") or f"{mission['name']} update"),
                    summary=str(raw_f.get("summary") or summary),
                    urgency=str(raw_f.get("urgency") or "info"),
                    artifact_html=str(raw_f.get("artifact_html") or ""),
                )
                created_findings.append(f_rec)
        except Exception as exc:
            logger.warning("Mission #%d cycle failed: %s", mid, exc, exc_info=True)
            status_out = "failed"
            error_text = f"{type(exc).__name__}: {exc}"
            now = float(self._clock())
            next_run = (now + mission["cadence_s"]) if mission["status"] == "active" else 0.0
            updated_mission = await asyncio.to_thread(self.update_mission, mid, next_run_at=next_run) or mission
        finally:
            self._running_ids.discard(mid)

        finished_payload = {
            "ok": status_out == "ok",
            "mission_id": mid,
            "mission": updated_mission,
            "summary": summary,
            "error": error_text,
            "findings": created_findings,
            "duration_ms": int((float(self._clock()) - started_at) * 1000),
        }
        self._emit("mission.run.finished", finished_payload, priority=Priority.HIGH if created_findings else Priority.NORMAL)
        return finished_payload

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            now = float(self._clock())
            active = await asyncio.to_thread(self.list_missions, "active")
            due = [m for m in active if m["next_run_at"] <= now and m["id"] not in self._running_ids]
            for m in due:
                if self._stop_event.is_set():
                    break
                await self.run_mission_now(m["id"])

            active_after = await asyncio.to_thread(self.list_missions, "active")
            now2 = float(self._clock())
            future_times = [m["next_run_at"] for m in active_after if m["next_run_at"] > 0]
            sleep_s = min(3600.0, max(0.25, min(future_times) - now2)) if future_times else 3600.0
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_s)
            except TimeoutError:
                pass

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._scheduler_loop(), name="missions:scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def register_mission_tools(registry: ToolRegistry, engine: MissionEngine | None = None) -> None:
    """Register `mission_manage` (`create|list|get|pause|resume|run_now|delete|findings`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> MissionEngine | None:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "mission_engine", None)
            if isinstance(cand, MissionEngine):
                return cand
        return None

    async def _handle(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "MissionEngine unavailable."}), summary="missions unavailable")
        action = str(args.get("action") or "list").strip().lower()
        mid_raw = args.get("mission_id") if args.get("mission_id") is not None else args.get("id")
        if action == "list":
            st = str(args.get("status") or "").strip().lower() or None
            items = await asyncio.to_thread(eng.list_missions, st)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "missions": items}, ensure_ascii=False), summary=f"{len(items)} missions")
        if action == "findings":
            mid = int(mid_raw) if mid_raw is not None and str(mid_raw).strip() else None
            limit = int(args.get("limit") or 30)
            items = await asyncio.to_thread(eng.list_findings, mid, limit=limit)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "findings": items}, ensure_ascii=False), summary=f"{len(items)} findings")
        if action == "create":
            try:
                m = await asyncio.to_thread(
                    eng.create_mission,
                    str(args.get("name") or ""),
                    str(args.get("goal") or ""),
                    objective_criteria=str(args.get("objective_criteria") or ""),
                    workspace_path=str(args.get("workspace_path") or ctx.active_workspace_path or ""),
                    cadence_s=float(args.get("cadence_s") or 1800.0),
                )
            except Exception as exc:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid mission")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "mission": m}, ensure_ascii=False), summary=f"created mission #{m['id']}")
        if mid_raw is None or not str(mid_raw).strip():
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"mission_id is required for action={action!r}."}), summary="missing id")
        mid = int(mid_raw)
        if action == "get":
            m = await asyncio.to_thread(eng.get_mission, mid)
            if m is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Mission #{mid} not found."}), summary="not found")
            findings = await asyncio.to_thread(eng.list_findings, mid, limit=20)
            return ToolResult(ok=True, output=json.dumps({"ok": True, "mission": m, "findings": findings}, ensure_ascii=False), summary=f"mission #{mid}")
        if action == "pause":
            m = await asyncio.to_thread(eng.update_mission, mid, status="paused")
            return ToolResult(ok=m is not None, output=json.dumps({"ok": m is not None, "mission": m}, ensure_ascii=False), summary=f"paused #{mid}")
        if action == "resume":
            m = await asyncio.to_thread(eng.update_mission, mid, status="active")
            return ToolResult(ok=m is not None, output=json.dumps({"ok": m is not None, "mission": m}, ensure_ascii=False), summary=f"resumed #{mid}")
        if action == "run_now":
            res = await eng.run_mission_now(mid)
            return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"ran mission #{mid}")
        if action == "delete":
            ok = await asyncio.to_thread(eng.delete_mission, mid)
            return ToolResult(ok=ok, output=json.dumps({"ok": ok, "mission_id": mid}), summary=f"deleted #{mid}: {ok}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown action: {action}"}), summary="invalid action")

    def _tier_resolver(args: dict[str, Any]) -> ToolTier:
        act = str((args or {}).get("action") or "list").strip().lower()
        return ToolTier.READ_ONLY if act in ("list", "get", "findings") else ToolTier.SAFE_WRITE

    registry.register(
        ToolSpec(
            name="mission_manage",
            description=(
                "Manage Kiri's persistent autonomous Missions OS (multi-hour/multi-day background goals with "
                "incremental scratchpad memory and urgency-tagged findings)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "list", "get", "pause", "resume", "run_now", "delete", "findings"]},
                    "mission_id": {"type": "integer", "description": "Mission ID for get/pause/resume/run_now/delete/findings."},
                    "name": {"type": "string", "description": "Short mission title (for create)."},
                    "goal": {"type": "string", "description": "Persistent mission objective (for create)."},
                    "objective_criteria": {"type": "string", "description": "Optional completion criteria."},
                    "workspace_path": {"type": "string", "description": "Optional workspace path."},
                    "cadence_s": {"type": "number", "description": "Interval in seconds between cycles (default 1800)."},
                    "status": {"type": "string", "enum": list(VALID_MISSION_STATUSES)},
                    "limit": {"type": "integer", "description": "Max findings to return."},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            tier_resolver=_tier_resolver,
            handler=_handle,
            source="builtin",
            worker_allowed=True,
        )
    )
