from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any

from core.bus import Event, EventBus, Priority
from core.rsi.config import RSIConfig, sanitize_rsi_text

logger = logging.getLogger(__name__)

MIN_ERROR_OCCURRENCES_FOR_BACKLOG: int = 3

_TRANSIENT_ERROR_MARKERS: tuple[str, ...] = (
    "429",
    "rate limit",
    "quota",
    "timed out",
    "timeout",
    "cancelled",
    "canceled",
    "connection reset",
    "network",
    "temporarily unavailable",
    "502",
    "503",
    "504",
    "no upgrade needed",
    "does not exist",
    "file not found",
    "filenotfounderror",
)
_VOLATILE_TOKENS_RE: re.Pattern[str] = re.compile(
    r"0x[0-9a-fA-F]+|\b[0-9a-f]{8,}\b|\b\d+\b"
)


def _is_transient_runtime_error(err_text: str) -> bool:
    low = str(err_text or "").strip().lower()
    if not low:
        return True
    return any(marker in low for marker in _TRANSIENT_ERROR_MARKERS)


def _normalize_error_signature(tool_name: str, err_text: str) -> str:
    collapsed = _VOLATILE_TOKENS_RE.sub("#", str(err_text or "").strip().lower())
    collapsed = " ".join(collapsed.split())[:140]
    return f"{tool_name.strip().lower()}:{collapsed}"


class AutonomousRSIDaemon:
    """High-signal event-driven autonomous self-improvement & evidence-gated friction daemon."""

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
        min_error_occurrences: int = MIN_ERROR_OCCURRENCES_FOR_BACKLOG,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.orchestrator = orchestrator
        self.bus = bus
        self.state = state
        self.project_orchestrator = project_orchestrator
        self.config = config if isinstance(config, RSIConfig) else RSIConfig.from_mapping(config)
        self._now_utc_provider = now_utc_provider
        self.min_error_occurrences = max(1, int(min_error_occurrences))
        self._unsubscribers: list[Callable[[], None]] = []
        self._last_trigger_utc: datetime | None = None
        self._trigger_lock = asyncio.Lock()
        self._error_clusters: dict[str, dict[str, Any]] = {}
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
        # Deliberately does NOT subscribe to rsi.run.finished so failed RSI runs never spawn recursive backlog churn!
        self._unsubscribers = [
            self.bus.subscribe("sense.idle.threshold", self._on_idle_threshold, priority=Priority.LOW, name="rsi_auto.sense_idle"),
            self.bus.subscribe("idle.threshold", self._on_idle_threshold, priority=Priority.LOW, name="rsi_auto.idle"),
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
        """Inspect data/rsi_last_rollback.json on startup and enqueue a priority-9 self-healing backlog item."""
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
            evidence={"run_id": run_id, "rolled_back_at": rolled_at, "reason": reason, "occurrences": 1},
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
        priority: int = 7,
        suggested_files: list[str] | tuple[str, ...] = (),
        evidence: Mapping[str, Any] | None = None,
        fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        if self.memory is None or not hasattr(self.memory, "upsert_rsi_backlog_item"):
            return None
        clean_title = sanitize_rsi_text(title, max_len=160, single_line=True)
        clean_prob = sanitize_rsi_text(problem_statement, max_len=2000)
        fp = fingerprint or hashlib.sha256(f"{source}:{clean_title.lower()}".encode("utf-8")).hexdigest()[:24]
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
        if not err or _is_transient_runtime_error(err):
            return
        tool_name = str(p.get("tool_name") or event.source or "runtime").strip()
        sig = _normalize_error_signature(tool_name, err)
        fp = hashlib.sha256(f"{event.topic}:{sig}".encode("utf-8")).hexdigest()[:24]
        now_iso = self._now_utc().isoformat().replace("+00:00", "Z")

        cluster = self._error_clusters.get(fp)
        if cluster is None:
            cluster = {
                "count": 1,
                "first_seen": now_iso,
                "last_seen": now_iso,
                "sample_error": err,
                "tool_name": tool_name,
            }
            self._error_clusters[fp] = cluster
            if len(self._error_clusters) > 256:
                oldest_key = next(iter(self._error_clusters))
                if oldest_key != fp:
                    self._error_clusters.pop(oldest_key, None)
        else:
            cluster["count"] = int(cluster["count"]) + 1
            cluster["last_seen"] = now_iso
            cluster["sample_error"] = err

        occurrences = int(cluster["count"])
        if occurrences < self.min_error_occurrences:
            return

        await self.record_friction(
            source="tool_friction" if event.topic == "tool.error" else "runtime_error",
            title=f"Recurring {tool_name} error ({occurrences}x): {err[:80]}",
            problem_statement=(
                f"Observed {occurrences} occurrences of {event.topic} in {tool_name} "
                f"(first={cluster['first_seen']}, latest={now_iso}): {err}"
            ),
            priority=8 if occurrences >= 5 else 7,
            evidence={
                "topic": event.topic,
                "source": event.source,
                "error": err,
                "occurrences": occurrences,
                "first_seen": cluster["first_seen"],
                "last_seen": now_iso,
            },
            fingerprint=fp,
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

    @staticmethod
    def _filter_qualified_backlog(items: list[dict[str, Any]], *, min_occurrences: int) -> list[dict[str, Any]]:
        """Keep only high-signal actionable backlog items; reject noisy 1-off auto-captured churn."""
        qualified: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, Mapping):
                continue
            src = str(it.get("source") or "").strip().lower()
            prio = int(it.get("priority") or 0)
            ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
            occ = int(ev.get("occurrences") or 0) if isinstance(ev, Mapping) else 0
            if src in ("rollback_autopsy", "user_note", "user", "grand_architect"):
                qualified.append(dict(it))
            elif occ >= min_occurrences or prio >= 8:
                qualified.append(dict(it))
        return qualified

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
        conveyor = getattr(self.state, "architect_conveyor", None) if self.state is not None else None
        if conveyor is not None and callable(getattr(conveyor, "is_auto_drain_active", None)) and conveyor.is_auto_drain_active():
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

            raw_backlog: list[dict[str, Any]] = []
            if self.memory is not None and hasattr(self.memory, "list_rsi_backlog"):
                raw_backlog = await asyncio.to_thread(
                    self.memory.list_rsi_backlog,
                    status="open",
                    limit=max(10, int(self.config.autonomous_batch_size) * 3),
                )

            qualified_backlog = self._filter_qualified_backlog(
                raw_backlog,
                min_occurrences=self.min_error_occurrences,
            )
            # Zero empty-backlog hourly fishing expeditions: only run autonomous campaigns on concrete signal!
            if not qualified_backlog:
                return None

            allowed, _reason = await self.orchestrator.check_budget_and_cooldown(
                trigger_source="self_diagnosis",
                now_utc=now_utc,
            )
            if not allowed:
                return None

            self._last_trigger_utc = now_utc
            max_items = min(len(qualified_backlog), max(1, int(self.config.autonomous_batch_size)))
            selected = qualified_backlog[:max_items]
            goal_hint = "Resolve verified high-signal RSI backlog items in parallel: " + "; ".join(
                f"#{it['id']} {it['title']}" for it in selected
            )
            return await self.orchestrator.start_campaign(
                goal=goal_hint,
                max_items=max_items,
                trigger_source="self_diagnosis",
                backlog_items=selected,
                thread_id="default",
            )
