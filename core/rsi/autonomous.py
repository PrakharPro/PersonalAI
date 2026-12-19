from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from core.bus import Event, EventBus, Priority
from core.rsi.config import RSIConfig, sanitize_rsi_text

logger = logging.getLogger(__name__)


class AutonomousRSIDaemon:
    """Zero-polling event-driven autonomous self-improvement & friction-capture daemon."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        orchestrator: Any,
        bus: EventBus | None = None,
        state: Any = None,
        project_orchestrator: Any = None,
        config: RSIConfig | Mapping[str, Any] | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.orchestrator = orchestrator
        self.bus = bus
        self.state = state
        self.project_orchestrator = project_orchestrator
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)
        self._now_utc_provider = now_utc_provider
        self._unsubscribers: list[Callable[[], None]] = []
        self._last_trigger_utc: datetime | None = None
        self._trigger_lock = asyncio.Lock()
        self._backlog_md_path = self.repo_root / "data" / "rsi_backlog.md"
        self._rollback_log_path = self.repo_root / "data" / "rsi_last_rollback.json"

    def _now_utc(self) -> datetime:
        now = self._now_utc_provider()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    async def start(self) -> None:
        await self.ingest_rollback_autopsy()
        await self._sync_backlog_markdown()
        if self.bus is None:
            return
        self._unsubscribers = [
            self.bus.subscribe("sense.idle.threshold", self._on_idle_threshold, priority=Priority.LOW, name="rsi_auto.sense_idle"),
            self.bus.subscribe("idle.threshold", self._on_idle_threshold, priority=Priority.LOW, name="rsi_auto.idle"),
            self.bus.subscribe("rsi.run.finished", self._on_rsi_finished, priority=Priority.LOW, name="rsi_auto.run_fin"),
            self.bus.subscribe("chat.turn.error", self._on_runtime_error, priority=Priority.LOW, name="rsi_auto.chat_err"),
            self.bus.subscribe("tool.error", self._on_runtime_error, priority=Priority.LOW, name="rsi_auto.tool_err"),
        ]

    async def stop(self) -> None:
        for unsub in self._unsubscribers:
            try:
                unsub()
            except Exception:
                pass
        self._unsubscribers.clear()

    async def _sync_backlog_markdown(self) -> None:
        if self.memory is None or not hasattr(self.memory, "render_rsi_backlog_markdown"):
            return
        try:
            await asyncio.to_thread(self.memory.render_rsi_backlog_markdown, self._backlog_md_path)
        except Exception:
            logger.debug("Failed rendering data/rsi_backlog.md", exc_info=True)

    async def ingest_rollback_autopsy(self) -> dict[str, Any] | None:
        """Inspect data/rsi_last_rollback.json on startup and enqueue a high-priority self-healing backlog item."""
        if self.memory is None or not hasattr(self.memory, "upsert_rsi_backlog_item"):
            return None
        if not self._rollback_log_path.is_file():
            return None
        try:
            raw = json.loads(self._rollback_log_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(raw, Mapping):
            return None
        rolled_at = str(raw.get("rolled_back_at") or "").strip()
        seen_key = "rsi_last_rollback_ingested_at"
        if hasattr(self.memory, "get_meta") and rolled_at and str(self.memory.get_meta(seen_key, "") or "") == rolled_at:
            return None

        reason = sanitize_rsi_text(raw.get("reason") or "Boot verification failed", max_len=240, single_line=True)
        stderr_tail = sanitize_rsi_text(raw.get("stderr_tail") or "", max_len=1200)
        run_id = raw.get("run_id")
        fp = hashlib.sha256(f"rollback:{run_id}:{rolled_at}:{reason}".encode("utf-8")).hexdigest()[:24]
        item = await asyncio.to_thread(
            self.memory.upsert_rsi_backlog_item,
            fingerprint=fp,
            title=f"Investigate & fix rollback from RSI #{run_id or '?'}",
            problem_statement=f"Previous upgrade rolled back ({reason}). Stderr tail: {stderr_tail}",
            source="rollback_autopsy",
            priority=9,
            suggested_files=[],
            evidence={"run_id": run_id, "rolled_back_at": rolled_at, "reason": reason},
            now=self._now_utc(),
        )
        if hasattr(self.memory, "set_meta") and rolled_at:
            await asyncio.to_thread(self.memory.set_meta, seen_key, rolled_at)
        await self._sync_backlog_markdown()
        return item

    async def record_friction(
        self,
        *,
        source: str,
        title: str,
        problem_statement: str,
        priority: int = 6,
        suggested_files: list[str] | tuple[str, ...] = (),
        evidence: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if self.memory is None or not hasattr(self.memory, "upsert_rsi_backlog_item"):
            return None
        clean_title = sanitize_rsi_text(title, max_len=160, single_line=True)
        clean_prob = sanitize_rsi_text(problem_statement, max_len=2000)
        fp = hashlib.sha256(f"{source}:{clean_title.lower()}".encode("utf-8")).hexdigest()[:24]
        item = await asyncio.to_thread(
            self.memory.upsert_rsi_backlog_item,
            fingerprint=fp,
            title=clean_title,
            problem_statement=clean_prob,
            source=source,
            priority=priority,
            suggested_files=suggested_files,
            evidence=evidence,
            now=self._now_utc(),
        )
        await self._sync_backlog_markdown()
        return item

    async def _on_runtime_error(self, event: Event) -> None:
        p = event.payload if isinstance(event.payload, Mapping) else {}
        err = sanitize_rsi_text(p.get("error") or p.get("message") or "", max_len=400, single_line=True)
        if not err:
            return
        tool_name = str(p.get("tool_name") or event.source or "runtime").strip()
        await self.record_friction(
            source="tool_friction" if event.topic == "tool.error" else "runtime_error",
            title=f"Recurring {tool_name} error: {err[:80]}",
            problem_statement=f"Observed {event.topic} in {tool_name}: {err}",
            priority=7,
            evidence={"topic": event.topic, "source": event.source, "error": err},
        )

    async def _on_rsi_finished(self, event: Event) -> None:
        p = event.payload if isinstance(event.payload, Mapping) else {}
        if str(p.get("status") or "").lower() == "failed":
            summary = sanitize_rsi_text(p.get("summary") or "", max_len=300, single_line=True)
            if summary and "No upgrade needed" not in summary:
                await self.record_friction(
                    source="runtime_error",
                    title=f"Failed RSI run #{p.get('run_id', '?')} ({p.get('slug', 'rsi')})",
                    problem_statement=summary,
                    priority=5,
                    evidence={"run_id": p.get("run_id"), "slug": p.get("slug")},
                )

    def _is_system_healthy_for_autonomous_rsi(self) -> bool:
        if self.state is None:
            return True
        if bool(getattr(self.state, "privacy_mode", False)):
            return False
        if bool(getattr(self.state, "battery_low", False)):
            return False
        if bool(getattr(self.state, "high_system_load", False)):
            return False
        return True

    async def _on_idle_threshold(self, event: Event) -> None:
        if not self.config.enabled:
            return
        if not (self.config.autonomous_idle_enabled or self.config.auto_diagnose_offpeak):
            return
        p = event.payload if isinstance(event.payload, Mapping) else {}
        try:
            idle_s = float(p.get("idle_seconds", p.get("threshold_seconds", p.get("threshold_s", 0.0))) or 0.0)
        except (TypeError, ValueError):
            idle_s = 0.0
        if idle_s < float(self.config.idle_autonomous_trigger_s):
            return
        await self.maybe_run_autonomous_cycle()

    async def maybe_run_autonomous_cycle(self) -> dict[str, Any] | None:
        if self.orchestrator is None or not self.config.enabled:
            return None
        if not self._is_system_healthy_for_autonomous_rsi():
            return None
        if self.orchestrator.is_busy():
            return None
        if self.project_orchestrator is not None and self.project_orchestrator.is_busy():
            return None

        async with self._trigger_lock:
            now_utc = self._now_utc()
            cd_min = max(0, int(self.config.autonomous_cooldown_minutes))
            if self._last_trigger_utc is not None and cd_min > 0:
                elapsed_s = (now_utc - self._last_trigger_utc).total_seconds()
                if 0.0 <= elapsed_s < float(cd_min * 60):
                    return None
            allowed, _reason = await self.orchestrator.check_budget_and_cooldown(
                trigger_source="self_diagnosis",
                now_utc=now_utc,
            )
            if not allowed:
                return None

            open_backlog: list[dict[str, Any]] = []
            if self.memory is not None and hasattr(self.memory, "list_rsi_backlog"):
                open_backlog = await asyncio.to_thread(
                    self.memory.list_rsi_backlog,
                    status="open",
                    limit=max(1, int(self.config.autonomous_batch_size)),
                )

            self._last_trigger_utc = now_utc
            max_items = max(1, int(self.config.autonomous_batch_size))
            goal_hint = (
                "Resolve top open autonomous RSI backlog items in parallel: "
                + "; ".join(f"#{it['id']} {it['title']}" for it in open_backlog[:max_items])
                if open_backlog
                else None
            )
            return await self.orchestrator.start_campaign(
                goal=goal_hint,
                max_items=max_items,
                trigger_source="self_diagnosis",
                backlog_items=open_backlog,
                thread_id="default",
            )
