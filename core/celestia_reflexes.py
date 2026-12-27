from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority

logger = logging.getLogger("desktop_friend.celestia_reflexes")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REFLEX_AUDIT_PATH = PROJECT_ROOT / "data" / "celestia_reflex_audit.jsonl"

MAX_REFLEX_AUDIT_ENTRIES: Final[int] = 300
MAX_QUEUE_SIZE: Final[int] = 256
SHADE_IDS: Final[tuple[str, ...]] = ("reason", "space", "time", "life", "death", "economy")
_INVESTIGATOR_DEFAULT_ORDER: Final[tuple[str, ...]] = (
    "death",
    "reason",
    "space",
    "time",
    "life",
    "economy",
)
_SOFT_CAP_ADVISORY_PREFIX: Final[str] = "Token Soft-Cap Advisory ->"

_STOP_SENTINEL: Final[object] = object()
_STATE_SYNC_SENTINEL: Final[object] = object()

_ECONOMY_TOPIC_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:token|tokens|cost|budget|cap|soft[- ]cap|spend|billing|usd|quota|economy|throttle|dispensation)\b",
    re.I,
)

_SHADE_DOMAIN_KEYWORDS: Final[dict[str, tuple[str, ...]]] = {
    "death": (
        "bug",
        "crash",
        "error",
        "exception",
        "fail",
        "failure",
        "fault",
        "security",
        "vuln",
        "vulnerable",
        "arena",
        "immune",
        "regression",
        "sentinel",
        "audit",
        "damage",
        "corrupt",
        "leak",
        "deadlock",
    ),
    "reason": (
        "logic",
        "invariant",
        "design",
        "architecture",
        "algorithm",
        "root cause",
        "analysis",
        "spec",
        "plan",
        "proof",
        "race",
        "deadlock",
        "schema",
        "contract",
    ),
    "space": (
        "file",
        "path",
        "git",
        "diff",
        "branch",
        "worktree",
        "workspace",
        "disk",
        "repo",
        "patch",
        "edit",
        "write",
        "filesystem",
        "sandbox",
        "permission",
    ),
    "time": (
        "checkpoint",
        "rollback",
        "history",
        "timeline",
        "timeout",
        "latency",
        "slow",
        "stall",
        "schedule",
        "cadence",
        "cron",
        "rag",
        "index",
        "memory",
        "survival",
        "snapshot",
    ),
    "life": (
        "skill",
        "forge",
        "tool",
        "plugin",
        "playbook",
        "prompt",
        "evolve",
        "rsi",
        "upgrade",
        "synthesis",
        "build",
        "test",
        "pytest",
    ),
    "economy": (
        "token",
        "tokens",
        "cost",
        "budget",
        "cap",
        "soft-cap",
        "soft cap",
        "spend",
        "quota",
        "throttle",
        "usd",
        "billing",
        "roi",
        "bloat",
    ),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _emit_bus(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
    if bus is None:
        return
    ev = Event(topic=topic, payload=payload, source="celestia_reflexes", priority=priority)
    if hasattr(bus, "emit_nowait"):
        try:
            bus.emit_nowait(ev)
            return
        except Exception:
            pass
    if hasattr(bus, "publish"):
        try:
            asyncio.get_running_loop().create_task(bus.publish(ev))
        except Exception:
            pass


def _call_flexible(fn: Callable[..., Any], **kwargs: Any) -> Any:
    """Call a handler or duck-typed mock with only the keyword arguments it accepts."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    accepted = {
        name: val
        for name, val in kwargs.items()
        if name in params and params[name].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return fn(**accepted)


def _normalize_shade_id(token: str | None) -> str | None:
    if not token:
        return None
    low = str(token).strip().lstrip("@").lower()
    aliases = {
        "reason": "reason",
        "logos": "reason",
        "space": "space",
        "asmoday": "space",
        "time": "time",
        "istaroth": "time",
        "life": "life",
        "naberius": "life",
        "death": "death",
        "ronova": "death",
        "economy": "economy",
        "gremory": "economy",
    }
    return aliases.get(low)


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, bool) or val is None:
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


class TokenBudgetManager:
    """Tracks soft-cap breaches and applies non-destructive token throttling reflexes."""

    def __init__(
        self,
        *,
        hp: Any = None,
        token_optimizer: Any = None,
        compute_governor: Any = None,
        bus: Any = None,
        per_run_soft_cap_tokens: int = 120_000,
        daily_soft_cap_tokens: int = 50_000_000,
    ) -> None:
        self._hp = hp
        self._token_optimizer = token_optimizer
        self._compute_governor = compute_governor
        self._bus = bus
        self._per_run_soft_cap_tokens = max(1_000, int(per_run_soft_cap_tokens))
        self._daily_soft_cap_tokens = max(1_000, int(daily_soft_cap_tokens))
        self._lock = threading.RLock()
        self._throttled: bool = False
        self._throttle_count: int = 0
        self._throttled_shades: dict[str, dict[str, Any]] = {}
        self._reported_breaches: dict[str, dict[str, Any]] = {}

    @property
    def throttled(self) -> bool:
        with self._lock:
            return self._throttled

    @property
    def throttle_count(self) -> int:
        with self._lock:
            return self._throttle_count

    @property
    def throttled_shades(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._throttled_shades.items()}

    def report_soft_cap_breach(
        self,
        shade_id: str,
        *,
        daily_tokens: int = 0,
        run_tokens: int = 0,
        daily_cap: int | None = None,
        per_run_cap: int | None = None,
        severity: str = "soft_cap_exceeded",
        reason: str = "",
    ) -> dict[str, Any]:
        key = _normalize_shade_id(shade_id) or str(shade_id or "global").strip().lower() or "global"
        entry: dict[str, Any] = {
            "shade_id": key,
            "severity": str(severity or "soft_cap_exceeded"),
            "daily_tokens": max(0, _safe_int(daily_tokens)),
            "run_tokens": max(0, _safe_int(run_tokens)),
            "daily_cap": max(1, _safe_int(daily_cap, self._daily_soft_cap_tokens)),
            "per_run_cap": max(1, _safe_int(per_run_cap, self._per_run_soft_cap_tokens)),
            "reason": str(reason or f"Soft-cap breach reported for {key}").strip()[:240],
            "reported_at": _now_iso(),
            "breached": True,
        }
        with self._lock:
            self._reported_breaches[key] = entry
        return dict(entry)

    def clear_breach(self, shade_id: str | None = None) -> None:
        with self._lock:
            if shade_id is None:
                self._reported_breaches.clear()
            else:
                key = _normalize_shade_id(shade_id) or str(shade_id).strip().lower()
                self._reported_breaches.pop(key, None)

    def check_soft_cap_breaches(self) -> list[dict[str, Any]]:
        breaches_by_shade: dict[str, dict[str, Any]] = {}
        with self._lock:
            for k, v in self._reported_breaches.items():
                breaches_by_shade[k] = dict(v)

        hp = self._hp
        if hp is not None and hasattr(hp, "get_economy_status"):
            try:
                econ = hp.get_economy_status() or {}
                shades = econ.get("shades") if isinstance(econ, Mapping) else {}
                if isinstance(shades, Mapping):
                    for raw_sid, sc in shades.items():
                        sid = _normalize_shade_id(str(raw_sid)) or str(raw_sid).strip().lower()
                        if sid == "economy" or not isinstance(sc, Mapping):
                            continue
                        if sc.get("active_dispensation"):
                            continue
                        daily_used = _safe_int(sc.get("daily_used_tokens"))
                        run_used = _safe_int(sc.get("last_run_tokens"))
                        eff_daily = max(1, _safe_int(sc.get("effective_daily_cap_tokens"), self._daily_soft_cap_tokens))
                        eff_run = max(1, _safe_int(sc.get("effective_run_cap_tokens"), self._per_run_soft_cap_tokens))
                        over_daily = bool(sc.get("over_daily_soft_cap")) or daily_used > eff_daily
                        over_run = run_used > eff_run
                        if over_daily or over_run:
                            breaches_by_shade[sid] = {
                                "shade_id": sid,
                                "severity": "soft_cap_exceeded",
                                "daily_tokens": daily_used,
                                "run_tokens": run_used,
                                "daily_cap": eff_daily,
                                "per_run_cap": eff_run,
                                "reason": (
                                    f"{sid} exceeded soft cap "
                                    f"(daily={daily_used:,}/{eff_daily:,}, run={run_used:,}/{eff_run:,})"
                                ),
                                "breached": True,
                            }
            except Exception:
                logger.debug("TokenBudgetManager economy status check failed", exc_info=True)

        return list(breaches_by_shade.values())

    def has_soft_cap_breach(self) -> bool:
        return bool(self.check_soft_cap_breaches())

    def throttle(
        self,
        shade_id: str | None = None,
        *,
        reason: str = "",
        severity: str = "soft_cap_exceeded",
        daily_tokens: int = 0,
        run_tokens: int = 0,
    ) -> dict[str, Any]:
        key = _normalize_shade_id(shade_id) or (str(shade_id).strip().lower() if shade_id else "global")
        ts = _now_iso()
        eff_reason = str(reason or f"Token throttle engaged for {key} ({severity})").strip()[:280]
        with self._lock:
            self._throttled = True
            self._throttle_count += 1
            count = self._throttle_count
            rec = {
                "shade_id": key,
                "severity": str(severity or "soft_cap_exceeded"),
                "daily_tokens": max(0, _safe_int(daily_tokens)),
                "run_tokens": max(0, _safe_int(run_tokens)),
                "reason": eff_reason,
                "ts": ts,
            }
            self._throttled_shades[key] = rec

        opt_updated = False
        opt = self._token_optimizer
        if opt is not None and callable(getattr(opt, "configure", None)):
            try:
                _call_flexible(
                    opt.configure,
                    prefer_cheapest_for_easy=True,
                    dynamic_schema_pruning=True,
                    tool_output_compression=True,
                )
                opt_updated = True
            except Exception:
                logger.debug("TokenBudgetManager failed configuring token_optimizer", exc_info=True)

        result: dict[str, Any] = {
            "ok": True,
            "throttled": True,
            "shade_id": key,
            "severity": rec["severity"],
            "daily_tokens": rec["daily_tokens"],
            "run_tokens": rec["run_tokens"],
            "throttle_count": count,
            "optimizer_thrift_enabled": opt_updated,
            "reason": eff_reason,
            "ts": ts,
        }
        # CRITICAL: Never emit celestia.economy.advisory here to avoid feedback loops.
        _emit_bus(self._bus, "celestia.reflex.token_throttled", dict(result), priority=Priority.HIGH)
        return result

    def is_throttled(self, shade_id: str | None = None) -> bool:
        with self._lock:
            if shade_id is None:
                return self._throttled
            key = _normalize_shade_id(shade_id) or str(shade_id).strip().lower()
            return key in self._throttled_shades

    def release_throttle(self, shade_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if shade_id is None:
                self._throttled_shades.clear()
                self._reported_breaches.clear()
                self._throttled = False
            else:
                key = _normalize_shade_id(shade_id) or str(shade_id).strip().lower()
                self._throttled_shades.pop(key, None)
                self._reported_breaches.pop(key, None)
                self._throttled = bool(self._throttled_shades)
            return self.get_status()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "throttled": self._throttled,
                "throttle_count": self._throttle_count,
                "throttled_shades": {k: dict(v) for k, v in self._throttled_shades.items()},
                "reported_breaches": {k: dict(v) for k, v in self._reported_breaches.items()},
                "per_run_soft_cap_tokens": self._per_run_soft_cap_tokens,
                "daily_soft_cap_tokens": self._daily_soft_cap_tokens,
            }


ReflexHandler = Callable[[Event], Awaitable[dict[str, Any] | None] | dict[str, Any] | None]


@dataclass
class ReflexSpec:
    name: str
    description: str
    topics: tuple[str, ...]
    handler: ReflexHandler
    enabled: bool = True
    cooldown_s: float = 0.0
    trigger_count: int = 0
    error_count: int = 0
    last_triggered_at: str | None = None
    last_outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "topics": list(self.topics),
            "enabled": self.enabled,
            "cooldown_s": self.cooldown_s,
            "trigger_count": self.trigger_count,
            "error_count": self.error_count,
            "last_triggered_at": self.last_triggered_at,
            "last_outcome": self.last_outcome,
        }


@dataclass
class ReflexAuditEntry:
    id: str
    ts: str
    reflex_name: str
    trigger_topic: str
    outcome: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "reflex_name": self.reflex_name,
            "trigger_topic": self.trigger_topic,
            "outcome": self.outcome,
            "summary": self.summary,
            "details": dict(self.details),
        }


class ReflexAuditLog:
    """Thread-safe ring buffer of reflex audit records with optional JSONL persistence."""

    def __init__(
        self,
        audit_path: Path | str | None = None,
        *,
        max_entries: int = MAX_REFLEX_AUDIT_ENTRIES,
    ) -> None:
        self._path = Path(audit_path) if audit_path is not None else None
        self._max_entries = max(10, int(max_entries))
        self._lock = threading.RLock()
        self._entries: list[ReflexAuditEntry] = []
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        loaded: list[ReflexAuditEntry] = []
        try:
            for line in self._path.read_text(encoding="utf-8", errors="replace").splitlines():
                raw = line.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, Mapping):
                    continue
                loaded.append(
                    ReflexAuditEntry(
                        id=str(rec.get("id") or f"rfx_{uuid.uuid4().hex[:8]}"),
                        ts=str(rec.get("ts") or _now_iso()),
                        reflex_name=str(rec.get("reflex_name") or ""),
                        trigger_topic=str(rec.get("trigger_topic") or ""),
                        outcome=str(rec.get("outcome") or ""),
                        summary=str(rec.get("summary") or ""),
                        details=dict(rec.get("details") or {}) if isinstance(rec.get("details"), Mapping) else {},
                    )
                )
        except Exception:
            logger.warning("Failed loading ReflexAuditLog from %s", self._path, exc_info=True)
            return
        with self._lock:
            self._entries = loaded[-self._max_entries :]

    def _append_file_locked(self, entry: ReflexAuditEntry) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("Failed appending ReflexAuditEntry %s to %s", entry.id, self._path, exc_info=True)

    def record(
        self,
        *,
        reflex_name: str,
        trigger_topic: str,
        outcome: str,
        summary: str,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = ReflexAuditEntry(
            id=f"rfx_{uuid.uuid4().hex[:8]}",
            ts=_now_iso(),
            reflex_name=str(reflex_name or "").strip(),
            trigger_topic=str(trigger_topic or "").strip(),
            outcome=str(outcome or "").strip(),
            summary=str(summary or "").strip()[:320],
            details=dict(details or {}),
        )
        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
            self._append_file_locked(entry)
        return entry.to_dict()

    def list_entries(
        self,
        *,
        reflex_name: str | None = None,
        outcome: str | None = None,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        name_f = str(reflex_name or "").strip() or None
        out_f = str(outcome or "").strip() or None
        max_n = max(1, min(self._max_entries, int(limit or 60)))
        with self._lock:
            rows = list(reversed(self._entries))
        out: list[dict[str, Any]] = []
        for entry in rows:
            if name_f and entry.reflex_name != name_f:
                continue
            if out_f and entry.outcome != out_f:
                continue
            out.append(entry.to_dict())
            if len(out) >= max_n:
                break
        return out

    def count(
        self,
        *,
        reflex_name: str | None = None,
        outcome: str | None = None,
    ) -> int:
        name_f = str(reflex_name or "").strip() or None
        out_f = str(outcome or "").strip() or None
        with self._lock:
            return sum(
                1
                for e in self._entries
                if (name_f is None or e.reflex_name == name_f)
                and (out_f is None or e.outcome == out_f)
            )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


class ReflexEngine:
    """Strictly event-driven ambient reflex engine for Celestia (zero polling loops)."""

    def __init__(
        self,
        *,
        hp: Any = None,
        blackboard: Any = None,
        token_budget_manager: TokenBudgetManager | Any = None,
        token_optimizer: Any = None,
        compute_governor: Any = None,
        simulation_arena: Any = None,
        steward_engine: Any = None,
        bus: Any = None,
        audit_path: Path | str | None = None,
        reprobe_delay_s: float = 300.0,
        reprobe_timeout_s: float = 120.0,
        max_reprobe_attempts: int = 2,
        execute_reprobes: bool = True,
        reprobe_callback: Callable[..., Any] | None = None,
        token_throttle_cooldown_s: float = 60.0,
        arena_reprobe_cooldown_s: float = 300.0,
        reflex_timeout_s: float = 15.0,
        register_builtins: bool = True,
    ) -> None:
        self._hp = hp
        self._blackboard = blackboard
        self._token_optimizer = token_optimizer
        self._compute_governor = compute_governor
        self._simulation_arena = simulation_arena
        self._steward_engine = steward_engine
        self._bus = bus

        if token_budget_manager is not None:
            self.token_budget_manager = token_budget_manager
        else:
            self.token_budget_manager = TokenBudgetManager(
                hp=hp,
                token_optimizer=token_optimizer,
                compute_governor=compute_governor,
                bus=bus,
            )

        self.audit_log = ReflexAuditLog(audit_path=audit_path)

        self._reprobe_delay_s = max(0.0, float(reprobe_delay_s))
        self._reprobe_timeout_s = max(0.05, float(reprobe_timeout_s))
        self._max_reprobe_attempts = max(1, int(max_reprobe_attempts))
        self._execute_reprobes = bool(execute_reprobes)
        self._reprobe_callback = reprobe_callback
        self._token_throttle_cooldown_s = max(0.0, float(token_throttle_cooldown_s))
        self._arena_reprobe_cooldown_s = max(0.0, float(arena_reprobe_cooldown_s))
        self._reflex_timeout_s = max(0.05, float(reflex_timeout_s))

        self._lock = threading.RLock()
        self._registry: dict[str, ReflexSpec] = {}
        self._topic_to_reflexes: dict[str, list[str]] = {}
        self._last_throttle_by_shade: dict[str, float] = {}

        self._scheduled_reprobes: list[dict[str, Any]] = []
        self._reprobe_attempts_by_target: dict[str, list[float]] = {}
        self._seen_reprobe_source_runs: set[str] = set()
        self._reprobe_timers: dict[str, asyncio.TimerHandle] = {}
        self._reprobe_tasks: set[asyncio.Task[Any]] = set()

        self._attached_bus_id: int | None = None
        self._subscribed_topics: set[str] = set()
        self._unsubs: list[Callable[[], None]] = []

        self._running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[Any] | None = None
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

        if register_builtins:
            self._register_builtin_reflexes()
        if self._bus is not None:
            self.attach_bus(self._bus)

    # ------------------------------------------------------------------
    # Reflex Registry
    # ------------------------------------------------------------------

    def _register_builtin_reflexes(self) -> None:
        self.register_reflex(
            "token_throttle",
            self._reflex_token_throttle,
            topics=("celestia.economy.advisory", "celestia.token.soft_cap_breach"),
            description="Engages TokenBudgetManager throttling on soft-cap breach advisories.",
            enabled=True,
            cooldown_s=self._token_throttle_cooldown_s,
        )
        self.register_reflex(
            "blackboard_triage",
            self._reflex_blackboard_triage,
            topics=("celestia.blackboard.updated",),
            description="Auto-assigns open high/critical blackboard findings to available shade investigators.",
            enabled=True,
            cooldown_s=0.0,
        )
        self.register_reflex(
            "arena_reprobe",
            self._reflex_arena_reprobe,
            topics=("arena.finished", "celestia.arena.finished"),
            description="Schedules bounded re-probes for VULNERABLE arena targets.",
            enabled=True,
            cooldown_s=self._arena_reprobe_cooldown_s,
        )

    def register_reflex(
        self,
        name: str,
        handler: ReflexHandler,
        *,
        topics: Sequence[str] = (),
        description: str = "",
        enabled: bool = True,
        cooldown_s: float = 0.0,
    ) -> ReflexSpec:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Reflex name must not be empty.")
        clean_topics = tuple(dict.fromkeys(str(t).strip() for t in topics if str(t).strip()))
        spec = ReflexSpec(
            name=clean_name,
            description=str(description or "").strip(),
            topics=clean_topics,
            handler=handler,
            enabled=bool(enabled),
            cooldown_s=max(0.0, float(cooldown_s)),
        )
        bus_to_sub: Any = None
        new_topics: list[str] = []
        with self._lock:
            old = self._registry.get(clean_name)
            if old is not None:
                for t in old.topics:
                    lst = self._topic_to_reflexes.get(t)
                    if lst and clean_name in lst:
                        lst.remove(clean_name)
                        if not lst:
                            self._topic_to_reflexes.pop(t, None)
            self._registry[clean_name] = spec
            for t in clean_topics:
                lst = self._topic_to_reflexes.setdefault(t, [])
                if clean_name not in lst:
                    lst.append(clean_name)
                if self._bus is not None and self._attached_bus_id == id(self._bus) and t not in self._subscribed_topics:
                    new_topics.append(t)
            if new_topics:
                bus_to_sub = self._bus
        if bus_to_sub is not None:
            for t in new_topics:
                self._subscribe_topic(bus_to_sub, t)
        return spec

    def unregister_reflex(self, name: str) -> bool:
        clean_name = str(name or "").strip()
        with self._lock:
            spec = self._registry.pop(clean_name, None)
            if spec is None:
                return False
            for t in spec.topics:
                lst = self._topic_to_reflexes.get(t)
                if lst and clean_name in lst:
                    lst.remove(clean_name)
                    if not lst:
                        self._topic_to_reflexes.pop(t, None)
            return True

    def enable_reflex(self, name: str) -> bool:
        clean_name = str(name or "").strip()
        with self._lock:
            spec = self._registry.get(clean_name)
            if spec is None:
                return False
            spec.enabled = True
            return True

    def disable_reflex(self, name: str) -> bool:
        clean_name = str(name or "").strip()
        with self._lock:
            spec = self._registry.get(clean_name)
            if spec is None:
                return False
            spec.enabled = False
            return True

    def is_reflex_enabled(self, name: str) -> bool:
        clean_name = str(name or "").strip()
        with self._lock:
            spec = self._registry.get(clean_name)
            return bool(spec.enabled) if spec is not None else False

    def list_reflexes(self) -> list[dict[str, Any]]:
        with self._lock:
            return [spec.to_dict() for spec in self._registry.values()]

    def get_reflex(self, name: str) -> dict[str, Any] | None:
        clean_name = str(name or "").strip()
        with self._lock:
            spec = self._registry.get(clean_name)
            return spec.to_dict() if spec is not None else None

    # ------------------------------------------------------------------
    # Built-in Ambient Reflexes
    # ------------------------------------------------------------------

    async def _reflex_token_throttle(self, event: Event) -> dict[str, Any] | None:
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        severity = str(payload.get("severity") or "").strip().lower()
        daily_tokens = _safe_int(payload.get("daily_tokens"))
        run_tokens = _safe_int(payload.get("run_tokens"))
        daily_cap = _safe_int(payload.get("daily_soft_cap") or payload.get("daily_cap"))
        run_cap = _safe_int(payload.get("per_run_soft_cap") or payload.get("per_run_cap"))
        explicit_breach = bool(payload.get("breached"))

        is_breach = (
            event.topic == "celestia.token.soft_cap_breach"
            or severity == "soft_cap_exceeded"
            or (daily_cap > 0 and daily_tokens > daily_cap)
            or (run_cap > 0 and run_tokens > run_cap)
            or explicit_breach
        )
        if not is_breach:
            return {"triggered": False, "reason": "not_soft_cap_breach"}

        raw_shade = payload.get("target_shade_id") or payload.get("shade_id") or "global"
        shade_key = _normalize_shade_id(str(raw_shade)) or str(raw_shade).strip().lower() or "global"
        now_mono = time.monotonic()

        mgr = self.token_budget_manager
        already_throttled = False
        if mgr is not None and callable(getattr(mgr, "is_throttled", None)):
            try:
                already_throttled = bool(mgr.is_throttled(shade_key))
            except Exception:
                already_throttled = False
        elif mgr is not None:
            already_throttled = bool(getattr(mgr, "throttled", False))

        with self._lock:
            last_mono = self._last_throttle_by_shade.get(shade_key)
            if (
                already_throttled
                and self._token_throttle_cooldown_s > 0.0
                and last_mono is not None
                and (now_mono - last_mono) < self._token_throttle_cooldown_s
            ):
                return {"triggered": False, "reason": "cooldown_active", "shade_id": shade_key}
            self._last_throttle_by_shade[shade_key] = now_mono

        if mgr is None:
            return {"triggered": False, "reason": "no_token_budget_manager"}

        reason = str(
            payload.get("reason")
            or payload.get("advice")
            or f"Soft-cap breach detected for {shade_key} (daily={daily_tokens:,}, run={run_tokens:,})"
        ).strip()[:280]

        throttle_fn = getattr(mgr, "throttle", None) or getattr(mgr, "apply_throttle", None)
        if not callable(throttle_fn):
            return {"triggered": False, "reason": "token_budget_manager_missing_throttle"}

        res = _call_flexible(
            throttle_fn,
            shade_id=shade_key,
            reason=reason,
            severity=severity or "soft_cap_exceeded",
            daily_tokens=daily_tokens,
            run_tokens=run_tokens,
        )
        if inspect.isawaitable(res):
            res = await res
        details = dict(res) if isinstance(res, Mapping) else {"result": res}
        details.setdefault("shade_id", shade_key)
        return {
            "triggered": True,
            "summary": f"Throttled token budget for {shade_key} ({severity or 'soft_cap_exceeded'})",
            "details": details,
        }

    def _get_available_shades(self) -> list[str]:
        hp = self._hp
        if hp is None or not hasattr(hp, "get_status"):
            return list(_INVESTIGATOR_DEFAULT_ORDER)
        try:
            st = hp.get_status() or {}
            sh_map = st.get("shades") if isinstance(st, Mapping) else {}
            if not isinstance(sh_map, Mapping) or not sh_map:
                return list(_INVESTIGATOR_DEFAULT_ORDER)
            available: list[str] = []
            for sid in _INVESTIGATOR_DEFAULT_ORDER:
                info = sh_map.get(sid)
                if not isinstance(info, Mapping):
                    continue
                if str(info.get("status") or "active").lower() == "exiled":
                    continue
                if bool(info.get("autonomy_paused")):
                    continue
                available.append(sid)
            return available
        except Exception:
            logger.debug("Failed inspecting shade availability for triage", exc_info=True)
            return list(_INVESTIGATOR_DEFAULT_ORDER)

    def _select_investigator(self, item: Mapping[str, Any]) -> str | None:
        available = self._get_available_shades()
        if not available:
            return None

        target = _normalize_shade_id(item.get("target_shade_id"))
        if target and target in available:
            return target

        author = _normalize_shade_id(item.get("author_id"))
        text = f"{item.get('title') or ''} {item.get('body') or ''}".lower()
        is_economy_topic = bool(_ECONOMY_TOPIC_RE.search(text))

        # Count currently claimed open items per shade for load-balanced tie-breaking
        claimed_counts: dict[str, int] = {sid: 0 for sid in available}
        bb = self._blackboard
        if bb is not None and hasattr(bb, "list_items"):
            try:
                for row in bb.list_items(status="claimed", limit=120) or []:
                    cb = _normalize_shade_id(row.get("claimed_by"))
                    if cb in claimed_counts:
                        claimed_counts[cb] += 1
            except Exception:
                pass

        candidates = [sid for sid in available if sid != "economy"] if (not is_economy_topic and any(s != "economy" for s in available)) else list(available)
        if not candidates:
            candidates = list(available)

        order_idx = {sid: idx for idx, sid in enumerate(_INVESTIGATOR_DEFAULT_ORDER)}

        def _score_key(sid: str) -> tuple[int, int, int, int]:
            kw_score = sum(1 for kw in _SHADE_DOMAIN_KEYWORDS.get(sid, ()) if kw in text)
            non_author_bonus = 1 if (author and sid != author) else 0
            return (kw_score, non_author_bonus, -claimed_counts.get(sid, 0), -order_idx.get(sid, 99))

        return max(candidates, key=_score_key)

    async def _reflex_blackboard_triage(self, event: Event) -> dict[str, Any] | None:
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        action = str(payload.get("action") or "").strip().lower()
        if action not in ("post", "update", "state_sync"):
            return {"triggered": False, "reason": "ignored_action"}

        raw_item = payload.get("item")
        if not isinstance(raw_item, Mapping):
            return {"triggered": False, "reason": "missing_item"}

        item_id = str(raw_item.get("id") or "").strip()
        if not item_id:
            return {"triggered": False, "reason": "missing_item_id"}

        bb = self._blackboard
        if bb is None:
            return {"triggered": False, "reason": "no_blackboard"}

        live_item: Mapping[str, Any] = raw_item
        if hasattr(bb, "get_item"):
            try:
                fetched = bb.get_item(item_id)
                if fetched is None:
                    return {"triggered": False, "reason": "item_not_found"}
                live_item = fetched
            except Exception:
                live_item = raw_item

        status = str(live_item.get("status") or "open").strip().lower()
        kind = str(live_item.get("kind") or "finding").strip().lower()
        priority = str(live_item.get("priority") or "normal").strip().lower()
        title = str(live_item.get("title") or "").strip()

        if status != "open" or live_item.get("claimed_by"):
            return {"triggered": False, "reason": "already_claimed_or_closed"}
        if kind != "finding":
            return {"triggered": False, "reason": "not_finding"}
        if priority not in ("high", "critical"):
            return {"triggered": False, "reason": "priority_below_high"}
        if title.startswith(_SOFT_CAP_ADVISORY_PREFIX):
            return {"triggered": False, "reason": "soft_cap_advisory_skipped"}

        investigator = self._select_investigator(live_item)
        if not investigator:
            return {"triggered": False, "reason": "no_available_investigator"}

        assign_fn = getattr(bb, "assign", None) or getattr(bb, "claim", None)
        if not callable(assign_fn):
            return {"triggered": False, "reason": "blackboard_missing_assign_or_claim"}

        updated = assign_fn(item_id, investigator)
        if inspect.isawaitable(updated):
            updated = await updated
        if updated is None:
            return {"triggered": False, "reason": "assign_returned_none"}

        details = {
            "item_id": item_id,
            "investigator": investigator,
            "priority": priority,
            "kind": kind,
            "title": title[:120],
        }
        _emit_bus(self._bus, "celestia.reflex.blackboard_assigned", dict(details), priority=Priority.HIGH)
        return {
            "triggered": True,
            "summary": f"Assigned {priority} finding {item_id} to {investigator}",
            "details": details,
        }

    async def _reflex_arena_reprobe(self, event: Event) -> dict[str, Any] | None:
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        target = str(payload.get("target") or "").strip()
        if not target:
            return {"triggered": False, "reason": "missing_target"}

        verdict = str(payload.get("verdict") or "").strip().upper()
        probe_passed = payload.get("probe_passed")
        is_vulnerable = verdict == "VULNERABLE" or probe_passed is False
        if not is_vulnerable:
            return {"triggered": False, "reason": "not_vulnerable"}

        source_run_id = str(payload.get("run_id") or payload.get("id") or "").strip()
        kind = str(payload.get("kind") or "code").strip().lower() or "code"
        target_key = target.lower()
        now_mono = time.monotonic()

        reprobe_id = f"rpb_{uuid.uuid4().hex[:8]}"
        reprobe_run_id = f"reprobe_{reprobe_id}"

        with self._lock:
            if source_run_id and source_run_id in self._seen_reprobe_source_runs:
                return {"triggered": False, "reason": "source_run_already_seen", "target": target}
            # Skip if already scheduled or running for this target
            if any(
                r.get("target_key") == target_key and r.get("status") in ("scheduled", "running")
                for r in self._scheduled_reprobes
            ):
                return {"triggered": False, "reason": "already_scheduled", "target": target}

            # Prune expired attempts outside cooldown window
            attempts = self._reprobe_attempts_by_target.get(target_key, [])
            if self._arena_reprobe_cooldown_s > 0.0:
                attempts = [ts for ts in attempts if (now_mono - ts) < self._arena_reprobe_cooldown_s]
            if len(attempts) >= self._max_reprobe_attempts:
                self._reprobe_attempts_by_target[target_key] = attempts
                return {"triggered": False, "reason": "max_attempts_reached", "target": target}

            attempts.append(now_mono)
            self._reprobe_attempts_by_target[target_key] = attempts
            if source_run_id:
                self._seen_reprobe_source_runs.add(source_run_id)

            entry: dict[str, Any] = {
                "id": reprobe_id,
                "reprobe_run_id": reprobe_run_id,
                "source_run_id": source_run_id or None,
                "target": target,
                "target_key": target_key,
                "kind": kind,
                "verdict": verdict or "VULNERABLE",
                "status": "scheduled",
                "attempt": len(attempts),
                "scheduled_at": _now_iso(),
                "delay_s": self._reprobe_delay_s,
                "completed_at": None,
                "result_verdict": None,
                "error": None,
            }
            self._scheduled_reprobes.append(entry)
            if len(self._scheduled_reprobes) > 100:
                self._scheduled_reprobes = self._scheduled_reprobes[-100:]
            snap = {k: v for k, v in entry.items() if k != "target_key"}

        self._schedule_reprobe_timer(entry)
        _emit_bus(self._bus, "celestia.reflex.arena_reprobe_scheduled", dict(snap), priority=Priority.HIGH)
        return {
            "triggered": True,
            "summary": f"Scheduled arena re-probe {reprobe_id} for {target[:90]}",
            "details": snap,
        }

    def _schedule_reprobe_timer(self, entry: dict[str, Any]) -> None:
        if not self._execute_reprobes:
            return
        if self._reprobe_callback is None and self._simulation_arena is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        reprobe_id = str(entry["id"])

        def _fire() -> None:
            with self._lock:
                self._reprobe_timers.pop(reprobe_id, None)
            if self._stop_event is not None and self._stop_event.is_set():
                return
            task = loop.create_task(
                self.execute_scheduled_reprobe(reprobe_id),
                name=f"celestia:reprobe:{reprobe_id}",
            )
            with self._lock:
                self._reprobe_tasks.add(task)
            task.add_done_callback(self._discard_reprobe_task)

        handle = loop.call_later(self._reprobe_delay_s, _fire)
        with self._lock:
            self._reprobe_timers[reprobe_id] = handle

    def _discard_reprobe_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._reprobe_tasks.discard(task)

    def get_scheduled_reprobes(self, *, status: str | None = None) -> list[dict[str, Any]]:
        s_filter = str(status or "").strip().lower() or None
        with self._lock:
            rows = [
                {k: v for k, v in r.items() if k != "target_key"}
                for r in self._scheduled_reprobes
                if s_filter is None or str(r.get("status") or "").lower() == s_filter
            ]
        return rows

    async def execute_scheduled_reprobe(self, reprobe_id_or_target: str) -> dict[str, Any]:
        needle = str(reprobe_id_or_target or "").strip()
        target_entry: dict[str, Any] | None = None
        with self._lock:
            for r in reversed(self._scheduled_reprobes):
                if r.get("id") == needle or r.get("target") == needle:
                    if r.get("status") == "scheduled":
                        target_entry = r
                        break
            if target_entry is None:
                return {"ok": False, "error": "scheduled_reprobe_not_found", "key": needle}
            reprobe_id = str(target_entry["id"])
            handle = self._reprobe_timers.pop(reprobe_id, None)
            if handle is not None:
                handle.cancel()
            target_entry["status"] = "running"
            reprobe_run_id = str(target_entry["reprobe_run_id"])
            target = str(target_entry["target"])
            kind = str(target_entry["kind"])
            # Prevent infinite self-triggering BEFORE invoking stress_test / callback
            self._seen_reprobe_source_runs.add(reprobe_run_id)

        result_verdict: str | None = None
        error_msg: str | None = None
        res_payload: dict[str, Any] = {}
        try:
            if self._reprobe_callback is not None:
                raw_res = _call_flexible(
                    self._reprobe_callback,
                    target=target,
                    kind=kind,
                    run_id=reprobe_run_id,
                )
                if inspect.isawaitable(raw_res):
                    raw_res = await asyncio.wait_for(raw_res, timeout=self._reprobe_timeout_s)
                if isinstance(raw_res, Mapping):
                    res_payload = dict(raw_res)
                    rv = raw_res.get("verdict")
                    result_verdict = str(rv).upper() if rv is not None else None
            elif self._simulation_arena is not None and callable(getattr(self._simulation_arena, "stress_test", None)):
                raw_res = await asyncio.wait_for(
                    _call_flexible(
                        self._simulation_arena.stress_test,
                        target=target,
                        kind=kind,
                        run_id=reprobe_run_id,
                    ),
                    timeout=self._reprobe_timeout_s,
                )
                if isinstance(raw_res, Mapping):
                    res_payload = {k: v for k, v in raw_res.items() if k != "html_report"}
                    rv = raw_res.get("verdict")
                    result_verdict = str(rv).upper() if rv is not None else None
            else:
                error_msg = "no_reprobe_executor"
        except asyncio.CancelledError:
            with self._lock:
                target_entry["status"] = "cancelled"
            raise
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"[:240]

        with self._lock:
            target_entry["completed_at"] = _now_iso()
            target_entry["result_verdict"] = result_verdict
            target_entry["error"] = error_msg
            target_entry["status"] = "failed" if error_msg else "completed"
            snap = {k: v for k, v in target_entry.items() if k != "target_key"}

        self.audit_log.record(
            reflex_name="arena_reprobe",
            trigger_topic="celestia.reflex.arena_reprobe_execute",
            outcome="error" if error_msg else "completed",
            summary=(
                f"Re-probe {reprobe_id} failed for {target[:80]}: {error_msg}"
                if error_msg
                else f"Re-probe {reprobe_id} completed for {target[:80]} (verdict={result_verdict})"
            ),
            details={"reprobe": snap, "result": res_payload},
        )
        _emit_bus(self._bus, "celestia.reflex.arena_reprobe_completed", dict(snap), priority=Priority.NORMAL)
        return {"ok": error_msg is None, "reprobe": snap, "result": res_payload}

    # ------------------------------------------------------------------
    # Event Dispatch & Execution
    # ------------------------------------------------------------------

    async def _execute_reflex(self, spec: ReflexSpec, event: Event) -> dict[str, Any] | None:
        if not spec.enabled:
            return None
        try:
            maybe = spec.handler(event)
            res = await asyncio.wait_for(maybe, timeout=self._reflex_timeout_s) if inspect.isawaitable(maybe) else maybe
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"[:240]
            with self._lock:
                spec.error_count += 1
                spec.last_outcome = "error"
            entry = self.audit_log.record(
                reflex_name=spec.name,
                trigger_topic=event.topic,
                outcome="error",
                summary=f"Reflex '{spec.name}' raised {err_msg}",
                details={"error": err_msg},
            )
            logger.warning("Celestia reflex '%s' failed on topic '%s': %s", spec.name, event.topic, err_msg)
            return entry

        if not isinstance(res, Mapping) or not bool(res.get("triggered")):
            return None

        summary = str(res.get("summary") or f"Reflex '{spec.name}' triggered by {event.topic}").strip()[:320]
        details = dict(res.get("details") or {}) if isinstance(res.get("details"), Mapping) else {}
        ts = _now_iso()
        with self._lock:
            spec.trigger_count += 1
            spec.last_triggered_at = ts
            spec.last_outcome = "triggered"

        audit_entry = self.audit_log.record(
            reflex_name=spec.name,
            trigger_topic=event.topic,
            outcome="triggered",
            summary=summary,
            details=details,
        )
        _emit_bus(
            self._bus,
            "celestia.reflex.triggered",
            {
                "reflex_name": spec.name,
                "trigger_topic": event.topic,
                "summary": summary,
                "details": details,
                "audit_id": audit_entry["id"],
            },
            priority=Priority.NORMAL,
        )

        steward = self._steward_engine
        if steward is not None and callable(getattr(steward, "_record_ledger", None)):
            try:
                steward._record_ledger(
                    ring=0,
                    kind=f"celestia_reflex:{spec.name}",
                    title=f"Celestia reflex: {spec.name}",
                    summary=summary,
                    undoable=False,
                    metadata={"trigger_topic": event.topic, "audit_id": audit_entry["id"], **details},
                )
            except Exception:
                logger.debug("Failed recording reflex action on steward ledger", exc_info=True)

        return audit_entry

    async def handle_event(self, event: Event) -> list[dict[str, Any]]:
        with self._lock:
            names = list(self._topic_to_reflexes.get(event.topic, ()))
            specs = [self._registry[n] for n in names if n in self._registry and self._registry[n].enabled]
        if not specs:
            return []
        results: list[dict[str, Any]] = []
        for spec in specs:
            entry = await self._execute_reflex(spec, event)
            if entry is not None:
                results.append(entry)
        return results

    async def evaluate_state(self) -> list[dict[str, Any]]:
        """Reconcile current token budget, blackboard, and arena state (runs once on start or explicit call)."""
        results: list[dict[str, Any]] = []

        # 1. Token soft-cap breaches
        if self.is_reflex_enabled("token_throttle") and self.token_budget_manager is not None:
            breaches: Sequence[Mapping[str, Any]] = ()
            if callable(getattr(self.token_budget_manager, "check_soft_cap_breaches", None)):
                try:
                    breaches = list(self.token_budget_manager.check_soft_cap_breaches() or ())
                except Exception:
                    breaches = ()
            for b in breaches:
                ev = Event(
                    topic="celestia.token.soft_cap_breach",
                    payload=dict(b),
                    source="celestia_reflex_state_sync",
                    priority=Priority.HIGH,
                )
                results.extend(await self.handle_event(ev))

        # 2. Open high/critical blackboard findings
        if self.is_reflex_enabled("blackboard_triage") and self._blackboard is not None and hasattr(self._blackboard, "list_items"):
            try:
                open_findings = list(self._blackboard.list_items(status="open", kind="finding", limit=40) or ())
            except Exception:
                open_findings = []
            for item in open_findings:
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("priority") or "").lower() not in ("high", "critical"):
                    continue
                ev = Event(
                    topic="celestia.blackboard.updated",
                    payload={"action": "state_sync", "item": dict(item)},
                    source="celestia_reflex_state_sync",
                    priority=Priority.NORMAL,
                )
                results.extend(await self.handle_event(ev))

        # 3. Vulnerable arena runs
        if self.is_reflex_enabled("arena_reprobe") and self._simulation_arena is not None and hasattr(self._simulation_arena, "list_runs"):
            try:
                runs = list(self._simulation_arena.list_runs(limit=20) or ())
            except Exception:
                runs = []
            for run in runs:
                if not isinstance(run, Mapping):
                    continue
                verdict = str(run.get("verdict") or "").upper()
                if verdict == "VULNERABLE" or run.get("probe_passed") is False:
                    ev = Event(
                        topic="celestia.arena.finished",
                        payload=dict(run),
                        source="celestia_reflex_state_sync",
                        priority=Priority.NORMAL,
                    )
                    results.extend(await self.handle_event(ev))

        return results

    # ------------------------------------------------------------------
    # EventBus Integration & Background Worker Lifecycle
    # ------------------------------------------------------------------

    def _on_bus_event(self, ev: Event) -> None:
        if not self.is_running:
            return
        self.enqueue_event(ev)

    def _subscribe_topic(self, bus: Any, topic: str) -> None:
        if bus is None or not hasattr(bus, "subscribe"):
            return
        try:
            unsub = bus.subscribe(topic, self._on_bus_event, priority=Priority.LOW, name=f"celestia_reflexes:{topic}")
            with self._lock:
                self._subscribed_topics.add(topic)
                if callable(unsub):
                    self._unsubs.append(unsub)
        except Exception:
            logger.debug("ReflexEngine failed subscribing to topic %s", topic, exc_info=True)

    def _unsubscribe_all(self) -> None:
        with self._lock:
            unsubs = list(self._unsubs)
            self._unsubs.clear()
            self._subscribed_topics.clear()
            self._attached_bus_id = None
        for unsub in unsubs:
            try:
                unsub()
            except Exception:
                pass

    def attach_bus(self, bus: Any) -> None:
        if bus is None:
            return
        bid = id(bus)
        with self._lock:
            if self._attached_bus_id == bid:
                return
            had_other = self._attached_bus_id is not None
        if had_other:
            self._unsubscribe_all()
        with self._lock:
            self._bus = bus
            self._attached_bus_id = bid
            topics = list(self._topic_to_reflexes.keys())
        for topic in topics:
            self._subscribe_topic(bus, topic)

    @property
    def is_running(self) -> bool:
        return bool(self._running and self._task is not None and not self._task.done())

    def _put_item_nowait(self, item: Any) -> bool:
        q = self._queue
        if q is None:
            return False
        try:
            q.put_nowait(item)
            return True
        except asyncio.QueueFull:
            logger.warning("ReflexEngine queue full (%d); dropping item", MAX_QUEUE_SIZE)
            return False

    def enqueue_event(self, event: Event) -> bool:
        q = self._queue
        loop = self._loop
        if q is None or not self._running:
            return False
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if loop is not None and running_loop is not loop:
            try:
                loop.call_soon_threadsafe(self._put_item_nowait, event)
                return True
            except RuntimeError:
                return False
        return self._put_item_nowait(event)

    def notify_state_change(self) -> bool:
        q = self._queue
        loop = self._loop
        if q is None or not self._running:
            return False
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if loop is not None and running_loop is not loop:
            try:
                loop.call_soon_threadsafe(self._put_item_nowait, _STATE_SYNC_SENTINEL)
                return True
            except RuntimeError:
                return False
        return self._put_item_nowait(_STATE_SYNC_SENTINEL)

    async def _worker_loop(self) -> None:
        q = self._queue
        if q is None:
            return
        while True:
            item = await q.get()
            try:
                if item is _STOP_SENTINEL:
                    return
                if item is _STATE_SYNC_SENTINEL:
                    await self.evaluate_state()
                elif isinstance(item, Event):
                    await self.handle_event(item)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("ReflexEngine worker loop error", exc_info=True)
            finally:
                q.task_done()

    async def start(self, *, run_initial_sync: bool = True) -> asyncio.Task[None]:
        if self.is_running and self._task is not None:
            return self._task
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=MAX_QUEUE_SIZE)
        self._stop_event = asyncio.Event()
        self._running = True
        if self._bus is not None:
            self.attach_bus(self._bus)
        if run_initial_sync:
            self._put_item_nowait(_STATE_SYNC_SENTINEL)
        self._task = asyncio.create_task(self._worker_loop(), name="celestia:reflexes")
        return self._task

    async def wait_idle(self, timeout: float = 2.0) -> bool:
        q = self._queue
        if q is None:
            return True
        try:
            await asyncio.wait_for(q.join(), timeout=max(0.01, float(timeout)))
            return True
        except TimeoutError:
            return False

    async def stop(self) -> None:
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()

        with self._lock:
            timers = list(self._reprobe_timers.values())
            self._reprobe_timers.clear()
            reprobe_tasks = list(self._reprobe_tasks)
            self._reprobe_tasks.clear()
        for handle in timers:
            try:
                handle.cancel()
            except Exception:
                pass
        for rtask in reprobe_tasks:
            rtask.cancel()
        if reprobe_tasks:
            await asyncio.gather(*reprobe_tasks, return_exceptions=True)

        task = self._task
        q = self._queue
        if task is not None and not task.done():
            if q is not None:
                try:
                    q.put_nowait(_STOP_SENTINEL)
                except asyncio.QueueFull:
                    task.cancel()
            else:
                task.cancel()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self._task = None
        self._queue = None
        self._stop_event = None
        self._loop = None
        self._unsubscribe_all()

    def get_status(self) -> dict[str, Any]:
        return {
            "running": self.is_running,
            "reflexes": self.list_reflexes(),
            "audit_count": self.audit_log.count(),
            "scheduled_reprobes": len(self.get_scheduled_reprobes(status="scheduled")),
            "token_budget": (
                self.token_budget_manager.get_status()
                if self.token_budget_manager is not None and hasattr(self.token_budget_manager, "get_status")
                else None
            ),
        }
