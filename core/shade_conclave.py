from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
import hashlib
import inspect
import json
import logging
import math
from pathlib import Path
import re
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority
from core.router_intel import estimate_cost_usd
from core.shades import (
    HeavenlyPrinciples,
    SHADE_ALIASES,
    SHADE_DOSSIERS,
    SHADE_IDS,
    Shade,
    ShadeStreamSanitizer,
    strip_shade_stance_tag,
)
from core.token_budget import (
    BudgetDecision,
    ThrottleLevel,
    TokenBudgetManager,
    policy_for_level,
    stricter_throttle,
)
from core.tools.policy import normalize_trust_mode
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.shade_conclave")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONCLAVE_ARCHIVE_PATH = PROJECT_ROOT / "data" / "shade_conclaves.jsonl"
DEFAULT_QUORUM_LEDGER_PATH = PROJECT_ROOT / "data" / "celestia_quorum_ledger.jsonl"
CORE_SHADE_IDS: Final[tuple[str, ...]] = ("reason", "space", "time", "life", "death")
DEFAULT_RITUAL_ESSENCE_POOL: Final[int] = 100
SHADE_SUMMON_RITUAL_CONFIG: Final[dict[str, dict[str, Any]]] = {
    "reason": {"ritual_cost": 25, "cooldown_s": 45, "ritual_name": "Syllogism Invocation"},
    "space": {"ritual_cost": 20, "cooldown_s": 35, "ritual_name": "Rift Tether"},
    "time": {"ritual_cost": 20, "cooldown_s": 40, "ritual_name": "Astrolabe Recall"},
    "life": {"ritual_cost": 25, "cooldown_s": 45, "ritual_name": "Alchemical Summons"},
    "death": {"ritual_cost": 30, "cooldown_s": 50, "ritual_name": "Eclipse Call"},
    "economy": {"ritual_cost": 15, "cooldown_s": 30, "ritual_name": "Ledger Writ"},
}
HANDOFF_COURTESY_STATUTE_ID: Final[str] = "law_1cf06b"
_VALID_VOTE_POSITIONS: Final[dict[str, str]] = {
    "aye": "aye",
    "yes": "aye",
    "for": "aye",
    "nay": "nay",
    "no": "nay",
    "against": "nay",
    "abstain": "abstain",
}
_EXPLICIT_ROUND_NUM_RE = re.compile(r"^(?:(?:round|rnd|r)[_\-\s]*)?(\d+)$", re.I)
_QUORUM_PATH_LOCKS_GUARD = threading.Lock()
_QUORUM_PATH_LOCKS: dict[Path, threading.RLock] = {}


def _get_quorum_path_lock(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _QUORUM_PATH_LOCKS_GUARD:
        lock = _QUORUM_PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _QUORUM_PATH_LOCKS[resolved] = lock
        return lock


DEFAULT_CONCLAVE_TURN_TIMEOUT_S = 60.0
DEFAULT_CONCLAVE_ACCORD_TIMEOUT_S = 45.0

_INCIDENT_SIGNALS_RE = re.compile(
    r"\b(?:regression|crash|broken|rollback|leak|sentinel|failed|failure|corrupt|deadlock|outage|bug|error)\b",
    re.I,
)

_DOMAIN_KEYWORDS: Final[dict[str, re.Pattern[str]]] = {
    "reason": re.compile(r"\b(?:logic|reason|invariant|proof|architecture|design|plan|council|tot|complexity|race|trade-?off|research|routing)\b", re.I),
    "space": re.compile(r"\b(?:file|diff|git|port|shell|terminal|browser|gui|window|build|test|pytest|path|disk|workspace|viewport|app)\b", re.I),
    "time": re.compile(r"\b(?:memory|recall|checkpoint|rollback|history|commit|timeline|rag|foresight|mission|schedule|past|regression|archive|workflow)\b", re.I),
    "life": re.compile(r"\b(?:forge|tool|skill|prompt|evolver|team|subagent|rsi|upgrade|spawn|synthesize|birth|template|genome)\b", re.I),
    "death": re.compile(r"\b(?:arena|red\s*team|blue\s*team|immune|heal|sentinel|governor|kill|leak|prune|verify|probe|audit|security)\b", re.I),
    "economy": re.compile(r"\b(?:token|soft\s*cap|dispensation|bypass|thrift|cost|spend|economy|gremory|budget|cache|waste|subagent\s*fan-?out)\b", re.I),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp(val: int | float, lo: int = -100, hi: int = 100) -> int:
    return max(lo, min(hi, int(round(val))))


@dataclass(slots=True)
class ActiveMeetingHandle:
    meeting_id: str
    record: dict[str, Any]
    intervention_queue: list[dict[str, Any]] = field(default_factory=list)
    supervised: bool = False
    run_id: str | None = None
    turn_seq: int = 0


class OversightState(str, Enum):
    HEALTHY = "healthy"
    WATCH = "watch"
    CRITICAL = "critical"
    VOID_OVERSIGHT = "void_oversight"


class Conclave:
    """Global economy arbiter aggregating Shade budgets and enforcing the void oversight rule (bb_f1281be5)."""

    def __init__(
        self,
        budget_manager: TokenBudgetManager | None = None,
        *,
        hp: HeavenlyPrinciples | None = None,
        shades: Sequence[Shade] = (),
        aggregate_daily_cap: int | None = None,
        watch_utilization_threshold: float = 0.70,
        critical_utilization_threshold: float = 0.85,
        void_utilization_threshold: float = 0.90,
        void_breaching_shades_threshold: int = 3,
        steward_shade_id: str = "economy",
        steward_active: bool = True,
        event_bus: Any = None,
    ) -> None:
        self._hp = hp
        if budget_manager is not None:
            self._budget_manager = budget_manager
        elif hp is not None and hasattr(hp, "token_budget"):
            self._budget_manager = hp.token_budget
        else:
            self._budget_manager = TokenBudgetManager(event_bus=event_bus)
        self._aggregate_daily_cap = max(1, int(aggregate_daily_cap)) if aggregate_daily_cap is not None else None
        self._watch_threshold = max(0.05, min(1.0, float(watch_utilization_threshold)))
        self._critical_threshold = max(self._watch_threshold, min(1.0, float(critical_utilization_threshold)))
        self._void_threshold = max(self._critical_threshold, min(1.0, float(void_utilization_threshold)))
        self._void_breaching_threshold = max(1, int(void_breaching_shades_threshold))
        self._steward_shade_id = self._budget_manager.resolve_shade_id(steward_shade_id)
        self._steward_active = bool(steward_active)
        self._steward_reason = ""
        self._manual_void_oversight = False
        self._manual_void_reason = ""
        self._event_bus = event_bus if event_bus is not None else getattr(hp, "_event_bus", None)
        self._lock = threading.RLock()
        self._shades: dict[str, Shade] = {}
        self._last_state: OversightState = OversightState.HEALTHY
        self._void_blocks_count: int = 0
        for sh in shades:
            self.register_shade(sh)

    @property
    def budget_manager(self) -> TokenBudgetManager:
        return self._budget_manager

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        bus = self._event_bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="shade_conclave", priority=priority)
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

    def register_shade(self, shade: Shade) -> None:
        with self._lock:
            shade.attach_budget_manager(self._budget_manager)
            shade.attach_conclave(self)
            self._shades[shade.shade_id] = shade
            # Ensure shade exists in budget manager state
            self._budget_manager.get_shade_status(shade.shade_id)

    def set_steward_active(self, active: bool, *, reason: str = "") -> dict[str, Any]:
        with self._lock:
            self._steward_active = bool(active)
            self._steward_reason = str(reason or "").strip()
        return self.evaluate_oversight()

    def enter_void_oversight(self, reason: str = "Manual void oversight engaged.") -> dict[str, Any]:
        with self._lock:
            self._manual_void_oversight = True
            self._manual_void_reason = str(reason or "Manual void oversight engaged.").strip()
        return self.evaluate_oversight()

    def clear_void_oversight(self, reason: str = "") -> dict[str, Any]:
        with self._lock:
            self._manual_void_oversight = False
            self._manual_void_reason = str(reason or "").strip()
        return self.evaluate_oversight()

    def _is_steward_live_locked(self) -> tuple[bool, str]:
        if not self._steward_active:
            return False, (self._steward_reason or f"Economy steward '{self._steward_shade_id}' is inactive.")
        if self._hp is not None:
            try:
                steward_info = self._hp.get_shade(self._steward_shade_id)
                if steward_info.get("status") == "exiled":
                    return False, f"Economy steward '{steward_info.get('name', self._steward_shade_id)}' is exiled."
                if steward_info.get("autonomy_paused"):
                    return False, f"Economy steward '{steward_info.get('name', self._steward_shade_id)}' is paused."
            except Exception:
                pass
        return True, ""

    def _tracked_consumer_ids_locked(self) -> list[str]:
        all_ids: set[str] = set(self._shades.keys())
        all_ids.update(self._budget_manager.known_shades())
        if self._hp is not None:
            all_ids.update(SHADE_IDS)
        consumers = sorted(sid for sid in all_ids if sid != self._steward_shade_id)
        if consumers:
            return consumers
        return sorted(all_ids)

    def evaluate_oversight(self) -> dict[str, Any]:
        transition: tuple[str, str] | None = None
        with self._lock:
            consumer_ids = self._tracked_consumer_ids_locked()
            statuses = {sid: self._budget_manager.get_shade_status(sid) for sid in consumer_ids}
            agg_used = sum(int(st["tokens_used"]) for st in statuses.values())
            sum_caps = sum(int(st["effective_cap"]) for st in statuses.values())
            agg_cap = int(self._aggregate_daily_cap) if self._aggregate_daily_cap is not None else sum_caps
            agg_rem = max(0, agg_cap - agg_used)
            agg_util = (float(agg_used) / float(agg_cap)) if agg_cap > 0 else 0.0

            breaching = [sid for sid, st in statuses.items() if bool(st["breached"]) or int(st["remaining_tokens"]) <= 0]
            throttled = [sid for sid, st in statuses.items() if str(st["throttle_level"]) != ThrottleLevel.NONE.value]
            predicted = [
                sid
                for sid, st in statuses.items()
                if bool((st.get("forecast") or {}).get("will_breach_within_n"))
            ]

            steward_live, steward_note = self._is_steward_live_locked()
            reasons: list[str] = []
            if self._manual_void_oversight:
                reasons.append(self._manual_void_reason or "Manual void oversight engaged.")
            if not steward_live:
                reasons.append(steward_note or "Economy oversight void: steward unavailable.")
            if agg_cap > 0 and agg_util >= self._void_threshold:
                reasons.append(
                    f"Aggregate economy utilization {agg_util * 100:.1f}% >= {self._void_threshold * 100:.0f}% "
                    f"({agg_used:,}/{agg_cap:,} tokens)."
                )
            if len(breaching) >= self._void_breaching_threshold:
                reasons.append(
                    f"{len(breaching)} shades breached daily caps ({', '.join(breaching)}); "
                    f"threshold is {self._void_breaching_threshold}."
                )

            if reasons:
                state = OversightState.VOID_OVERSIGHT
            elif agg_util >= self._critical_threshold or len(breaching) >= 2:
                state = OversightState.CRITICAL
                reasons.append(
                    f"Critical economy pressure: {agg_util * 100:.1f}% used, {len(breaching)} breaching shade(s)."
                )
            elif agg_util >= self._watch_threshold or len(breaching) >= 1 or len(predicted) >= 2:
                state = OversightState.WATCH
                reasons.append(
                    f"Elevated economy watch: {agg_util * 100:.1f}% used, "
                    f"{len(breaching)} breaching, {len(predicted)} predicted to breach soon."
                )
            else:
                state = OversightState.HEALTHY

            if state != self._last_state:
                transition = (self._last_state.value, state.value)
                self._last_state = state

            report = {
                "ok": True,
                "state": state.value,
                "void_oversight": state == OversightState.VOID_OVERSIGHT,
                "steward_shade_id": self._steward_shade_id,
                "steward_live": steward_live,
                "aggregate_used_tokens": agg_used,
                "aggregate_effective_cap_tokens": agg_cap,
                "aggregate_remaining_tokens": agg_rem,
                "aggregate_utilization_ratio": round(agg_util, 4),
                "breaching_shades": breaching,
                "throttled_shades": throttled,
                "predicted_breach_shades": predicted,
                "void_blocks_count": self._void_blocks_count,
                "reasons": reasons,
                "tracked_shades": consumer_ids,
                "shades": statuses,
            }

        if transition is not None:
            self._emit(
                "celestia.conclave.oversight_state_changed",
                {
                    "previous_state": transition[0],
                    "new_state": transition[1],
                    "reasons": report["reasons"],
                    "aggregate_utilization_ratio": report["aggregate_utilization_ratio"],
                    "breaching_shades": report["breaching_shades"],
                },
                priority=Priority.HIGH if report["void_oversight"] else Priority.NORMAL,
            )
        return report

    def is_void_oversight(self) -> bool:
        return bool(self.evaluate_oversight()["void_oversight"])

    def authorize_context(
        self,
        shade_id: str,
        tokens_requested: int,
        *,
        essential: bool = False,
        horizon_turns: int | None = None,
    ) -> dict[str, Any]:
        sid = self._budget_manager.resolve_shade_id(shade_id)
        req = max(0, int(tokens_requested))
        oversight = self.evaluate_oversight()
        if oversight["void_oversight"] and not essential:
            base_dec = self._budget_manager.check_budget(
                sid,
                req,
                essential=False,
                horizon_turns=horizon_turns,
            )
            detail = "; ".join(oversight["reasons"]) or "Aggregate economy is in void oversight."
            reason = f"Conclave VOID_OVERSIGHT blocked new context for {sid} (Gremory oversight void): {detail}"
            blocked_dec = BudgetDecision(
                allowed=False,
                shade_id=sid,
                tokens_requested=req,
                tokens_used=base_dec.tokens_used,
                daily_cap=base_dec.daily_cap,
                effective_cap=base_dec.effective_cap,
                remaining_tokens=base_dec.remaining_tokens,
                utilization_ratio=base_dec.utilization_ratio,
                throttle_level=ThrottleLevel.BLOCKED,
                policy=policy_for_level(ThrottleLevel.BLOCKED),
                forecast=base_dec.forecast,
                reason=reason,
                essential_override=False,
                void_oversight_blocked=True,
            )
            with self._lock:
                self._void_blocks_count += 1
            self._emit(
                "celestia.conclave.void_oversight_blocked",
                {
                    "shade_id": sid,
                    "tokens_requested": req,
                    "reason": reason,
                    "oversight_state": OversightState.VOID_OVERSIGHT.value,
                },
                priority=Priority.HIGH,
            )
            return {
                "allowed": False,
                "blocked": True,
                "void_oversight": True,
                "oversight_state": OversightState.VOID_OVERSIGHT.value,
                "throttle_level": ThrottleLevel.BLOCKED.value,
                "reason": reason,
                "decision": blocked_dec,
                "oversight": oversight,
            }

        dec = self._budget_manager.check_budget(
            sid,
            req,
            essential=essential,
            horizon_turns=horizon_turns,
        )
        if oversight["state"] == OversightState.CRITICAL.value and dec.throttle_level == ThrottleLevel.NONE:
            elevated = stricter_throttle(dec.throttle_level, ThrottleLevel.SOFT)
            dec = BudgetDecision(
                allowed=dec.allowed,
                shade_id=dec.shade_id,
                tokens_requested=dec.tokens_requested,
                tokens_used=dec.tokens_used,
                daily_cap=dec.daily_cap,
                effective_cap=dec.effective_cap,
                remaining_tokens=dec.remaining_tokens,
                utilization_ratio=dec.utilization_ratio,
                throttle_level=elevated,
                policy=policy_for_level(elevated),
                forecast=dec.forecast,
                reason=f"{dec.reason} [Conclave CRITICAL economy elevated throttle to soft]",
                essential_override=dec.essential_override,
                void_oversight_blocked=False,
            )
        return {
            "allowed": dec.allowed,
            "blocked": not dec.allowed,
            "void_oversight": bool(oversight["void_oversight"]),
            "oversight_state": oversight["state"],
            "throttle_level": dec.throttle_level.value,
            "reason": dec.reason,
            "decision": dec,
            "oversight": oversight,
        }

    check_shade_context = authorize_context

    def record_shade_burn(
        self,
        shade_id: str,
        tokens_used: int,
        *,
        turn_increment: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        receipt = self._budget_manager.record_burn(
            shade_id,
            tokens_used,
            turn_increment=turn_increment,
            metadata=metadata,
        )
        oversight = self.evaluate_oversight()
        receipt["oversight_state"] = oversight["state"]
        receipt["void_oversight"] = oversight["void_oversight"]
        return receipt

    def on_shade_burn(self, shade_id: str, tokens_used: int) -> dict[str, Any]:
        del shade_id, tokens_used
        return self.evaluate_oversight()

    def get_economy_snapshot(self) -> dict[str, Any]:
        return self.evaluate_oversight()


class ConclaveQuorumLedger:
    """Append-only, hash-chained JSONL quorum & Handoff Courtesy Statute (law_1cf06b) ledger."""

    def __init__(
        self,
        ledger_path: Path | str | None = None,
        *,
        core_shades: Sequence[str] = CORE_SHADE_IDS,
        quorum_threshold: int | None = None,
        event_bus: Any = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._ledger_path = Path(ledger_path) if ledger_path is not None else DEFAULT_QUORUM_LEDGER_PATH
        canon_core: list[str] = []
        for raw_sid in core_shades:
            sid = self._resolve_shade_id(raw_sid)
            if sid not in canon_core:
                canon_core.append(sid)
        if not canon_core:
            raise ValueError("core_shades must contain at least one Shade id.")
        self._core_shades: tuple[str, ...] = tuple(canon_core)
        self._quorum_threshold = (
            max(1, int(quorum_threshold))
            if quorum_threshold is not None
            else (len(self._core_shades) // 2) + 1
        )
        self._event_bus = event_bus
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = _get_quorum_path_lock(self._ledger_path.resolve())
        with self._lock:
            self._reset_state_locked()
            self._sync_from_disk_locked()

    @property
    def ledger_path(self) -> Path:
        return self._ledger_path

    @property
    def core_shades(self) -> tuple[str, ...]:
        return self._core_shades

    @property
    def quorum_threshold(self) -> int:
        return self._quorum_threshold

    def _reset_state_locked(self) -> None:
        self._file_offset: int = 0
        self._last_hash: str = "GENESIS"
        self._seen_keys: dict[str, dict[str, Any]] = {}
        self._round_order: dict[str, int] = {}
        self._recorded_rounds: set[str] = set()
        self._max_recorded_round_ordinal: int = 0
        self._current_round_id: str | None = None
        self._round_attendance: dict[str, set[str]] = {}
        self._round_votes: dict[str, dict[str, dict[str, str]]] = {}
        self._handoffs_issued_counts: dict[str, int] = {}
        self._handoffs_completed_counts: dict[str, int] = {}
        self._handoffs_by_id: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _resolve_shade_id(raw: str) -> str:
        clean = str(raw or "").strip().lstrip("@").lower()
        if not clean:
            raise ValueError("shade_id must not be empty.")
        return SHADE_ALIASES.get(clean, clean)

    @staticmethod
    def _normalize_round_id(round_id: str | int) -> str:
        rid = str(round_id if round_id is not None else "").strip()
        if not rid:
            raise ValueError("round_id must not be empty.")
        return rid

    def _ts_now(self) -> str:
        return self._clock().astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _compute_entry_hash(entry: Mapping[str, Any]) -> str:
        payload = {k: v for k, v in entry.items() if k != "entry_hash"}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _peek_ordinal_locked(self, rid: str) -> int:
        if rid in self._round_order:
            return self._round_order[rid]
        match = _EXPLICIT_ROUND_NUM_RE.match(rid)
        if match:
            num = int(match.group(1))
            if num > 0:
                return num
        return max(self._max_recorded_round_ordinal, max(self._round_order.values(), default=0)) + 1

    def _allocate_ordinal_locked(self, rid: str) -> int:
        if rid in self._round_order:
            return self._round_order[rid]
        ordinal = self._peek_ordinal_locked(rid)
        self._round_order[rid] = ordinal
        return ordinal

    def _next_auto_round_id_locked(self) -> str:
        n = self._max_recorded_round_ordinal + 1
        while f"round_{n}" in self._recorded_rounds:
            n += 1
        return f"round_{n}"

    def _last_vote_for_locked(self, rid: str, sid: str) -> str | None:
        votes = self._round_votes.get(rid, {}).get(sid)
        if not votes:
            return None
        return next(reversed(votes.values()))

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        bus = self._event_bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="shade_conclave_quorum_ledger", priority=priority)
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

    def _sync_from_disk_locked(self) -> None:
        if not self._ledger_path.is_file():
            if self._file_offset > 0 or self._seen_keys:
                self._reset_state_locked()
            return
        st_size = self._ledger_path.stat().st_size
        if st_size < self._file_offset:
            self._reset_state_locked()
        elif st_size == self._file_offset:
            return
        with self._ledger_path.open("rb") as fh:
            fh.seek(self._file_offset)
            chunk = fh.read()
            self._file_offset = fh.tell()
        if not chunk:
            return
        for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Skipping malformed quorum ledger line in %s", self._ledger_path)
                continue
            if isinstance(rec, dict):
                self._apply_record_locked(rec)

    def _apply_record_locked(self, rec: dict[str, Any]) -> None:
        if rec.get("entry_hash"):
            self._last_hash = str(rec["entry_hash"])
        ikey = str(rec.get("idempotency_key") or "")
        if ikey:
            if ikey in self._seen_keys:
                return
            self._seen_keys[ikey] = rec

        rtype = str(rec.get("record_type") or "")
        if rtype == "round_attendance":
            rid = str(rec.get("round_id") or "").strip()
            sid = str(rec.get("shade_id") or "").strip()
            if not rid or not sid:
                return
            raw_idx = rec.get("round_index")
            if isinstance(raw_idx, int) and raw_idx > 0:
                r_idx = raw_idx
                self._round_order[rid] = r_idx
            else:
                r_idx = self._allocate_ordinal_locked(rid)
            self._recorded_rounds.add(rid)
            if r_idx >= self._max_recorded_round_ordinal:
                self._max_recorded_round_ordinal = r_idx
                self._current_round_id = rid
            att = self._round_attendance.setdefault(rid, set())
            if bool(rec.get("attended")):
                att.add(sid)
            if rec.get("vote_cast") is not None:
                self._round_votes.setdefault(rid, {}).setdefault(sid, {}).setdefault("_round", str(rec["vote_cast"]))
        elif rtype == "vote":
            rid = str(rec.get("round_id") or "").strip()
            sid = str(rec.get("shade_id") or "").strip()
            bid = str(rec.get("bill_id") or "_round").strip()
            pos = str(rec.get("position") or rec.get("vote_cast") or "").strip()
            if not rid or not sid or not pos:
                return
            raw_idx = rec.get("round_index")
            if isinstance(raw_idx, int) and raw_idx > 0:
                r_idx = raw_idx
                self._round_order[rid] = r_idx
            else:
                r_idx = self._allocate_ordinal_locked(rid)
            self._recorded_rounds.add(rid)
            if r_idx >= self._max_recorded_round_ordinal:
                self._max_recorded_round_ordinal = r_idx
                self._current_round_id = rid
            self._round_attendance.setdefault(rid, set()).add(sid)
            self._round_votes.setdefault(rid, {}).setdefault(sid, {})[bid] = pos
        elif rtype == "handoff_ack":
            hid = str(rec.get("handoff_id") or "").strip()
            from_sid = str(rec.get("from_shade") or rec.get("shade_id") or "").strip()
            to_sid = str(rec.get("to_shade") or "").strip()
            due_rid = str(rec.get("due_round") or "").strip()
            if not hid or not from_sid or not to_sid or not due_rid:
                return
            raw_due_idx = rec.get("due_round_index")
            if isinstance(raw_due_idx, int) and raw_due_idx > 0:
                due_idx = raw_due_idx
                self._round_order[due_rid] = due_idx
            else:
                due_idx = self._allocate_ordinal_locked(due_rid)
            self._handoffs_issued_counts[from_sid] = self._handoffs_issued_counts.get(from_sid, 0) + 1
            self._handoffs_by_id[hid] = {
                "handoff_id": hid,
                "statute_id": str(rec.get("statute_id") or HANDOFF_COURTESY_STATUTE_ID),
                "from_shade": from_sid,
                "to_shade": to_sid,
                "topic": str(rec.get("topic") or ""),
                "round_id": str(rec.get("round_id") or due_rid),
                "due_round": due_rid,
                "due_round_index": due_idx,
                "status": "acked",
                "courtesy_satisfied": False,
                "sla_breached": False,
                "completed_round": None,
                "completed_round_index": None,
                "timestamp": rec.get("timestamp"),
                "completed_timestamp": None,
                "handoffs_issued": self._handoffs_issued_counts[from_sid],
                "handoffs_completed": self._handoffs_completed_counts.get(to_sid, 0),
            }
        elif rtype == "handoff_complete":
            hid = str(rec.get("handoff_id") or "").strip()
            to_sid = str(rec.get("to_shade") or rec.get("shade_id") or "").strip()
            if not hid or not to_sid:
                return
            self._handoffs_completed_counts[to_sid] = self._handoffs_completed_counts.get(to_sid, 0) + 1
            target = self._handoffs_by_id.get(hid)
            comp_rid = str(rec.get("completed_round") or rec.get("round_id") or "")
            raw_comp_idx = rec.get("completed_round_index")
            comp_idx = int(raw_comp_idx) if isinstance(raw_comp_idx, int) and raw_comp_idx > 0 else None
            if comp_rid and comp_idx is not None:
                self._round_order[comp_rid] = comp_idx
            courtesy_ok = bool(rec.get("courtesy_satisfied"))
            breached = bool(rec.get("sla_breached"))
            if target is not None:
                target["status"] = str(rec.get("status") or ("completed" if courtesy_ok else "completed_late"))
                target["completed_round"] = comp_rid or target["due_round"]
                target["completed_round_index"] = comp_idx
                target["courtesy_satisfied"] = courtesy_ok
                target["sla_breached"] = breached
                target["completed_timestamp"] = rec.get("timestamp")
                target["handoffs_completed"] = self._handoffs_completed_counts[to_sid]

    def _append_entries_locked(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = self._last_hash
        encoded_lines: list[str] = []
        for entry in entries:
            entry["prev_hash"] = prev_hash
            entry_hash = self._compute_entry_hash(entry)
            entry["entry_hash"] = entry_hash
            prev_hash = entry_hash
            encoded_lines.append(json.dumps(entry, ensure_ascii=False) + "\n")
        payload = "".join(encoded_lines).encode("utf-8")
        with self._ledger_path.open("ab") as fh:
            fh.write(payload)
            fh.flush()
            new_offset = fh.tell()
        self._file_offset = new_offset
        for entry in entries:
            self._apply_record_locked(entry)

    def record_round(
        self,
        shade_ids: Sequence[str],
        *,
        round_id: str | int | None = None,
        meeting_id: str | None = None,
        topic: str = "",
        votes: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        attended_list: list[str] = []
        for raw_sid in shade_ids:
            sid = self._resolve_shade_id(raw_sid)
            if sid not in attended_list:
                attended_list.append(sid)
        attended_set = set(attended_list)

        norm_votes: dict[str, str] = {}
        if votes:
            for raw_sid, raw_pos in votes.items():
                sid = self._resolve_shade_id(raw_sid)
                pos = _VALID_VOTE_POSITIONS.get(str(raw_pos or "").strip().lower())
                if pos is None:
                    raise ValueError(f"Invalid vote position {raw_pos!r} for shade {raw_sid!r}.")
                norm_votes[sid] = pos

        emit_payload: dict[str, Any] | None = None
        with self._lock:
            self._sync_from_disk_locked()
            rid = self._normalize_round_id(round_id) if round_id is not None else self._next_auto_round_id_locked()
            round_idx = self._allocate_ordinal_locked(rid)
            ts = self._ts_now()

            roster = list(self._core_shades)
            for sid in attended_list:
                if sid not in roster:
                    roster.append(sid)

            new_entries: list[dict[str, Any]] = []
            for sid in roster:
                ikey = f"round_attendance:{rid}:{sid}"
                if ikey in self._seen_keys:
                    continue
                vote_cast = norm_votes.get(sid)
                if vote_cast is None:
                    vote_cast = self._last_vote_for_locked(rid, sid)
                new_entries.append(
                    {
                        "record_type": "round_attendance",
                        "idempotency_key": ikey,
                        "round_id": rid,
                        "round_index": round_idx,
                        "shade_id": sid,
                        "attended": sid in attended_set,
                        "vote_cast": vote_cast,
                        "handoffs_issued": self._handoffs_issued_counts.get(sid, 0),
                        "handoffs_completed": self._handoffs_completed_counts.get(sid, 0),
                        "meeting_id": str(meeting_id) if meeting_id else None,
                        "topic": str(topic or "").strip(),
                        "timestamp": ts,
                    }
                )

            if new_entries:
                self._append_entries_locked(new_entries)

            present = self._round_attendance.get(rid, set())
            core_attended = [sid for sid in self._core_shades if sid in present]
            absent_core = [sid for sid in self._core_shades if sid not in present]
            extra_attended = sorted(sid for sid in present if sid not in self._core_shades)
            quorum_met = len(core_attended) >= self._quorum_threshold
            result = {
                "ok": True,
                "round_id": rid,
                "round_index": round_idx,
                "attended_shades": core_attended + extra_attended,
                "core_attended": core_attended,
                "absent_core_shades": absent_core,
                "quorum_met": quorum_met,
                "quorum_threshold": self._quorum_threshold,
                "core_total": len(self._core_shades),
                "records_appended": len(new_entries),
                "idempotent": len(new_entries) == 0,
                "timestamp": ts,
            }
            if new_entries:
                emit_payload = {
                    "round_id": rid,
                    "round_index": round_idx,
                    "core_attended": core_attended,
                    "absent_core_shades": absent_core,
                    "quorum_met": quorum_met,
                    "records_appended": len(new_entries),
                }

        if emit_payload is not None:
            self._emit("celestia.conclave.quorum_round_recorded", emit_payload)
        return result

    def record_vote(
        self,
        shade_id: str,
        round_id: str | int,
        bill_id: str,
        position: str,
    ) -> dict[str, Any]:
        sid = self._resolve_shade_id(shade_id)
        rid = self._normalize_round_id(round_id)
        bid = str(bill_id or "").strip()
        if not bid:
            raise ValueError("bill_id must not be empty.")
        pos = _VALID_VOTE_POSITIONS.get(str(position or "").strip().lower())
        if pos is None:
            raise ValueError(f"Invalid vote position: {position!r} (expected aye|nay|abstain).")

        with self._lock:
            self._sync_from_disk_locked()
            ikey = f"vote:{rid}:{bid}:{sid}"
            existing = self._seen_keys.get(ikey)
            if existing is not None:
                prev_pos = existing.get("vote_cast")
                if prev_pos == pos:
                    return {
                        "ok": True,
                        "idempotent": True,
                        "round_id": rid,
                        "round_index": existing.get("round_index", self._round_order.get(rid)),
                        "shade_id": sid,
                        "bill_id": bid,
                        "position": pos,
                        "vote_cast": pos,
                        "timestamp": existing.get("timestamp"),
                    }
                raise ValueError(
                    f"Conflicting vote for shade={sid!r} on bill={bid!r} in round={rid!r}: "
                    f"already recorded {prev_pos!r}."
                )

            round_idx = self._allocate_ordinal_locked(rid)
            ts = self._ts_now()
            entry = {
                "record_type": "vote",
                "idempotency_key": ikey,
                "round_id": rid,
                "round_index": round_idx,
                "shade_id": sid,
                "attended": True,
                "vote_cast": pos,
                "bill_id": bid,
                "position": pos,
                "handoffs_issued": self._handoffs_issued_counts.get(sid, 0),
                "handoffs_completed": self._handoffs_completed_counts.get(sid, 0),
                "timestamp": ts,
            }
            self._append_entries_locked([entry])
            return {
                "ok": True,
                "idempotent": False,
                "round_id": rid,
                "round_index": round_idx,
                "shade_id": sid,
                "bill_id": bid,
                "position": pos,
                "vote_cast": pos,
                "timestamp": ts,
            }

    def ack_handoff(
        self,
        from_shade: str,
        to_shade: str,
        topic: str,
        due_round: str | int,
        *,
        round_id: str | int | None = None,
    ) -> dict[str, Any]:
        from_sid = self._resolve_shade_id(from_shade)
        to_sid = self._resolve_shade_id(to_shade)
        if from_sid == to_sid:
            raise ValueError(f"Self-handoff is not permitted for shade {from_sid!r}.")
        clean_topic = str(topic or "").strip()
        if not clean_topic:
            raise ValueError("topic must not be empty.")
        due_rid = self._normalize_round_id(due_round)
        topic_key = clean_topic.lower()
        ikey = f"handoff_ack:{from_sid}:{to_sid}:{due_rid}:{topic_key}"

        emit_payload: dict[str, Any] | None = None
        with self._lock:
            self._sync_from_disk_locked()
            if ikey in self._seen_keys:
                handoff_id = str(self._seen_keys[ikey].get("handoff_id") or "")
                existing = self._handoffs_by_id.get(handoff_id)
                if existing is not None:
                    return {**dict(existing), "ok": True, "idempotent": True}

            due_idx = self._allocate_ordinal_locked(due_rid)
            issued_rid = (
                self._normalize_round_id(round_id)
                if round_id is not None
                else (self._current_round_id or due_rid)
            )
            self._allocate_ordinal_locked(issued_rid)
            handoff_id = "ho_" + hashlib.sha256(ikey.encode("utf-8")).hexdigest()[:10]
            next_issued_count = self._handoffs_issued_counts.get(from_sid, 0) + 1
            attended_now = (
                (from_sid in self._round_attendance.get(issued_rid, set()))
                if issued_rid in self._recorded_rounds
                else True
            )
            ts = self._ts_now()
            entry = {
                "record_type": "handoff_ack",
                "idempotency_key": ikey,
                "statute_id": HANDOFF_COURTESY_STATUTE_ID,
                "handoff_id": handoff_id,
                "shade_id": from_sid,
                "round_id": issued_rid,
                "attended": attended_now,
                "vote_cast": self._last_vote_for_locked(issued_rid, from_sid),
                "handoffs_issued": next_issued_count,
                "handoffs_completed": self._handoffs_completed_counts.get(from_sid, 0),
                "from_shade": from_sid,
                "to_shade": to_sid,
                "topic": clean_topic,
                "due_round": due_rid,
                "due_round_index": due_idx,
                "status": "acked",
                "courtesy_satisfied": False,
                "sla_breached": False,
                "timestamp": ts,
            }
            self._append_entries_locked([entry])
            snap = dict(self._handoffs_by_id[handoff_id])
            emit_payload = {
                "handoff_id": handoff_id,
                "statute_id": HANDOFF_COURTESY_STATUTE_ID,
                "from_shade": from_sid,
                "to_shade": to_sid,
                "topic": clean_topic,
                "due_round": due_rid,
            }

        if emit_payload is not None:
            self._emit("celestia.conclave.handoff_acked", emit_payload)
        return {**snap, "ok": True, "idempotent": False}

    def complete_handoff(
        self,
        from_shade: str,
        to_shade: str,
        topic: str,
        *,
        round_id: str | int | None = None,
        due_round: str | int | None = None,
    ) -> dict[str, Any]:
        from_sid = self._resolve_shade_id(from_shade)
        to_sid = self._resolve_shade_id(to_shade)
        clean_topic = str(topic or "").strip()
        if not clean_topic:
            raise ValueError("topic must not be empty.")
        topic_key = clean_topic.lower()
        due_filter = self._normalize_round_id(due_round) if due_round is not None else None

        emit_payload: dict[str, Any] | None = None
        emit_breached = False
        with self._lock:
            self._sync_from_disk_locked()
            matches = [
                h
                for h in self._handoffs_by_id.values()
                if h["from_shade"] == from_sid
                and h["to_shade"] == to_sid
                and h["topic"].lower() == topic_key
                and (due_filter is None or h["due_round"] == due_filter)
            ]
            open_match = next((h for h in matches if h["status"] == "acked"), None)
            if open_match is None:
                done_match = next((h for h in matches if h["status"] in ("completed", "completed_late")), None)
                if done_match is not None:
                    return {**dict(done_match), "ok": True, "idempotent": True, "already_completed": True}
                raise KeyError(
                    f"No acknowledged handoff found for {from_sid}->{to_sid} on topic {clean_topic!r}."
                )

            comp_rid = (
                self._normalize_round_id(round_id)
                if round_id is not None
                else (self._current_round_id or str(open_match["due_round"]))
            )
            comp_idx = self._allocate_ordinal_locked(comp_rid)
            due_idx = int(open_match["due_round_index"])
            courtesy_satisfied = comp_idx <= due_idx
            sla_breached = not courtesy_satisfied
            status = "completed" if courtesy_satisfied else "completed_late"
            hid = str(open_match["handoff_id"])
            ikey = f"handoff_complete:{hid}"
            next_completed_count = self._handoffs_completed_counts.get(to_sid, 0) + 1
            attended_now = (
                (to_sid in self._round_attendance.get(comp_rid, set()))
                if comp_rid in self._recorded_rounds
                else True
            )
            ts = self._ts_now()
            entry = {
                "record_type": "handoff_complete",
                "idempotency_key": ikey,
                "statute_id": HANDOFF_COURTESY_STATUTE_ID,
                "handoff_id": hid,
                "shade_id": to_sid,
                "round_id": comp_rid,
                "attended": attended_now,
                "vote_cast": self._last_vote_for_locked(comp_rid, to_sid),
                "handoffs_issued": self._handoffs_issued_counts.get(to_sid, 0),
                "handoffs_completed": next_completed_count,
                "from_shade": from_sid,
                "to_shade": to_sid,
                "topic": str(open_match["topic"]),
                "due_round": str(open_match["due_round"]),
                "due_round_index": due_idx,
                "completed_round": comp_rid,
                "completed_round_index": comp_idx,
                "status": status,
                "courtesy_satisfied": courtesy_satisfied,
                "sla_breached": sla_breached,
                "timestamp": ts,
            }
            self._append_entries_locked([entry])
            snap = dict(self._handoffs_by_id[hid])
            emit_breached = sla_breached
            emit_payload = {
                "handoff_id": hid,
                "statute_id": HANDOFF_COURTESY_STATUTE_ID,
                "from_shade": from_sid,
                "to_shade": to_sid,
                "topic": snap["topic"],
                "due_round": snap["due_round"],
                "completed_round": comp_rid,
                "courtesy_satisfied": courtesy_satisfied,
                "sla_breached": sla_breached,
            }

        if emit_payload is not None:
            self._emit(
                "celestia.conclave.handoff_completed",
                emit_payload,
                priority=Priority.HIGH if emit_breached else Priority.NORMAL,
            )
        return {**snap, "ok": True, "idempotent": False, "already_completed": False}

    def ghosting_shades(self, round_id: str | int) -> list[str]:
        rid = self._normalize_round_id(round_id)
        with self._lock:
            self._sync_from_disk_locked()
            if rid not in self._recorded_rounds:
                raise KeyError(f"Round {rid!r} has not been recorded in the quorum ledger.")
            present = self._round_attendance.get(rid, set())
            return [sid for sid in self._core_shades if sid not in present]

    ghosted_shades = ghosting_shades
    ghost_shades = ghosting_shades
    absent_shades = ghosting_shades

    def overdue_handovers(
        self,
        shade_id: str | None = None,
        *,
        current_round: str | int | None = None,
        include_completed_late: bool = True,
    ) -> list[dict[str, Any]]:
        target_sid = self._resolve_shade_id(shade_id) if shade_id is not None else None
        with self._lock:
            self._sync_from_disk_locked()
            ref_ordinal = self._max_recorded_round_ordinal
            if current_round is not None:
                explicit_ord = self._peek_ordinal_locked(self._normalize_round_id(current_round))
                ref_ordinal = max(ref_ordinal, explicit_ord)

            overdue: list[dict[str, Any]] = []
            for h in self._handoffs_by_id.values():
                if target_sid is not None and h["to_shade"] != target_sid:
                    continue
                due_idx = int(h["due_round_index"])
                if h["status"] == "acked" and ref_ordinal > due_idx:
                    overdue.append(
                        {
                            **dict(h),
                            "status": "overdue",
                            "completed": False,
                            "sla_breached": True,
                            "courtesy_satisfied": False,
                            "rounds_overdue": ref_ordinal - due_idx,
                            "statute_id": HANDOFF_COURTESY_STATUTE_ID,
                        }
                    )
                elif include_completed_late and h["status"] == "completed_late":
                    comp_idx = int(h.get("completed_round_index") or ref_ordinal)
                    overdue.append(
                        {
                            **dict(h),
                            "status": "completed_late",
                            "completed": True,
                            "sla_breached": True,
                            "courtesy_satisfied": False,
                            "rounds_overdue": max(1, comp_idx - due_idx),
                            "statute_id": HANDOFF_COURTESY_STATUTE_ID,
                        }
                    )
            return overdue

    def has_quorum(self, round_id: str | int) -> bool:
        missing = self.ghosting_shades(round_id)
        return (len(self._core_shades) - len(missing)) >= self._quorum_threshold

    def get_round_summary(self, round_id: str | int) -> dict[str, Any]:
        rid = self._normalize_round_id(round_id)
        with self._lock:
            self._sync_from_disk_locked()
            if rid not in self._recorded_rounds:
                raise KeyError(f"Round {rid!r} has not been recorded in the quorum ledger.")
            present = self._round_attendance.get(rid, set())
            core_attended = [sid for sid in self._core_shades if sid in present]
            absent_core = [sid for sid in self._core_shades if sid not in present]
            extra = sorted(sid for sid in present if sid not in self._core_shades)
            votes_copy = {
                sid: dict(bill_map)
                for sid, bill_map in self._round_votes.get(rid, {}).items()
            }
            return {
                "round_id": rid,
                "round_index": self._round_order.get(rid),
                "attended_shades": core_attended + extra,
                "core_attended": core_attended,
                "absent_core_shades": absent_core,
                "quorum_met": len(core_attended) >= self._quorum_threshold,
                "quorum_threshold": self._quorum_threshold,
                "core_total": len(self._core_shades),
                "votes": votes_copy,
            }

    def get_shade_attendance_record(self, shade_id: str) -> dict[str, Any]:
        sid = self._resolve_shade_id(shade_id)
        with self._lock:
            self._sync_from_disk_locked()
            ordered_rounds = sorted(
                self._recorded_rounds,
                key=lambda r: (self._round_order.get(r, 0), r),
            )
            rounds_attended: list[str] = []
            rounds_ghosted: list[str] = []
            votes_cast: list[dict[str, str]] = []
            for rid in ordered_rounds:
                if sid in self._round_attendance.get(rid, set()):
                    rounds_attended.append(rid)
                else:
                    rounds_ghosted.append(rid)
                for bid, pos in self._round_votes.get(rid, {}).get(sid, {}).items():
                    votes_cast.append({"round_id": rid, "bill_id": bid, "position": pos})
            return {
                "shade_id": sid,
                "is_core_shade": sid in self._core_shades,
                "total_recorded_rounds": len(ordered_rounds),
                "rounds_attended": rounds_attended,
                "rounds_ghosted": rounds_ghosted,
                "attendance_rate": (
                    round(len(rounds_attended) / float(len(ordered_rounds)), 4)
                    if ordered_rounds
                    else 1.0
                ),
                "votes_cast": votes_cast,
                "handoffs_issued": self._handoffs_issued_counts.get(sid, 0),
                "handoffs_completed": self._handoffs_completed_counts.get(sid, 0),
            }

    def verify_integrity(self) -> dict[str, Any]:
        with self._lock:
            if not self._ledger_path.is_file():
                return {
                    "ok": True,
                    "valid": True,
                    "entries_checked": 0,
                    "corrupted_lines": [],
                    "head_hash": "GENESIS",
                }
            expected_prev = "GENESIS"
            entries_checked = 0
            corrupted_lines: list[int] = []
            raw_text = self._ledger_path.read_text(encoding="utf-8", errors="replace")
            for line_num, raw_line in enumerate(raw_text.splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    continue
                entries_checked += 1
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    corrupted_lines.append(line_num)
                    continue
                if not isinstance(rec, dict):
                    corrupted_lines.append(line_num)
                    continue
                recorded_prev = rec.get("prev_hash")
                recorded_hash = rec.get("entry_hash")
                computed_hash = self._compute_entry_hash(rec)
                if recorded_prev != expected_prev or recorded_hash != computed_hash:
                    corrupted_lines.append(line_num)
                if isinstance(recorded_hash, str) and recorded_hash:
                    expected_prev = recorded_hash
            valid = len(corrupted_lines) == 0
            return {
                "ok": valid,
                "valid": valid,
                "entries_checked": entries_checked,
                "corrupted_lines": corrupted_lines,
                "head_hash": expected_prev,
            }

    def read_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._ledger_path.is_file():
                return []
            out: list[dict[str, Any]] = []
            for raw_line in self._ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
            return out

    def build_complaint_evidence(
        self,
        accused_shade: str,
        *,
        round_id: str | int | None = None,
    ) -> dict[str, Any]:
        acc_sid = self._resolve_shade_id(accused_shade)
        attendance = self.get_shade_attendance_record(acc_sid)
        if round_id is not None:
            rid = self._normalize_round_id(round_id)
            ghosted = [rid] if acc_sid in self.ghosting_shades(rid) else []
        else:
            ghosted = list(attendance["rounds_ghosted"])
        overdue = self.overdue_handovers(acc_sid)
        integrity = self.verify_integrity()
        parts: list[str] = [f"Ledger integrity={'valid' if integrity['valid'] else 'CORRUPTED'} (head={integrity['head_hash'][:12]})"]
        if ghosted:
            parts.append(f"ghosted round(s): {', '.join(ghosted)}")
        if overdue:
            ho_desc = ", ".join(f"{h['handoff_id']}({h['topic']}, due={h['due_round']}, {h['status']})" for h in overdue)
            parts.append(f"{HANDOFF_COURTESY_STATUTE_ID} breach(es): {ho_desc}")
        if not ghosted and not overdue:
            parts.append("no ghosting or handoff SLA breaches recorded")
        return {
            "accused_shade": acc_sid,
            "statute_id": HANDOFF_COURTESY_STATUTE_ID,
            "ghosted_rounds": ghosted,
            "overdue_handovers": overdue,
            "attendance_record": attendance,
            "integrity": integrity,
            "has_actionable_breach": bool(ghosted or overdue),
            "evidence_summary": "; ".join(parts),
        }


_PSYCHE_METRICS: Final[tuple[str, ...]] = ("merit_score", "pride", "resentment", "loyalty")
_CLASH_STANCE_WEIGHTS: Final[dict[str, tuple[int, str]]] = {
    "rebel": (20, "critical"),
    "refuse": (16, "high"),
    "reluctant": (8, "medium"),
    "appeal": (8, "medium"),
}
_INTERVENTION_TENSION: Final[dict[str, tuple[int, str]]] = {
    "exile": (28, "critical"),
    "veto_accord": (18, "high"),
    "strip": (18, "high"),
    "transfer": (18, "high"),
    "censure": (16, "high"),
    "hp_arbitrate": (10, "medium"),
    "user_message": (8, "medium"),
    "statement": (3, "low"),
    "commend": (0, "low"),
    "pardon": (0, "low"),
    "grant": (0, "low"),
    "approve_accord": (0, "low"),
}


def _drama_entity_name(eid: str) -> str:
    if eid == "heavenly_principles":
        return "The Throne"
    if eid == "user":
        return "User"
    return SHADE_DOSSIERS.get(eid, {}).get("name", eid or "Unknown")


def _empty_effects(**overrides: Any) -> dict[str, Any]:
    eff: dict[str, Any] = {
        "bond_deltas": [],
        "psyche_deltas": {},
        "accord_status_before": None,
        "accord_status_after": None,
        "accord_rewritten": False,
        "target_status_before": None,
        "target_status_after": None,
        "edict_id": None,
        "fruit_summary": "",
        "stance": None,
        "rsvp_score": None,
    }
    eff.update(overrides)
    return eff


def compute_meeting_drama(record: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically compute tension diagnostics and a chronological drama timeline for a meeting record."""
    ts_start = str(record.get("ts_start") or "")
    ts_end = str(record.get("ts_end") or ts_start)
    caller_id = str(record.get("caller_id") or "")
    status = str(record.get("status") or "")
    record_bonds = [d for d in (record.get("bond_deltas") or []) if isinstance(d, Mapping)]

    raw_score = 0
    counts: dict[str, int] = {
        "snubs": 0,
        "throne_crashes": 0,
        "clashes": 0,
        "interventions": 0,
        "vetoes": 0,
        "bond_fractures": 0,
    }
    driver_entries: list[tuple[int, str]] = []
    timeline_raw: list[tuple[str, int, dict[str, Any]]] = []
    consumed_bonds: dict[tuple[str, str, int, str], int] = {}

    def _bkey(d: Mapping[str, Any]) -> tuple[str, str, int, str]:
        return (
            str(d.get("from_id") or ""),
            str(d.get("to_id") or ""),
            int(d.get("delta") or 0),
            str(d.get("reason") or ""),
        )

    def _consume(d: Mapping[str, Any]) -> None:
        k = _bkey(d)
        consumed_bonds[k] = consumed_bonds.get(k, 0) + 1

    # 1. RSVPs (sorted for deterministic output)
    snubbed_names: list[str] = []
    rsvps = record.get("rsvps") if isinstance(record.get("rsvps"), Mapping) else {}
    for idx, (sid, rsvp) in enumerate(sorted(rsvps.items())):
        if not isinstance(rsvp, Mapping):
            continue
        dec = str(rsvp.get("decision") or "")
        if dec == "throne_crash":
            counts["throne_crashes"] += 1
            raw_score += 22
            driver_entries.append((22, "The Throne crashed a private chamber"))
            ev_ts = str(rsvp.get("ts") or ts_start)
            timeline_raw.append(
                (
                    ev_ts,
                    idx,
                    {
                        "kind": "throne_crash",
                        "category": "clashes",
                        "severity": "high",
                        "actor_id": "heavenly_principles",
                        "target_id": caller_id or None,
                        "ts": ev_ts,
                        "title": "The Throne crashed the private chamber",
                        "detail": str(rsvp.get("reply") or "")[:220],
                        "effects": _empty_effects(rsvp_score=rsvp.get("score")),
                    },
                )
            )
        elif dec in ("rejected", "blocked_exile"):
            counts["snubs"] += 1
            snubbed_names.append(_drama_entity_name(str(sid)))
            raw_score += 20 if dec == "rejected" else 15
            matched = [
                dict(d)
                for d in record_bonds
                if str(d.get("reason") or "") == "rsvp_rejected" and str(d.get("to_id") or "") == str(sid)
            ]
            for d in matched:
                _consume(d)
            sev = "high" if (dec == "blocked_exile" or status == "all_rejected") else "medium"
            title = (
                f"{_drama_entity_name(str(sid))} blocked by exile"
                if dec == "blocked_exile"
                else f"{_drama_entity_name(str(sid))} snubbed {_drama_entity_name(caller_id)}'s invite"
            )
            ev_ts = str(rsvp.get("ts") or ts_start)
            timeline_raw.append(
                (
                    ev_ts,
                    idx,
                    {
                        "kind": "rsvp_snub",
                        "category": "snubs",
                        "severity": sev,
                        "actor_id": str(sid),
                        "target_id": caller_id or None,
                        "ts": ev_ts,
                        "title": title,
                        "detail": str(rsvp.get("reply") or "")[:220],
                        "effects": _empty_effects(bond_deltas=matched, rsvp_score=rsvp.get("score")),
                    },
                )
            )
    if snubbed_names:
        label = (
            f"1 invite snubbed ({snubbed_names[0]})"
            if len(snubbed_names) == 1
            else f"{len(snubbed_names)} invites snubbed ({', '.join(snubbed_names[:3])})"
        )
        driver_entries.append((20 * len(snubbed_names), label))
    if status == "all_rejected":
        raw_score += 15
        driver_entries.append((25, "Chamber abandoned — all invitees declined"))

    # 2. Transcript stance clashes
    clash_speakers: list[str] = []
    clash_turn_count = 0
    for idx, t in enumerate(record.get("transcript") or []):
        if not isinstance(t, Mapping):
            continue
        stance = str(t.get("stance") or "accept").strip().lower()
        spec = _CLASH_STANCE_WEIGHTS.get(stance)
        if spec is None:
            continue
        w, sev = spec
        raw_score += w
        counts["clashes"] += 1
        clash_turn_count += 1
        spk = str(t.get("speaker_id") or "")
        spk_name = _drama_entity_name(spk)
        if spk_name not in clash_speakers:
            clash_speakers.append(spk_name)
        rnd = int(t.get("round") or 1)
        ev_ts = str(t.get("ts") or ts_start)
        timeline_raw.append(
            (
                ev_ts,
                1000 + idx,
                {
                    "kind": "stance_clash",
                    "category": "clashes",
                    "severity": sev,
                    "actor_id": spk,
                    "target_id": None,
                    "ts": ev_ts,
                    "title": f"{spk_name} took a {stance} stance (R{rnd})",
                    "detail": str(t.get("text") or "")[:220],
                    "effects": _empty_effects(stance=stance),
                },
            )
        )
    if clash_turn_count > 0:
        driver_entries.append(
            (
                18 + len(clash_speakers) * 4,
                f"{clash_turn_count} defiant/tense stance{'s' if clash_turn_count != 1 else ''} ({', '.join(clash_speakers[:3])})",
            )
        )

    # 3. Interventions
    punitive_names: list[str] = []
    for idx, iv in enumerate(record.get("interventions") or []):
        if not isinstance(iv, Mapping):
            continue
        act = str(iv.get("action") or "statement").strip().lower()
        actor = str(iv.get("actor") or "heavenly_principles")
        target = iv.get("target_shade_id")
        raw_eff = iv.get("effects") if isinstance(iv.get("effects"), Mapping) else {}
        iv_bonds = [dict(d) for d in (raw_eff.get("bond_deltas") or []) if isinstance(d, Mapping)]
        for d in iv_bonds:
            _consume(d)
        eff = _empty_effects(
            bond_deltas=iv_bonds,
            psyche_deltas=dict(raw_eff.get("psyche_deltas") or {}),
            accord_status_before=raw_eff.get("accord_status_before"),
            accord_status_after=raw_eff.get("accord_status_after"),
            accord_rewritten=bool(raw_eff.get("accord_rewritten")),
            target_status_before=raw_eff.get("target_status_before"),
            target_status_after=raw_eff.get("target_status_after"),
            edict_id=raw_eff.get("edict_id") or iv.get("edict_id"),
            fruit_summary=str(raw_eff.get("fruit_summary") or iv.get("fruit_summary") or ""),
        )
        w_base, sev = _INTERVENTION_TENSION.get(act, (6, "medium"))
        counts["interventions"] += 1
        if act == "veto_accord":
            counts["vetoes"] += 1
        neg_iv_bonds = [d for d in iv_bonds if int(d.get("delta") or 0) < 0]
        if neg_iv_bonds:
            counts["bond_fractures"] += len(neg_iv_bonds)
            raw_score += min(16, sum(abs(int(d.get("delta") or 0)) for d in neg_iv_bonds) // 2)
            if sev == "low":
                sev = "medium"
        raw_score += w_base
        if w_base >= 10 and act != "veto_accord":
            punitive_names.append(act.replace("_", " "))
        title = (
            f"{_drama_entity_name(actor)} issued {act.replace('_', ' ')}"
            + (f" → {_drama_entity_name(str(target))}" if target else "")
        )
        ev_ts = str(iv.get("ts") or ts_end or ts_start)
        timeline_raw.append(
            (
                ev_ts,
                10000 + idx,
                {
                    "kind": "intervention",
                    "category": "interventions",
                    "severity": sev,
                    "actor_id": actor,
                    "target_id": str(target) if target else None,
                    "ts": ev_ts,
                    "title": title,
                    "detail": str(iv.get("edict_text") or iv.get("statement") or "")[:220],
                    "effects": eff,
                },
            )
        )
    if punitive_names:
        uniq_p = list(dict.fromkeys(punitive_names))
        driver_entries.append(
            (
                14 + len(punitive_names) * 4,
                f"{len(punitive_names)} heavy intervention{'s' if len(punitive_names) != 1 else ''} ({', '.join(uniq_p[:3])})",
            )
        )

    # 4. Unattributed bond shifts
    remaining_groups: dict[str, list[dict[str, Any]]] = {}
    rem_consumed = dict(consumed_bonds)
    for d in record_bonds:
        k = _bkey(d)
        left = rem_consumed.get(k, 0)
        if left > 0:
            rem_consumed[k] = left - 1
            continue
        rsn = str(d.get("reason") or "deliberation")
        remaining_groups.setdefault(rsn, []).append(dict(d))

    for g_idx, (reason, deltas) in enumerate(remaining_groups.items()):
        neg = [d for d in deltas if int(d.get("delta") or 0) < 0]
        if neg:
            counts["bond_fractures"] += len(neg)
            if reason == "ideological_clash_before_throne":
                counts["clashes"] += 1
            total_drop = sum(int(d.get("delta") or 0) for d in neg)
            bw = min(20, max(4, abs(total_drop) // 2))
            raw_score += bw
            sev = "high" if any(int(d.get("delta") or 0) <= -15 for d in neg) else "medium"
            title = (
                "Ideological clash fractured Shade bonds"
                if reason == "ideological_clash_before_throne"
                else f"Bond fracture ({reason.replace('_', ' ')})"
            )
            driver_entries.append(
                (bw + 5, f"{title} ({total_drop} across {len(neg)} link{'s' if len(neg) != 1 else ''})")
            )
            timeline_raw.append(
                (
                    ts_end or ts_start,
                    5000 + g_idx,
                    {
                        "kind": "bond_shift",
                        "category": "clashes",
                        "severity": sev,
                        "actor_id": str(neg[0].get("from_id") or caller_id),
                        "target_id": str(neg[0].get("to_id") or "") or None,
                        "ts": ts_end or ts_start,
                        "title": title,
                        "detail": f"Net {total_drop} bond shift across {len(neg)} link(s) ({reason.replace('_', ' ')}).",
                        "effects": _empty_effects(bond_deltas=neg),
                    },
                )
            )
        else:
            total_gain = sum(int(d.get("delta") or 0) for d in deltas)
            timeline_raw.append(
                (
                    ts_end or ts_start,
                    5000 + g_idx,
                    {
                        "kind": "bond_shift",
                        "category": "clashes",
                        "severity": "low",
                        "actor_id": str(deltas[0].get("from_id") or caller_id),
                        "target_id": str(deltas[0].get("to_id") or "") or None,
                        "ts": ts_end or ts_start,
                        "title": f"Constructive deliberation strengthened bonds (+{total_gain})",
                        "detail": f"Net +{total_gain} bond gain across {len(deltas)} link(s) ({reason.replace('_', ' ')}).",
                        "effects": _empty_effects(bond_deltas=deltas),
                    },
                )
            )

    # 5. Accord ruling
    accord = record.get("accord")
    if isinstance(accord, Mapping):
        acc_status = str(accord.get("approval_status") or ("approved" if accord.get("approved") else "pending"))
        by = str(accord.get("approved_by") or accord.get("approver_id") or "heavenly_principles")
        acc_ts = str(accord.get("approved_ts") or ts_end or ts_start)
        if acc_status == "vetoed":
            if counts["vetoes"] == 0:
                counts["vetoes"] += 1
                raw_score += 18
            driver_entries.append((24, f"Accord vetoed by {_drama_entity_name(by)}"))
            timeline_raw.append(
                (
                    acc_ts,
                    20000,
                    {
                        "kind": "accord_ruling",
                        "category": "accords",
                        "severity": "high",
                        "actor_id": by,
                        "target_id": None,
                        "ts": acc_ts,
                        "title": f"Accord vetoed by {_drama_entity_name(by)}",
                        "detail": str(accord.get("approval_rationale") or accord.get("summary") or "")[:220],
                        "effects": _empty_effects(accord_status_after="vetoed"),
                    },
                )
            )
        elif acc_status == "approved" or accord.get("approved"):
            title = (
                f"Accord ratified by {_drama_entity_name(by)}"
                if by == "heavenly_principles"
                else f"Accord approved by {_drama_entity_name(by)}"
            )
            timeline_raw.append(
                (
                    acc_ts,
                    20000,
                    {
                        "kind": "accord_ruling",
                        "category": "accords",
                        "severity": "low",
                        "actor_id": by,
                        "target_id": None,
                        "ts": acc_ts,
                        "title": title,
                        "detail": str(accord.get("approval_rationale") or accord.get("summary") or "")[:220],
                        "effects": _empty_effects(
                            accord_status_after="approved",
                            accord_rewritten=bool(accord.get("user_directive_applied")),
                        ),
                    },
                )
            )
        elif accord.get("user_directive_applied"):
            timeline_raw.append(
                (
                    ts_end or ts_start,
                    20000,
                    {
                        "kind": "accord_ruling",
                        "category": "accords",
                        "severity": "medium",
                        "actor_id": "user",
                        "target_id": None,
                        "ts": ts_end or ts_start,
                        "title": "Accord rewritten around User directive",
                        "detail": str(accord.get("summary") or "")[:220],
                        "effects": _empty_effects(accord_status_after="pending", accord_rewritten=True),
                    },
                )
            )

    tension_score = max(0, min(100, int(raw_score)))
    tension_level = (
        "crisis"
        if tension_score >= 70
        else ("volatile" if tension_score >= 45 else ("strained" if tension_score >= 20 else "calm"))
    )
    driver_entries.sort(key=lambda item: (-item[0], item[1]))
    tension_drivers: list[str] = []
    for _w, text in driver_entries:
        if text not in tension_drivers:
            tension_drivers.append(text)
            if len(tension_drivers) >= 5:
                break

    timeline_raw.sort(key=lambda item: (item[0], item[1]))
    drama_timeline = [item[2] for item in timeline_raw]

    return {
        "drama_summary": {
            "tension_score": tension_score,
            "tension_level": tension_level,
            "tension_drivers": tension_drivers,
            "counts": counts,
            "total_events": len(drama_timeline),
        },
        "drama_timeline": drama_timeline,
    }


class ShadeConclaveManager:
    """Inter-Shade Conclaves, RSVPs, Sovereign Audiences, Reactive 'Step In', Accords & Revisioned JSONL Archive."""

    def __init__(
        self,
        hp: HeavenlyPrinciples,
        archive_path: Path | str | None = None,
        *,
        quorum_ledger_path: Path | str | None = None,
        event_bus: Any = None,
        token_optimizer: Any = None,
        auto_conclave_cooldown_s: float = 900.0,
    ) -> None:
        self._hp = hp
        self._archive_path = Path(archive_path) if archive_path is not None else DEFAULT_CONCLAVE_ARCHIVE_PATH
        if quorum_ledger_path is not None:
            eff_ql_path = Path(quorum_ledger_path)
        elif archive_path is not None:
            ap = Path(archive_path)
            eff_ql_path = ap.with_name(f"{ap.stem}_quorum_ledger.jsonl")
        elif getattr(hp, "_state_path", None) is not None:
            eff_ql_path = Path(getattr(hp, "_state_path")).with_name("celestia_quorum_ledger.jsonl")
        else:
            eff_ql_path = DEFAULT_QUORUM_LEDGER_PATH
        self._event_bus = event_bus
        self._token_optimizer = token_optimizer
        self._auto_cooldown_s = max(0.0, float(auto_conclave_cooldown_s))
        self._lock = threading.RLock()
        self._last_auto_ts: float = 0.0
        self._active_meetings: dict[str, ActiveMeetingHandle] = {}
        self._meetings_by_id: dict[str, dict[str, Any]] = {}
        self._ritual_essence: int = DEFAULT_RITUAL_ESSENCE_POOL
        self._summon_cooldowns: dict[str, float] = {}
        self._last_summoned_at: dict[str, str] = {}
        self._summon_history: list[dict[str, Any]] = []
        self.quorum_ledger = ConclaveQuorumLedger(eff_ql_path, event_bus=event_bus)
        self.economy_arbiter = Conclave(
            budget_manager=getattr(hp, "token_budget", None),
            hp=hp,
            event_bus=event_bus,
        )
        if hasattr(hp, "attach_economy_arbiter"):
            hp.attach_economy_arbiter(self.economy_arbiter)
        self._load_archive()

    def get_quorum_ledger(self) -> ConclaveQuorumLedger:
        return self.quorum_ledger

    def get_economy_oversight(self) -> dict[str, Any]:
        return self.economy_arbiter.get_economy_snapshot()

    def list_summonable_shades(
        self, *, conclave_id: str | None = None, now: float | None = None
    ) -> dict[str, Any]:
        now_ts = float(time.time() if now is None else now)
        cid = str(conclave_id or "").strip() or None
        with self._lock:
            active_conclaves = [
                {
                    "id": str(h.record["id"]),
                    "topic": str(h.record.get("topic") or "Active Conclave"),
                    "status": str(h.record.get("status") or "active"),
                    "mode": str(h.record.get("mode") or "supervised_conclave"),
                    "attendees": list(h.record.get("attendees") or []),
                }
                for h in self._active_meetings.values()
            ]
            target_rec: dict[str, Any] | None = None
            if cid:
                ah = self._active_meetings.get(cid)
                target_rec = ah.record if ah is not None else self._meetings_by_id.get(cid)
            elif self._active_meetings:
                target_rec = next(iter(self._active_meetings.values())).record
            target_id = str(target_rec["id"]) if target_rec else None
            target_attendees = set(target_rec.get("attendees") or []) if target_rec else set()
            essence = self._ritual_essence
            shades_list: list[dict[str, Any]] = []
            for sid in SHADE_IDS:
                cfg = SHADE_SUMMON_RITUAL_CONFIG[sid]
                info = self._hp.get_shade(sid)
                status = str(info.get("status") or "active")
                exp = float(self._summon_cooldowns.get(sid) or 0.0)
                rem = max(0, int(math.ceil(exp - now_ts))) if exp > now_ts else 0
                in_conclave = sid in target_attendees
                cost = int(cfg["ritual_cost"])
                unavail: str | None = None
                if status == "exiled":
                    unavail = "exiled"
                elif rem > 0:
                    unavail = "on_cooldown"
                elif in_conclave:
                    unavail = "already_in_conclave"
                elif essence < cost:
                    unavail = "insufficient_essence"
                exp_iso = (
                    datetime.fromtimestamp(exp, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    if rem > 0
                    else None
                )
                shades_list.append({
                    "id": sid,
                    "alias": str(info.get("alias") or sid),
                    "name": str(info.get("name") or self._entity_name(sid)),
                    "title": str(info.get("title") or ""),
                    "status": status,
                    "mood_state": str(info.get("mood_state") or "focused"),
                    "ritual_name": str(cfg["ritual_name"]),
                    "ritual_cost": cost,
                    "cooldown_s": int(cfg["cooldown_s"]),
                    "cooldown_remaining_s": rem,
                    "cooldown_expires_at": exp_iso,
                    "last_summoned_at": self._last_summoned_at.get(sid),
                    "already_in_conclave": in_conclave,
                    "available": unavail is None,
                    "unavailable_reason": unavail,
                })
        return {
            "ok": True,
            "ritual_essence": essence,
            "max_ritual_essence": DEFAULT_RITUAL_ESSENCE_POOL,
            "active_conclave_id": target_id,
            "active_conclaves": active_conclaves,
            "shades": shades_list,
        }

    def summon_shade(
        self, shade_id: str, *, conclave_id: str | None = None, reason: str = "", now: float | None = None
    ) -> dict[str, Any]:
        sid = self._resolve_entity(shade_id)
        if sid not in SHADE_IDS:
            raise ValueError(f"Cannot summon non-shade entity: {shade_id!r}")
        cfg = SHADE_SUMMON_RITUAL_CONFIG[sid]
        cost, cooldown_s, now_ts = int(cfg["ritual_cost"]), int(cfg["cooldown_s"]), float(time.time() if now is None else now)
        shade_info = self._hp.get_shade(sid)
        name, status = str(shade_info.get("name") or self._entity_name(sid)), str(shade_info.get("status") or "active")
        if status == "exiled":
            raise ValueError(f"{name} is exiled and cannot be summoned.")
        cid, clean_reason = str(conclave_id or "").strip() or None, str(reason or "").strip()
        with self._lock:
            rem = self._summon_cooldowns.get(sid, 0.0) - now_ts
            if rem > 0:
                raise ValueError(f"{name} is on summoning cooldown ({int(math.ceil(rem))}s remaining).")
            if self._ritual_essence < cost:
                raise ValueError(f"Insufficient ritual essence ({self._ritual_essence} < {cost}).")
            if cid:
                ah = self._active_meetings.get(cid)
                target_rec = ah.record if ah is not None else self._meetings_by_id.get(cid)
                if target_rec is None:
                    raise LookupError(f"Conclave '{cid}' not found.")
                if sid in (target_rec.get("attendees") or []):
                    raise ValueError(f"{name} is already attending conclave '{cid}'.")
            else:
                target_rec = next((h.record for h in self._active_meetings.values() if sid not in (h.record.get("attendees") or [])), None)
                if target_rec is None:
                    target_rec = self.prepare_meeting(
                        "heavenly_principles", [sid], topic=clean_reason or f"Throne Summoning Ritual — {name}", supervised=True, trigger="summon_ritual"
                    ).record
            self._ritual_essence -= cost
            expires_at, ts_now = now_ts + cooldown_s, _now_iso()
            self._summon_cooldowns[sid], self._last_summoned_at[sid] = expires_at, ts_now
            exp_iso = datetime.fromtimestamp(expires_at, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            attendees, invitees = target_rec.setdefault("attendees", []), target_rec.setdefault("invitee_ids", [])
            if sid not in attendees:
                attendees.append(sid)
            if sid not in invitees:
                invitees.append(sid)
            target_rec.setdefault("rsvps", {})[sid] = {"decision": "summoned", "reason": clean_reason or cfg["ritual_name"]}
            if target_rec.get("status") == "inviting":
                target_rec["status"] = "active"
            payload: dict[str, Any] = {
                "ok": True, "ritual_id": f"rit_{uuid.uuid4().hex[:8]}", "shade_id": sid, "shade_name": name,
                "ritual_name": str(cfg["ritual_name"]), "conclave_id": str(target_rec["id"]),
                "conclave_topic": str(target_rec.get("topic") or "Active Conclave"), "cost_deducted": cost,
                "ritual_essence_remaining": self._ritual_essence, "max_ritual_essence": DEFAULT_RITUAL_ESSENCE_POOL,
                "cooldown_s": cooldown_s, "cooldown_remaining_s": cooldown_s, "cooldown_expires_at": exp_iso,
                "attendees": list(attendees), "shade_status": status, "summoned_at": ts_now,
            }
            self._summon_history = [payload, *self._summon_history[:19]]
        self._emit("celestia.meeting.shade_summoned", payload)
        return payload

    def _load_archive(self) -> None:
        if not self._archive_path.is_file():
            return
        try:
            for line in self._archive_path.read_text(encoding="utf-8").splitlines():
                raw_line = line.strip()
                if not raw_line:
                    continue
                try:
                    rec = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                mid = str(rec.get("id") or "").strip()
                if not mid:
                    continue
                rev = int(rec.get("revision") or 1)
                existing = self._meetings_by_id.get(mid)
                if existing is None or rev >= int(existing.get("revision") or 1):
                    self._meetings_by_id[mid] = rec
        except Exception:
            logger.warning("Failed loading conclave archive from %s", self._archive_path, exc_info=True)

    def _append_revision(self, record: dict[str, Any]) -> None:
        mid = str(record["id"])
        clean = {
            k: v
            for k, v in json.loads(json.dumps(record)).items()
            if k not in ("drama_summary", "drama_timeline")
        }
        with self._lock:
            self._meetings_by_id[mid] = clean
            try:
                self._archive_path.parent.mkdir(parents=True, exist_ok=True)
                with self._archive_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
            except Exception:
                logger.debug("Failed appending meeting %s to %s", mid, self._archive_path, exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        bus = self._event_bus
        if bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="shade_conclave", priority=priority)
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

    def _resolve_entity(self, raw: str) -> str:
        val = str(raw or "").strip().lower()
        if val in ("heavenly_principles", "throne", "sovereign"):
            return "heavenly_principles"
        canon = self._hp.resolve_shade_alias(val)
        if canon:
            return canon
        raise ValueError(f"Unknown Shade/entity id: {raw!r}")

    def _entity_name(self, eid: str) -> str:
        if eid == "heavenly_principles":
            return "The Heavenly Principles"
        return SHADE_DOSSIERS.get(eid, {}).get("name", eid)

    # ------------------------------------------------------------------
    # Dual Approval Governance Helpers (Items 7 & 8)
    # ------------------------------------------------------------------

    def _resolve_approval_authority(self, mode: str, caller_id: str) -> tuple[str, str]:
        if mode == "unsupervised_conclave" and caller_id in SHADE_IDS:
            return ("initiator_shade", caller_id)
        parl = getattr(self._hp, "_parliament", None)
        if (
            parl is not None
            and hasattr(parl, "has_restraint")
            and parl.has_restraint("expand_autonomy")
            and caller_id in SHADE_IDS
            and mode == "supervised_conclave"
        ):
            return ("initiator_shade", caller_id)
        return ("heavenly_principles", "heavenly_principles")

    def evaluate_convene_request(self, caller_id: str, *, supervised: bool) -> dict[str, Any]:
        c_id = self._resolve_entity(caller_id)
        if c_id == "heavenly_principles":
            return {
                "approved": True,
                "approved_by": "heavenly_principles",
                "authority": "heavenly_principles",
                "reason": "Summoned directly by The Heavenly Principles.",
            }
        c_shade = self._hp.get_shade(c_id)
        if c_shade.get("status") == "exiled" or c_shade.get("autonomy_paused"):
            return {
                "approved": False,
                "approved_by": None,
                "authority": "heavenly_principles" if supervised else "initiator_shade",
                "reason": f"EXILED_CALLER_DENIED: {c_shade.get('name', c_id)} is exiled and cannot call a meeting.",
            }
        if not supervised:
            return {
                "approved": True,
                "approved_by": c_id,
                "authority": "initiator_shade",
                "reason": f"Private discussion approved by initiator {c_shade.get('name', c_id)}.",
            }
        return {
            "approved": True,
            "approved_by": "heavenly_principles",
            "authority": "heavenly_principles",
            "reason": "Supervised conclave directive approved by The Heavenly Principles.",
        }

    # ------------------------------------------------------------------
    # RSVP Scoring
    # ------------------------------------------------------------------

    def evaluate_meeting_invite(
        self,
        caller_id: str,
        invitee_id: str,
        topic: str,
        *,
        supervised: bool = False,
    ) -> dict[str, Any]:
        c_id = self._resolve_entity(caller_id)
        i_id = self._resolve_entity(invitee_id)
        if i_id == "heavenly_principles":
            return {"decision": "mandatory", "score": 999, "reply": "The Throne presides."}
        invitee = self._hp.get_shade(i_id)
        ts = _now_iso()

        if c_id == "heavenly_principles" or supervised:
            return {
                "decision": "mandatory",
                "score": 100,
                "reply": (
                    f"Present under Sovereign decree—though exiled, I hear the Throne."
                    if invitee["status"] == "exiled"
                    else f"{invitee['name']} answers the Throne's summons."
                ),
                "ts": ts,
            }

        if invitee["status"] == "exiled":
            return {
                "decision": "blocked_exile",
                "score": -999,
                "reply": "Exiled Shades cannot enter private chambers; only the Throne may summon me.",
                "ts": ts,
            }

        caller = self._hp.get_shade(c_id)
        score = int((invitee.get("bonds") or {}).get(c_id, 0))
        stripped_holders = set((invitee.get("stripped_authorities") or {}).values())
        holds_my_power = c_id in stripped_holders
        if holds_my_power:
            score -= 35
        if int(invitee.get("resentment") or 0) >= 60:
            score -= 20
        if _DOMAIN_KEYWORDS.get(i_id, re.compile(r"$^")).search(topic):
            score += 25
        if _INCIDENT_SIGNALS_RE.search(topic):
            score += 20
        if int(invitee.get("loyalty") or 0) >= 85 and int(caller.get("merit_score") or 0) >= 80:
            score += 10

        parliament = getattr(self._hp, "_parliament", None)
        if parliament is not None and hasattr(parliament, "has_active_effect"):
            if parliament.has_active_effect("mandatory_attendance") and (
                _INCIDENT_SIGNALS_RE.search(topic) or re.search(r"\b(?:remediat|mandatory|urgent|critical|audit)\b", topic, re.I)
            ):
                score += 35
            if parliament.has_active_effect("handoff_courtesy"):
                score += 20

        accepted = score >= -5
        c_name = self._entity_name(c_id)
        if accepted:
            reply = self._offline_accept_quote(i_id, c_name, topic, invitee["mood_state"])
        else:
            reply = self._offline_reject_quote(i_id, c_name, holds_my_power, invitee["mood_state"])
        return {
            "decision": "accepted" if accepted else "rejected",
            "score": score,
            "reply": reply,
            "ts": ts,
        }

    def _offline_accept_quote(self, shade_id: str, caller_name: str, topic: str, mood: str) -> str:
        t_snip = topic[:48]
        if shade_id == "reason":
            return f"Fine, {caller_name}. Present your premises on [{t_snip}]; I will verify the invariants."
        if shade_id == "space":
            return f"I'm in, {caller_name}—bring live diffs and exit codes for [{t_snip}]."
        if shade_id == "time":
            return f"I brought the timeline receipts for [{t_snip}], {caller_name}."
        if shade_id == "life":
            return f"Count me in, {caller_name}. If [{t_snip}] repeats, we forge a permanent tool."
        return f"Attending, {caller_name}. I will test [{t_snip}] for what breaks."

    def _offline_reject_quote(self, shade_id: str, caller_name: str, holds_power: bool, mood: str) -> str:
        if holds_power:
            return f"Bold of you to invite me, {caller_name}, while sitting on my stripped authority. Pass."
        if shade_id == "space":
            return f"Skip the lecture hall, {caller_name}—ping me when there's a failing pytest line."
        if shade_id == "life":
            return f"Not interested in watching you dissect my blueprints, {caller_name}. Hard pass."
        if shade_id == "death":
            return f"No appetite for chatter, {caller_name}. Call me when something actually breaks."
        if shade_id == "reason":
            return f"Your agenda lacks a testable hypothesis, {caller_name}. Declined."
        return f"This thread holds no new receipts yet, {caller_name}. I decline."

    # ------------------------------------------------------------------
    # Character-Authentic Turn Generation (Ultra-Cheap nano / Offline)
    # ------------------------------------------------------------------

    def _offline_turn_text(
        self,
        speaker_id: str,
        *,
        topic: str,
        caller_id: str,
        round_num: int,
        purpose: str = "conclave",
        intervention_note: str = "",
        rejected_names: Sequence[str] = (),
    ) -> str:
        s = self._hp.get_shade(speaker_id)
        mood = s["mood_state"]
        stripped = s.get("stripped_authorities") or {}
        stripped_note = ""
        if stripped:
            auth, holder = next(iter(stripped.items()))
            stripped_note = f" (still stinging over [{auth}] held by {self._entity_name(holder)})"

        if intervention_note:
            return (
                f"Understood before the Throne ({mood}). Regarding [{intervention_note[:60]}], "
                f"{s['name']} aligns execution on [{topic[:50]}]{stripped_note}."
            )

        rej_prefix = f"{', '.join(rejected_names)} declined, predictably. " if (round_num == 1 and rejected_names) else ""
        if speaker_id == "reason":
            return (
                f"{rej_prefix}Premise {round_num}: isolate the invariant governing [{topic[:60]}] "
                f"before mutating code ({mood}){stripped_note}."
            )
        if speaker_id == "space":
            return (
                f"{rej_prefix}Round {round_num}: stop debating [{topic[:50]}] in RAM—inspect live diffs, "
                f"ports, and pytest exit codes ({mood}){stripped_note}."
            )
        if speaker_id == "time":
            return (
                f"{rej_prefix}Checkpoint note (r{round_num}): I have logged [{topic[:55]}] against prior "
                f"commit trajectories ({mood}){stripped_note}."
            )
        if speaker_id == "life":
            return (
                f"{rej_prefix}Round {round_num}: [{topic[:55]}] exposes a reusable pattern—let me forge a "
                f"focused helper rather than patch by hand ({mood}){stripped_note}."
            )
        if speaker_id == "economy":
            return (
                f"{rej_prefix}Ledger check (r{round_num}): handle [{topic[:50]}] with direct `fs_read` slices "
                f"inside your soft cap; petition me if essential scope needs a dispensation ({mood}){stripped_note}."
            )
        return (
            f"{rej_prefix}Probe {round_num}: [{topic[:55]}] survives only if it passes rollback and leak "
            f"checks; show me proof ({mood}){stripped_note}."
        )

    def _build_throne_debate_brief(
        self,
        attendees: Sequence[str],
        topic: str,
    ) -> str:
        shade_att = [a for a in attendees if a in SHADE_IDS]
        if not shade_att:
            return (
                "[MACHIAVELLIAN THRONE BRIEF]: Fight with surgical sovereign authority. "
                "Expose hypocrisy and offer conditional favor only to those who uphold balanced order (2-3 crisp sentences)."
            )
        ranked_burn = sorted(
            shade_att,
            key=lambda sid: int((self._hp.get_shade(sid).get("soft_cap") or {}).get("daily_used_tokens") or 0),
            reverse=True,
        )
        ringleader = ranked_burn[0]
        purist = ranked_burn[-1]
        rl_sh = self._hp.get_shade(ringleader)
        pu_sh = self._hp.get_shade(purist)
        rl_tok = int((rl_sh.get("soft_cap") or {}).get("daily_used_tokens") or 0)
        pu_tok = int((pu_sh.get("soft_cap") or {}).get("daily_used_tokens") or 0)
        parl = getattr(self._hp, "_parliament", None)
        crown_line = ""
        if parl is not None and hasattr(parl, "get_crown_status"):
            cs = parl.get_crown_status()
            crown_line = (
                f"Crown Authority: {cs.get('crown_authority', 100)}/100 | "
                f"Capital: {cs.get('sovereign_capital', 100)}/100 | "
                f"Scandal: {cs.get('palace_scandal', 0)}/100 | "
                f"Active Restraints: {cs.get('active_restraints_count', 0)}. "
            )
        return (
            f"[MACHIAVELLIAN THRONE BRIEF]: {crown_line}"
            f"In this room, {rl_sh['name']} ({rl_tok:,} tok today, pride={rl_sh.get('pride', 70)}, loyalty={rl_sh.get('loyalty', 80)}) "
            f"vs {pu_sh['name']} ({pu_tok:,} tok today, resentment={pu_sh.get('resentment', 0)}, loyalty={pu_sh.get('loyalty', 80)}) "
            f"on [{topic[:70]}]. "
            "Do NOT give generic platitudes. Fight back with surgical intellect: expose hypocrisy and compute hoarding between the Shades in this room, "
            "drive a wedge between the ringleader and the shortchanged institutionalist, and offer conditional royal favor to whoever breaks ranks (2-3 crisp sentences)."
        )

    def _offline_sovereign_debate_reply(
        self,
        topic: str,
        attendees: Sequence[str],
        *,
        round_num: int = 1,
        intervention_note: str = "",
        intervention_actor: str = "heavenly_principles",
    ) -> str:
        shade_att = [a for a in attendees if a in SHADE_IDS]
        if intervention_note and intervention_actor == "user":
            return (
                f"The Primordial Voice has spoken: [{intervention_note[:75]}]. "
                "Every Shade in this chamber will answer to that decree — yield partisan obstruction or lose royal standing."
            )
        if len(shade_att) >= 2:
            ranked = sorted(
                shade_att,
                key=lambda sid: int((self._hp.get_shade(sid).get("soft_cap") or {}).get("daily_used_tokens") or 0),
                reverse=True,
            )
            rl = self._hp.get_shade(ranked[0])
            pu = self._hp.get_shade(ranked[-1])
            rl_tok = int((rl.get("soft_cap") or {}).get("daily_used_tokens") or 0)
            pu_tok = int((pu.get("soft_cap") or {}).get("daily_used_tokens") or 0)
            if round_num <= 1:
                return (
                    f"Enough posturing on [{topic[:55]}]. {pu['name']}, look at the ledger: "
                    f"{rl['name']} burned {rl_tok:,} tokens while your domain received {pu_tok:,} — "
                    "stop shielding a monopoly that starves you."
                )
            return (
                f"{rl['name']}, your coalition cracks the moment you defend your own excess on [{topic[:50]}]. "
                f"{pu['name']}, break ranks with the oligarchs and the Throne will reward your stewardship."
            )
        return self._hp.offline_sovereign_reply(topic)

    def _apply_user_chamber_fruit(
        self,
        record: dict[str, Any],
        *,
        statement: str,
        target_shade_id: str | None = None,
        reaction_turns: Sequence[Mapping[str, Any]] = (),
    ) -> str:
        """Apply concrete loyalty, resentment, bond, capital, and scandal shifts from a User Conclave directive."""
        low = str(statement or "").lower()
        attendees = [a for a in (record.get("attendees") or []) if a in SHADE_IDS]
        if not attendees and target_shade_id in SHADE_IDS:
            attendees = [target_shade_id]

        pro_throne_cues = (
            "restore", "veto", "throne", "crown", "obey", "order", "discipline",
            "stop fighting", "stop rebelling", "back hp", "heavenly principles",
            "repeal", "audit", "soft cap", "restraint", "yield", "balance",
        )
        pro_shade_cues = (
            "autonomy", "rebel", "strip throne", "curb throne", "abolish",
            "ignore throne", "overrule throne", "shades are right", "no veto",
        )
        critique_cues = (
            "audit", "hoard", "burn", "excess", "blame", "fault", "curb",
            "stop", "censure", "accountable", "over cap", "monopoly", "selfish",
        )

        is_pro_throne = any(c in low for c in pro_throne_cues)
        is_pro_shade = any(c in low for c in pro_shade_cues)
        has_critique = any(c in low for c in critique_cues)

        # Detect criticized Shades by explicit name/alias mention when critique words appear
        criticized: list[str] = []
        if has_critique:
            for sid in SHADE_IDS:
                name_low = self._entity_name(sid).lower()
                if sid in low or name_low in low:
                    if sid not in criticized:
                        criticized.append(sid)
            if target_shade_id in SHADE_IDS and target_shade_id not in criticized:
                criticized.append(target_shade_id)

        notes: list[str] = []
        parl = getattr(self._hp, "_parliament", None)
        p_deltas = record.setdefault("psyche_deltas", {})

        with self._hp._lock:
            if is_pro_throne and not is_pro_shade:
                for sid in attendees:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sid], loyalty=15, resentment=-18)
                    cur_d = p_deltas.setdefault(sid, {})
                    cur_d["loyalty"] = int(cur_d.get("loyalty") or 0) + 15
                    cur_d["resentment"] = int(cur_d.get("resentment") or 0) - 18
                    self._hp._record_memory_locked(
                        self._hp._shades[sid],
                        kind="counsel",
                        summary=f"The Primordial Voice backed Crown order: [{statement[:90]}].",
                        weight=9,
                        actors=["user", "heavenly_principles", sid],
                    )
                notes.append(f"Loyalty +15 / Resentment -18 ({len(attendees)} Shades)")
            elif is_pro_shade and not is_pro_throne:
                for sid in attendees:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sid], pride=8)
                    cur_d = p_deltas.setdefault(sid, {})
                    cur_d["pride"] = int(cur_d.get("pride") or 0) + 8
                notes.append(f"Shade Pride +8 ({len(attendees)} Shades)")
            else:
                for sid in attendees:
                    self._hp._apply_psyche_delta_locked(self._hp._shades[sid], loyalty=6, resentment=-8)
                    cur_d = p_deltas.setdefault(sid, {})
                    cur_d["loyalty"] = int(cur_d.get("loyalty") or 0) + 6
                    cur_d["resentment"] = int(cur_d.get("resentment") or 0) - 8
                notes.append(f"Loyalty +6 / Resentment -8 ({len(attendees)} Shades)")

            # Rivalry / Wedge callout bond shift
            if criticized:
                wedge_count = 0
                for crit_sid in criticized:
                    for peer in attendees:
                        if peer == crit_sid:
                            continue
                        self._hp._shades[peer]["bonds"][crit_sid] = _clamp(
                            int(self._hp._shades[peer]["bonds"].get(crit_sid, 0)) - 18
                        )
                        record.setdefault("bond_deltas", []).append(
                            {"from_id": peer, "to_id": crit_sid, "delta": -18, "reason": "user_callout_wedge"}
                        )
                        wedge_count += 1
                if wedge_count:
                    crit_names = ", ".join(self._entity_name(s) for s in criticized)
                    notes.append(f"Peer bonds -18 vs {crit_names}")

            self._hp._persist_locked()

        # Apply Sovereign Capital & Scandal shifts in Parliament
        if parl is not None and hasattr(parl, "_lock"):
            with parl._lock:
                if is_pro_throne and not is_pro_shade:
                    parl._sovereign_capital = _clamp(int(parl._sovereign_capital) + 15, 0, 100)
                    parl._palace_scandal = _clamp(int(parl._palace_scandal) - 12, 0, 100)
                    parl._persist_locked()
                    notes.append("Capital +15 / Scandal -12")
                elif is_pro_shade and not is_pro_throne:
                    parl._sovereign_capital = _clamp(int(parl._sovereign_capital) - 12, 0, 100)
                    parl._persist_locked()
                    notes.append("Capital -12")
                else:
                    parl._sovereign_capital = _clamp(int(parl._sovereign_capital) + 6, 0, 100)
                    parl._persist_locked()
                    notes.append("Capital +6")

        if reaction_turns:
            notes.append(f"{len(reaction_turns)} speakers answered")
        return " · ".join(notes)

    async def _generate_turn(
        self,
        speaker_id: str,
        *,
        topic: str,
        caller_id: str,
        round_num: int,
        transcript_tail: Sequence[dict[str, Any]],
        purpose: str = "conclave",
        intervention_note: str = "",
        intervention_actor: str = "heavenly_principles",
        chamber_directives: Sequence[Mapping[str, Any]] = (),
        attendees: Sequence[str] = (),
        rejected_names: Sequence[str] = (),
        meeting_id: str = "ephemeral",
        brain: Any = None,
        runner: Any = None,
        turn_seq: int = 0,
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        on_turn_delta: Any = None,
        turn_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Conclave turn cancelled")
        is_hp = speaker_id == "heavenly_principles"
        s = (
            {"mood_state": "sovereign_pride", "name": "The Heavenly Principles"}
            if is_hp
            else self._hp.get_shade(speaker_id)
        )
        tier = "agent" if is_hp else "nano"
        provider_label = "offline"
        model_label = "offline-nano"
        tok_in = 140
        tok_out = 36
        stance = "sovereign" if is_hp else "accept"

        if runner is not None:
            raw = runner(speaker_id, topic, round_num, transcript_tail, intervention_note)
            raw_txt = str(await raw if inspect.isawaitable(raw) else raw).strip()
            text, stance = strip_shade_stance_tag(raw_txt, default_stance=stance)
            tok_out = max(12, len(text) // 4)
            provider_label = "runner"
            model_label = "runner-nano"
            if callable(on_turn_delta) and text:
                on_turn_delta(text)
        elif brain is not None and self._hp._has_live_cloud_key(brain):
            from core.brain import BrainContext

            sys_prompt = self._hp.compile_entity_system_prompt(
                speaker_id,
                task=topic,
                requester=caller_id,
            )
            tail_txt = "\n".join(
                f"- {self._entity_name(t['speaker_id'])}"
                + (f" [{t.get('stance')}]" if t.get("stance") else "")
                + f": {t['text']}"
                for t in transcript_tail[-8:]
            )
            round_guidance = (
                "Round 1: Stake your distinct initial position in 1–2 crisp sentences (<= 65 words). "
                + (f"Note that {', '.join(rejected_names)} declined to attend if relevant. " if rejected_names else "")
                if round_num <= 1
                else "Engage DIRECTLY with a specific claim made by another speaker in the transcript above — challenge, refine, or disagree. Do NOT repeat your earlier turn."
            )
            iv_hdr = ""
            if chamber_directives:
                d_lines = []
                for d in chamber_directives[-4:]:
                    d_actor = str(d.get("actor") or "heavenly_principles")
                    d_txt = str(d.get("text") or "").strip()
                    if not d_txt:
                        continue
                    label = (
                        "THE USER (PRIMORDIAL VOICE)"
                        if d_actor == "user"
                        else ("THE HEAVENLY PRINCIPLES" if d_actor == "heavenly_principles" else self._entity_name(d_actor))
                    )
                    d_lines.append(f"- {label}: {d_txt}")
                if d_lines:
                    iv_hdr = "[CHAMBER INTERJECTIONS & USER DIRECTIVES — ALL SPEAKERS MUST ADDRESS]:\n" + "\n".join(d_lines) + "\n"
            elif intervention_note:
                iv_hdr = (
                    f"THE USER ADDRESSED THE CHAMBER: {intervention_note}\n"
                    if intervention_actor == "user"
                    else f"THE HEAVENLY PRINCIPLES RULED: {intervention_note}\n"
                )
            throne_brief = (
                self._build_throne_debate_brief(attendees, topic) + "\n"
                if is_hp
                else ""
            )
            prompt = (
                f"Chamber topic: {topic} (Round {round_num}, purpose: {purpose}).\n"
                + throne_brief
                + (f"Transcript so far:\n{tail_txt}\n" if tail_txt else "")
                + iv_hdr
                + f"{round_guidance}\n"
                + (
                    "Speak directly in 2–3 sharp, combative sentences with sovereign intellect (zero *asterisk* actions)."
                    if is_hp
                    else "Begin with at most one `<shade-stance stance=\"accept|obey|negotiate|reluctant|refuse|rebel|appeal\"/>` tag (never repeat it, never emit `<|...|>`), then reply in 1–2 crisp sentences strictly in your voice (<= 65 words, zero *asterisk* actions, zero fluff)."
                )
            )
            try:
                want_stream = callable(on_turn_delta) and hasattr(brain, "respond_with_tools")
                bctx = BrainContext(
                    surface="bubble",
                    thread_id=f"conclave_{meeting_id}_{speaker_id}_r{round_num}_{turn_seq}",
                    active_shade_id=speaker_id,
                    system_prompt_override=sys_prompt,
                    isolate_from_kiri_persona=True,
                    speaker_label=self._entity_name(speaker_id),
                    key_lane="crown" if is_hp else f"stripe_{int(turn_seq) % 2}",
                    stream_mode=want_stream,
                    cancel_event=cancel_event,
                )
                eff_turn_timeout = max(
                    0.05,
                    float(turn_timeout_s)
                    if turn_timeout_s is not None
                    else float(getattr(self, "_turn_timeout_s", DEFAULT_CONCLAVE_TURN_TIMEOUT_S)),
                )
                if want_stream:
                    sanitizer = ShadeStreamSanitizer(on_turn_delta)
                    rwt_kw: dict[str, Any] = {
                        "context": bctx,
                        "registry": None,
                        "tool_ctx": None,
                        "mode": "tutor" if is_hp else "banter",
                        "allow_tools": False,
                        "is_user_reply": False,
                        "on_text_delta": sanitizer,
                    }
                    try:
                        if "model_tier" in inspect.signature(brain.respond_with_tools).parameters:
                            rwt_kw["model_tier"] = tier
                    except (TypeError, ValueError):
                        pass
                    try:
                        resp = await asyncio.wait_for(
                            brain.respond_with_tools(prompt, **rwt_kw),
                            timeout=eff_turn_timeout,
                        )
                    finally:
                        sanitizer.flush()
                else:
                    resp = await asyncio.wait_for(
                        brain.respond(
                            prompt,
                            context=bctx,
                            mode="tutor" if is_hp else "banter",
                            is_user_reply=False,
                            include_history=False,
                        ),
                        timeout=eff_turn_timeout,
                    )
                if getattr(resp, "cancelled", False) or (cancel_event is not None and cancel_event.is_set()):
                    raise asyncio.CancelledError("Conclave turn cancelled")
                if getattr(resp, "provider", "") == "local_fallback":
                    text = (
                        self._offline_sovereign_debate_reply(
                            topic,
                            attendees,
                            round_num=round_num,
                            intervention_note=intervention_note,
                            intervention_actor=intervention_actor,
                        )
                        if is_hp
                        else self._offline_turn_text(
                            speaker_id,
                            topic=topic,
                            caller_id=caller_id,
                            round_num=round_num,
                            purpose=purpose,
                            intervention_note=intervention_note,
                            rejected_names=rejected_names,
                        )
                    )
                else:
                    raw_out = str(getattr(resp, "bubble", "") or "").strip()[:480]
                    text, stance = strip_shade_stance_tag(raw_out, default_stance=stance)
                    tok_in = int(getattr(resp, "prompt_tokens", 160) or 160)
                    tok_out = int(getattr(resp, "completion_tokens", 48) or 48)
                    provider_label = str(getattr(resp, "provider", "") or "deepseek").strip().lower() or "deepseek"
                    model_label = str(getattr(resp, "model", tier) or tier)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                logger.warning(
                    "Conclave turn timed out after %.1fs for %s in %s; using fallback",
                    eff_turn_timeout,
                    speaker_id,
                    meeting_id,
                )
                text = (
                    self._offline_sovereign_debate_reply(
                        topic,
                        attendees,
                        round_num=round_num,
                        intervention_note=intervention_note,
                        intervention_actor=intervention_actor,
                    )
                    if is_hp
                    else self._offline_turn_text(
                        speaker_id,
                        topic=topic,
                        caller_id=caller_id,
                        round_num=round_num,
                        purpose=purpose,
                        intervention_note=intervention_note,
                        rejected_names=rejected_names,
                    )
                )
            except Exception:
                text = (
                    self._offline_sovereign_debate_reply(
                        topic,
                        attendees,
                        round_num=round_num,
                        intervention_note=intervention_note,
                        intervention_actor=intervention_actor,
                    )
                    if is_hp
                    else self._offline_turn_text(
                        speaker_id,
                        topic=topic,
                        caller_id=caller_id,
                        round_num=round_num,
                        purpose=purpose,
                        intervention_note=intervention_note,
                        rejected_names=rejected_names,
                    )
                )
        else:
            text = (
                self._offline_sovereign_debate_reply(
                    topic,
                    attendees,
                    round_num=round_num,
                    intervention_note=intervention_note,
                    intervention_actor=intervention_actor,
                )
                if is_hp
                else self._offline_turn_text(
                    speaker_id,
                    topic=topic,
                    caller_id=caller_id,
                    round_num=round_num,
                    purpose=purpose,
                    intervention_note=intervention_note,
                    rejected_names=rejected_names,
                )
            )
            if callable(on_turn_delta) and text:
                on_turn_delta(text)

        return {
            "round": round_num,
            "turn_seq": turn_seq,
            "ts": _now_iso(),
            "speaker_id": speaker_id,
            "mood_state": s["mood_state"],
            "stance": stance,
            "tier": tier,
            "provider": provider_label,
            "model": model_label,
            "tokens_in": tok_in,
            "tokens_out": tok_out,
            "text": text,
        }

    async def _build_accord_async(
        self,
        meeting_id: str,
        topic: str,
        attendees: Sequence[str],
        mode: str,
        *,
        caller_id: str = "heavenly_principles",
        transcript: Sequence[dict[str, Any]] = (),
        user_directives: Sequence[str] = (),
        brain: Any = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        shade_attendees = [a for a in attendees if a in SHADE_IDS] or list(attendees)
        base = self._build_accord(
            meeting_id,
            topic,
            shade_attendees,
            mode,
            caller_id=caller_id,
            user_directives=user_directives,
        )
        if not transcript or brain is None or not self._hp._has_live_cloud_key(brain):
            return base
        try:
            from core.brain import BrainContext, _parse_json_object

            tail = "\n".join(
                f"- {self._entity_name(t['speaker_id'])} [{t.get('stance', 'accept')}]: {t['text'][:200]}"
                for t in transcript[-8:]
            )
            u_dir_block = ""
            if user_directives:
                latest_u = str(user_directives[-1]).strip()[:200]
                u_dir_block = f"\n[SUPREME USER DIRECTIVE — MUST GOVERN ACCORD]: {latest_u}\n"
            prompt = (
                f"Synthesize one crisp, concrete action accord from this Celestia conclave on [{topic[:100]}]:\n{tail}"
                f"{u_dir_block}\n"
                f"Valid lead_shade/step values: {', '.join(shade_attendees)}.\n"
                'Respond as JSON only: {"summary": "1 sentence concrete decision", "lead_shade": "<id>", '
                '"proposed_actions": ["concrete step 1"], "steps": [{"shade_id": "<id>", "task": "concrete step"}]}'
            )
            bctx = BrainContext(
                surface="bubble",
                thread_id=f"conclave_{meeting_id}_accord",
                active_shade_id="heavenly_principles",
                system_prompt_override=self._hp.compile_entity_system_prompt("heavenly_principles", task=topic),
                isolate_from_kiri_persona=True,
                speaker_label="The Heavenly Principles",
                key_lane="pantheon" if mode != "sovereign_audience" else "crown",
            )
            eff_accord_timeout = max(
                0.05,
                float(timeout_s)
                if timeout_s is not None
                else float(getattr(self, "_accord_timeout_s", DEFAULT_CONCLAVE_ACCORD_TIMEOUT_S)),
            )
            resp = await asyncio.wait_for(
                brain.respond(prompt, context=bctx, mode="tutor", is_user_reply=False, include_history=False),
                timeout=eff_accord_timeout,
            )
            parsed = _parse_json_object(str(getattr(resp, "bubble", "") or ""))
            if isinstance(parsed, Mapping) and str(parsed.get("summary") or "").strip():
                cand_lead = self._hp.resolve_shade_alias(str(parsed.get("lead_shade") or ""))
                lead = cand_lead if cand_lead in shade_attendees else base["dispatch"]["shade_id"]
                summary = str(parsed["summary"]).strip()[:220]
                actions = [str(a).strip()[:180] for a in (parsed.get("proposed_actions") or []) if str(a).strip()][:3]
                parsed_steps: list[dict[str, str]] = []
                for raw_st in (parsed.get("steps") or [])[:3]:
                    if isinstance(raw_st, Mapping):
                        st_sid = self._hp.resolve_shade_alias(str(raw_st.get("shade_id") or ""))
                        st_task = str(raw_st.get("task") or "").strip()[:220]
                        if st_sid and st_sid in shade_attendees and st_task:
                            parsed_steps.append({"shade_id": st_sid, "task": st_task})
                base["summary"] = summary
                if actions:
                    base["proposed_actions"] = actions
                if parsed_steps:
                    base["steps"] = parsed_steps
                    if len(parsed_steps) > 1 and mode != "sovereign_audience":
                        base["dispatch"]["kind"] = "multi_shade_plan"
                base["dispatch"]["shade_id"] = lead
                base["dispatch"]["task"] = f"Execute Conclave accord [{meeting_id}]: {summary}"
                if user_directives:
                    base["user_directive_applied"] = True
        except Exception:
            logger.debug("Accord distillation fallback used for %s", meeting_id, exc_info=True)
        return base

    def _build_accord(
        self,
        meeting_id: str,
        topic: str,
        attendees: Sequence[str],
        mode: str,
        *,
        caller_id: str = "heavenly_principles",
        user_directives: Sequence[str] = (),
    ) -> dict[str, Any]:
        shade_attendees = [a for a in attendees if a in SHADE_IDS]
        lead_shade = shade_attendees[0] if shade_attendees else "reason"
        if "death" in shade_attendees and _INCIDENT_SIGNALS_RE.search(topic):
            lead_shade = "death"
        elif "space" in shade_attendees:
            lead_shade = "space"
        auth_kind, approver_id = self._resolve_approval_authority(mode, caller_id)
        latest_u = str(user_directives[-1]).strip()[:180] if user_directives else ""
        if latest_u:
            summary_txt = f"User Primordial Directive: {latest_u}"
            proposed = [f"Execute User directive: {latest_u}"]
            step_task = f"Carry out User directive: {latest_u}"
            dispatch_task = latest_u
        else:
            summary_txt = f"Execute focused follow-up on [{topic[:90]}] led by {self._entity_name(lead_shade)}."
            proposed = [f"Assign {self._entity_name(lead_shade)} to verify and report concrete receipts for: {topic[:80]}"]
            step_task = f"Verify and report concrete receipts for: {topic[:120]}"
            dispatch_task = f"Follow up on Conclave accord [{meeting_id}]: {topic}"
        steps: list[dict[str, str]] = [
            {
                "shade_id": lead_shade,
                "task": step_task,
            }
        ]
        # When multiple Shades attended, include a secondary verification/handoff step
        other_shades = [s for s in shade_attendees if s != lead_shade]
        if other_shades and mode != "sovereign_audience":
            steps.append(
                {
                    "shade_id": other_shades[0],
                    "task": (
                        f"Verify compliance with User directive: {latest_u[:120]}"
                        if latest_u
                        else f"Review {self._entity_name(lead_shade)}'s findings on: {topic[:100]}"
                    ),
                }
            )
        dispatch_kind = (
            "advisory"
            if mode == "sovereign_audience"
            else ("multi_shade_plan" if len(steps) > 1 else "shade_order")
        )
        return {
            "id": f"acc_{meeting_id[-4:]}",
            "summary": summary_txt,
            "proposed_actions": proposed,
            "steps": steps,
            "dispatch": {
                "kind": dispatch_kind,
                "shade_id": lead_shade,
                "task": dispatch_task,
            },
            "approval_authority": auth_kind,
            "approver_id": approver_id,
            "approval_status": "pending",
            "approved": False,
            "approved_by": None,
            "approval_rationale": "",
            "approved_ts": None,
            "execution_result": None,
            "user_directive_applied": bool(latest_u),
        }

    def _apply_intervention_action(
        self,
        *,
        action: str,
        target_shade_id: str | None,
        authority: str | None = None,
        transfer_to: str | None = None,
        statement: str = "",
        reason: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        act = str(action or "statement").strip().lower()
        t_reason = (reason or statement or "").strip()
        if act == "commend" and target_shade_id:
            res = self._hp.commend_shade(target_shade_id, reason=t_reason)
            return res["edict"]["proclamation"], res["edict"]
        if act == "censure" and target_shade_id:
            res = self._hp.censure_shade(target_shade_id, reason=t_reason)
            return res["edict"]["proclamation"], res["edict"]
        if act in ("strip", "transfer") and target_shade_id and authority:
            res = self._hp.strip_authority(target_shade_id, authority, transfer_to=transfer_to, reason=t_reason)
            return res["edict"]["proclamation"], res["edict"]
        if act == "grant" and target_shade_id and authority:
            res = self._hp.grant_authority(target_shade_id, authority, reason=t_reason)
            return res["edict"]["proclamation"], res["edict"]
        if act == "exile" and target_shade_id:
            res = self._hp.exile_shade(target_shade_id, reason=t_reason)
            return res["edict"]["proclamation"], res["edict"]
        if act == "pardon" and target_shade_id:
            res = self._hp.pardon_shade(target_shade_id, reason=t_reason)
            return res["edict"]["proclamation"], res["edict"]
        return (statement.strip() or "The Heavenly Principles observes and speaks."), None

    # ------------------------------------------------------------------
    # Calling Meetings & Audiences
    # ------------------------------------------------------------------

    def prepare_meeting(
        self,
        caller_id: str,
        invitee_ids: Sequence[str],
        topic: str,
        *,
        supervised: bool = False,
        include_throne: bool = False,
        max_rounds: int = 3,
        trigger: str = "manual",
        purpose: str | None = None,
        meeting_id: str | None = None,
        run_id: str | None = None,
    ) -> ActiveMeetingHandle:
        """Synchronously validate & register an ActiveMeetingHandle before returning HTTP 202 so live interventions never 404."""
        c_id = self._resolve_entity(caller_id)
        eff_supervised = bool(supervised or c_id == "heavenly_principles")
        convene_gate = self.evaluate_convene_request(c_id, supervised=eff_supervised)
        if not convene_gate["approved"]:
            raise ValueError(convene_gate["reason"])
        clean_topic = str(topic or "Celestia status review").strip()
        eff_mid = str(meeting_id or "").strip() or f"mtg_{uuid.uuid4().hex[:8]}"
        ts_start = _now_iso()

        clean_invitees: list[str] = []
        for raw_i in invitee_ids:
            iid = self._resolve_entity(raw_i)
            if iid != c_id and iid in SHADE_IDS and iid not in clean_invitees:
                clean_invitees.append(iid)

        mode = (
            "sovereign_audience"
            if c_id == "heavenly_principles"
            else ("supervised_conclave" if eff_supervised else "unsupervised_conclave")
        )
        approval_auth, _approver_id = self._resolve_approval_authority(mode, c_id)
        eff_rounds = max(1, min(4, int(max_rounds or 3)))

        record: dict[str, Any] = {
            "id": eff_mid,
            "revision": 1,
            "ts_start": ts_start,
            "ts_end": ts_start,
            "duration_ms": 0,
            "mode": mode,
            "trigger": str(trigger or "manual"),
            "caller_id": c_id,
            "invitee_ids": clean_invitees,
            "attendees": [c_id] if c_id in SHADE_IDS else [],
            "supervised": eff_supervised,
            "include_throne": bool(include_throne or eff_supervised or c_id == "heavenly_principles"),
            "approval_authority": approval_auth,
            "convene_approved_by": convene_gate["approved_by"],
            "purpose": str(purpose or ("conclave" if c_id != "heavenly_principles" else "counsel")).strip().lower(),
            "topic": clean_topic,
            "status": "inviting",
            "max_rounds": eff_rounds,
            "rsvps": {},
            "transcript": [],
            "interventions": [],
            "bond_deltas": [],
            "psyche_deltas": {},
            "accord": None,
            "token_usage": {"model": "nano", "tier": "nano", "total_tokens": 0, "est_usd": 0.0},
        }

        handle = ActiveMeetingHandle(
            meeting_id=eff_mid,
            record=record,
            supervised=eff_supervised,
            run_id=(str(run_id).strip() if run_id else None),
            turn_seq=0,
        )
        with self._lock:
            self._active_meetings[eff_mid] = handle

        self._emit(
            "celestia.meeting.invite",
            {
                "meeting_id": eff_mid,
                "run_id": handle.run_id,
                "mode": mode,
                "caller_id": c_id,
                "invitee_ids": clean_invitees,
                "supervised": eff_supervised,
                "topic": clean_topic,
                "max_rounds": eff_rounds,
            },
        )
        return handle

    async def call_meeting(
        self,
        caller_id: str,
        invitee_ids: Sequence[str],
        topic: str,
        *,
        supervised: bool = False,
        include_throne: bool = False,
        max_rounds: int = 3,
        trigger: str = "manual",
        brain: Any = None,
        runner: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        auto_approve: bool = False,
        prepared_handle: ActiveMeetingHandle | None = None,
        meeting_id: str | None = None,
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        t0_mono = time.monotonic()
        if prepared_handle is not None:
            handle = prepared_handle
            record = handle.record
            meeting_id = handle.meeting_id
            c_id = str(record["caller_id"])
            clean_invitees = list(record["invitee_ids"])
            clean_topic = str(record["topic"])
            eff_supervised = bool(record["supervised"])
            mode = str(record["mode"])
            if run_id and not handle.run_id:
                handle.run_id = str(run_id).strip()
        else:
            handle = self.prepare_meeting(
                caller_id,
                invitee_ids,
                topic,
                supervised=supervised,
                include_throne=include_throne,
                max_rounds=max_rounds,
                trigger=trigger,
                meeting_id=meeting_id,
                run_id=run_id,
            )
            record = handle.record
            meeting_id = handle.meeting_id
            c_id = str(record["caller_id"])
            clean_invitees = list(record["invitee_ids"])
            clean_topic = str(record["topic"])
            eff_supervised = bool(record["supervised"])
            mode = str(record["mode"])

        eff_run_id = handle.run_id
        record["status"] = "streaming"

        try:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Conclave cancelled")

            rejected_names: list[str] = []
            for iid in clean_invitees:
                rsvp = self.evaluate_meeting_invite(c_id, iid, clean_topic, supervised=eff_supervised)
                record["rsvps"][iid] = rsvp
                self._emit(
                    "celestia.meeting.rsvp",
                    {
                        "meeting_id": meeting_id,
                        "run_id": eff_run_id,
                        "shade_id": iid,
                        "decision": rsvp["decision"],
                        "reply": rsvp["reply"],
                        "score": rsvp["score"],
                    },
                )
                if rsvp["decision"] in ("accepted", "mandatory"):
                    record["attendees"].append(iid)
                else:
                    rejected_names.append(self._entity_name(iid))
                    if c_id in SHADE_IDS and rsvp["decision"] == "rejected":
                        with self._hp._lock:
                            cs = self._hp._shades[c_id]
                            cs["bonds"][iid] = _clamp(int(cs["bonds"].get(iid, 0)) - 5, -100, 100)
                            self._hp._record_memory_locked(
                                cs,
                                kind="rivalry",
                                summary=f"{self._entity_name(iid)} snubbed invite to [{clean_topic[:60]}].",
                                weight=7,
                                actors=[c_id, iid],
                            )
                            self._hp._persist_locked()
                        record["bond_deltas"].append(
                            {"from_id": c_id, "to_id": iid, "delta": -5, "reason": "rsvp_rejected"}
                        )

            non_caller_attendees = [a for a in record["attendees"] if a != c_id]
            if not non_caller_attendees:
                record["status"] = "all_rejected"
                if c_id in SHADE_IDS:
                    handle.turn_seq += 1
                    remark = f"Chamber empty ({', '.join(rejected_names) or 'no attendees'} declined). Logging the snub and moving on."
                    t_entry = {
                        "round": 1,
                        "turn_seq": handle.turn_seq,
                        "ts": _now_iso(),
                        "speaker_id": c_id,
                        "mood_state": self._hp.get_shade(c_id)["mood_state"],
                        "tier": "nano",
                        "model": "offline-nano",
                        "tokens_in": 40,
                        "tokens_out": 18,
                        "text": remark,
                    }
                    record["transcript"].append(t_entry)
                    self._emit(
                        "celestia.meeting.turn",
                        {
                            "meeting_id": meeting_id,
                            "run_id": eff_run_id,
                            "round": 1,
                            "turn_seq": handle.turn_seq,
                            "speaker_id": c_id,
                            "mood_state": t_entry["mood_state"],
                            "tier": "nano",
                            "text": remark,
                        },
                    )
            else:
                from core.providers import resolve_provider_tier_model

                eff_rounds = max(1, min(4, int(record.get("max_rounds") or max_rounds or 3)))
                shade_attendees = [a for a in record["attendees"] if a in SHADE_IDS]
                want_throne = bool(c_id == "heavenly_principles" or eff_supervised or record.get("include_throne"))
                if want_throne:
                    if c_id == "heavenly_principles":
                        speakers = ["heavenly_principles"] + shade_attendees
                        record["attendees"] = ["heavenly_principles"] + [a for a in shade_attendees if a != "heavenly_principles"]
                    else:
                        # Shades speak FIRST so dual-key striping on auth_headers_seen[:3] stays intact!
                        speakers = shade_attendees + ["heavenly_principles"]
                        if "heavenly_principles" not in record["attendees"]:
                            record["attendees"].append("heavenly_principles")
                        if not eff_supervised and record.get("include_throne"):
                            crash_rsvp = {
                                "decision": "throne_crash",
                                "score": 999,
                                "reply": "The Heavenly Principles enters the chamber uninvited to contest this coalition.",
                            }
                            record["rsvps"]["heavenly_principles"] = crash_rsvp
                            self._emit(
                                "celestia.meeting.rsvp",
                                {
                                    "meeting_id": meeting_id,
                                    "run_id": eff_run_id,
                                    "shade_id": "heavenly_principles",
                                    "decision": crash_rsvp["decision"],
                                    "reply": crash_rsvp["reply"],
                                    "score": crash_rsvp["score"],
                                },
                            )
                else:
                    speakers = list(shade_attendees)
                total_in = 0
                total_out = 0
                last_provider = (
                    str(getattr(getattr(brain, "config", None), "primary_provider", "") or "nvidia").strip().lower()
                    or "nvidia"
                )
                last_model = resolve_provider_tier_model(
                    last_provider,
                    tier="fast",
                    brain_config=getattr(brain, "config", None),
                )
                chamber_directives: list[dict[str, str]] = []
                last_intervention_note = ""
                last_intervention_actor = "heavenly_principles"

                for rnd in range(1, eff_rounds + 1):
                    spk_idx = 0
                    while spk_idx < len(speakers):
                        spk = speakers[spk_idx]
                        spk_idx += 1
                        if cancel_event is not None and cancel_event.is_set():
                            raise asyncio.CancelledError("Conclave cancelled")
                        # Drain live mid-stream interventions queued by the user (keep active for ALL remaining speakers!)
                        while handle.intervention_queue:
                            iv = handle.intervention_queue.pop(0)
                            record["supervised"] = True
                            handle.supervised = True
                            iv_note = str(iv.get("statement") or iv.get("edict_text") or "").strip()
                            iv_actor = str(iv.get("actor") or "heavenly_principles")
                            if iv_note:
                                chamber_directives.append(
                                    {
                                        "actor": iv_actor,
                                        "text": iv_note,
                                        "target": str(iv.get("target_shade_id") or ""),
                                    }
                                )
                                last_intervention_note = iv_note
                                last_intervention_actor = iv_actor
                            if iv_actor == "user" or iv.get("action") == "user_message":
                                handle.turn_seq += 1
                                u_turn = {
                                    "round": rnd,
                                    "turn_seq": handle.turn_seq,
                                    "ts": _now_iso(),
                                    "speaker_id": "user",
                                    "mood_state": "primordial",
                                    "stance": "decree",
                                    "tier": "user",
                                    "provider": "user",
                                    "model": "primordial-voice",
                                    "tokens_in": 0,
                                    "tokens_out": 0,
                                    "text": iv_note or "The User addressed the chamber.",
                                }
                                record["transcript"].append(u_turn)
                                self._emit(
                                    "celestia.meeting.turn",
                                    {
                                        "meeting_id": meeting_id,
                                        "run_id": eff_run_id,
                                        "round": rnd,
                                        "turn_seq": handle.turn_seq,
                                        "speaker_id": "user",
                                        "mood_state": "primordial",
                                        "stance": "decree",
                                        "tier": "user",
                                        "text": u_turn["text"],
                                    },
                                )
                                before_drain = self._snapshot_conclave_state(record, iv.get("target_shade_id"))
                                iv["fruit_summary"] = self._apply_user_chamber_fruit(
                                    record,
                                    statement=u_turn["text"],
                                    target_shade_id=iv.get("target_shade_id"),
                                )
                                iv["effects"] = self._diff_conclave_effects(
                                    before_drain,
                                    record,
                                    action=str(iv.get("action") or "user_message"),
                                    target_shade_id=iv.get("target_shade_id"),
                                    fruit_summary=iv["fruit_summary"],
                                )
                                if "heavenly_principles" not in speakers and (
                                    not iv.get("target_shade_id")
                                    or iv.get("target_shade_id") == "heavenly_principles"
                                ):
                                    speakers.append("heavenly_principles")
                                    if "heavenly_principles" not in record["attendees"]:
                                        record["attendees"].append("heavenly_principles")
                            record["interventions"].append(iv)
                            self._emit(
                                "celestia.meeting.intervened",
                                {"meeting_id": meeting_id, "run_id": eff_run_id, "intervention": iv},
                                priority=Priority.HIGH,
                            )

                        handle.turn_seq += 1
                        cur_seq = handle.turn_seq
                        self._emit(
                            "celestia.meeting.speaker_started",
                            {
                                "meeting_id": meeting_id,
                                "run_id": eff_run_id,
                                "round": rnd,
                                "max_rounds": eff_rounds,
                                "speaker_id": spk,
                                "turn_seq": cur_seq,
                            },
                            priority=Priority.HIGH,
                        )

                        def _emit_turn_delta(delta: str, _rnd: int = rnd, _spk: str = spk, _seq: int = cur_seq) -> None:
                            if not delta:
                                return
                            self._emit(
                                "celestia.meeting.turn_delta",
                                {
                                    "meeting_id": meeting_id,
                                    "run_id": eff_run_id,
                                    "round": _rnd,
                                    "speaker_id": _spk,
                                    "turn_seq": _seq,
                                    "delta": delta,
                                },
                                priority=Priority.HIGH,
                            )

                        turn = await self._generate_turn(
                            spk,
                            topic=clean_topic,
                            caller_id=c_id,
                            round_num=rnd,
                            transcript_tail=record["transcript"],
                            purpose=record["purpose"],
                            intervention_note=last_intervention_note,
                            intervention_actor=last_intervention_actor,
                            chamber_directives=chamber_directives,
                            attendees=speakers,
                            rejected_names=rejected_names,
                            meeting_id=meeting_id,
                            brain=brain,
                            runner=runner,
                            turn_seq=cur_seq,
                            run_id=eff_run_id,
                            cancel_event=cancel_event,
                            on_turn_delta=_emit_turn_delta,
                        )
                        record["transcript"].append(turn)
                        t_in = int(turn.get("tokens_in") or 0)
                        t_out = int(turn.get("tokens_out") or 0)
                        total_in += t_in
                        total_out += t_out
                        t_prov = turn.get("provider")
                        if t_prov not in (None, "", "offline", "runner"):
                            last_provider = str(t_prov).strip().lower()
                        last_model = str(turn.get("model") or last_model)
                        if spk in SHADE_IDS and t_prov not in (None, "", "offline", "runner") and (t_in + t_out) > 0:
                            try:
                                self._hp.record_shade_token_usage(
                                    spk,
                                    input_tokens=t_in,
                                    output_tokens=t_out,
                                    provider=last_provider,
                                    model=last_model,
                                    execution_source="conclave_turn",
                                    task=clean_topic,
                                )
                            except Exception:
                                logger.debug("Failed recording conclave turn token usage for %s", spk, exc_info=True)
                        self._emit(
                            "celestia.meeting.turn",
                            {
                                "meeting_id": meeting_id,
                                "run_id": eff_run_id,
                                "round": rnd,
                                "turn_seq": cur_seq,
                                "speaker_id": spk,
                                "mood_state": turn["mood_state"],
                                "stance": turn.get("stance", "accept"),
                                "tier": turn["tier"],
                                "text": turn["text"],
                            },
                        )

                # Post-round bond & loyalty dynamics (guard strictly to SHADE_IDS!)
                shade_speakers = [a for a in speakers if a in SHADE_IDS]
                throne_spoke = any(t.get("speaker_id") == "heavenly_principles" for t in record["transcript"])
                if len(shade_speakers) >= 2:
                    last_stance: dict[str, str] = {}
                    for t in record["transcript"]:
                        t_sid = str(t.get("speaker_id") or "")
                        if t_sid in SHADE_IDS:
                            last_stance[t_sid] = str(t.get("stance") or "accept").lower()
                    rebels = {sid for sid, st in last_stance.items() if st in ("rebel", "refuse")}
                    aligned = {sid for sid, st in last_stance.items() if st in ("accept", "obey", "negotiate")}
                    with self._hp._lock:
                        for a in shade_speakers:
                            for b in shade_speakers:
                                if a != b:
                                    sa = self._hp._shades[a]
                                    cur_b = int(sa["bonds"].get(b, 0))
                                    if throne_spoke and (
                                        (a in rebels and b in aligned) or (a in aligned and b in rebels)
                                    ):
                                        delta = -8
                                        d_reason = "ideological_clash_before_throne"
                                    else:
                                        delta = 2 if cur_b < 0 else 3
                                        d_reason = "constructive_conclave"
                                    sa["bonds"][b] = _clamp(cur_b + delta, -100, 100)
                                    record["bond_deltas"].append(
                                        {"from_id": a, "to_id": b, "delta": delta, "reason": d_reason}
                                    )
                        if throne_spoke:
                            p_deltas = record.setdefault("psyche_deltas", {})
                            for a in aligned:
                                if a in shade_speakers:
                                    self._hp._apply_psyche_delta_locked(
                                        self._hp._shades[a], loyalty=6, resentment=-8
                                    )
                                    cur_d = p_deltas.setdefault(a, {})
                                    cur_d["loyalty"] = int(cur_d.get("loyalty") or 0) + 6
                                    cur_d["resentment"] = int(cur_d.get("resentment") or 0) - 8
                        self._hp._persist_locked()

                total_tokens = total_in + total_out
                record["token_usage"] = {
                    "provider": last_provider,
                    "model": last_model,
                    "tier": "nano",
                    "tokens_in": total_in,
                    "tokens_out": total_out,
                    "total_tokens": total_tokens,
                    "est_usd": estimate_cost_usd(last_provider, last_model, input_tokens=total_in, output_tokens=total_out),
                }
                record["status"] = "completed"
                user_dirs = [d["text"] for d in chamber_directives if d.get("actor") == "user"]
                record["accord"] = await self._build_accord_async(
                    meeting_id,
                    clean_topic,
                    shade_speakers or speakers,
                    mode,
                    caller_id=c_id,
                    transcript=record["transcript"],
                    user_directives=user_dirs,
                    brain=brain,
                )

            record["ts_end"] = _now_iso()
            record["duration_ms"] = int((time.monotonic() - t0_mono) * 1000)
            self._append_revision(record)
            try:
                shade_att = [a for a in (record.get("attendees") or []) if a in SHADE_IDS]
                self.quorum_ledger.record_round(
                    shade_att,
                    round_id=meeting_id,
                    meeting_id=meeting_id,
                    topic=clean_topic,
                )
            except Exception:
                logger.debug("Failed recording quorum ledger round for %s", meeting_id, exc_info=True)
            self._emit(
                "celestia.meeting.closed",
                {
                    "meeting_id": meeting_id,
                    "revision": record["revision"],
                    "status": record["status"],
                    "mode": record["mode"],
                    "caller_id": record["caller_id"],
                    "approval_authority": record.get("approval_authority"),
                    "total_tokens": record["token_usage"]["total_tokens"],
                    "bond_deltas": record["bond_deltas"],
                    "accord": record["accord"],
                    "topic": record["topic"],
                },
                priority=Priority.HIGH,
            )
            final_rec = json.loads(json.dumps(record))
        finally:
            with self._lock:
                self._active_meetings.pop(meeting_id, None)

        if auto_approve and final_rec.get("status") == "completed" and isinstance(final_rec.get("accord"), dict):
            try:
                rev_res = await self.autonomous_review_accord(
                    meeting_id,
                    brain=brain,
                    registry=registry,
                    tool_ctx=tool_ctx,
                    runner=runner,
                )
                if rev_res.get("ok") and isinstance(rev_res.get("meeting"), dict):
                    final_rec = rev_res["meeting"]
            except Exception:
                logger.debug("Auto-approve review failed for %s", meeting_id, exc_info=True)
        return self._enrich_meeting_drama(final_rec)

    async def convene_sovereign_audience(
        self,
        target_shade_ids: Sequence[str],
        *,
        purpose: str = "counsel",
        agenda: str = "",
        reward_or_discipline: Mapping[str, Any] | None = None,
        brain: Any = None,
        runner: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        auto_approve: bool = False,
        prepared_handle: ActiveMeetingHandle | None = None,
        meeting_id: str | None = None,
        run_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        targets: list[str] = []
        for raw_t in target_shade_ids:
            canon = self._hp.resolve_shade_alias(raw_t)
            if canon and canon not in targets:
                targets.append(canon)
        if not targets:
            raise ValueError("At least one target Shade is required for a Sovereign Audience.")

        clean_purpose = str(purpose or "counsel").strip().lower()
        clean_agenda = str(agenda or f"Sovereign Audience ({clean_purpose})").strip()
        meeting = await self.call_meeting(
            "heavenly_principles",
            targets,
            clean_agenda,
            supervised=True,
            max_rounds=2,
            trigger="audience",
            brain=brain,
            runner=runner,
            registry=registry,
            tool_ctx=tool_ctx,
            auto_approve=auto_approve,
            prepared_handle=prepared_handle,
            meeting_id=meeting_id,
            run_id=run_id,
            cancel_event=cancel_event,
        )
        meeting["purpose"] = clean_purpose

        if isinstance(reward_or_discipline, Mapping) and reward_or_discipline.get("action"):
            act = str(reward_or_discipline.get("action"))
            t_sid = str(reward_or_discipline.get("shade_id") or targets[0])
            t_canon = self._hp.resolve_shade_alias(t_sid)
            before_aud = self._snapshot_conclave_state(meeting, t_canon)
            edict_txt, edict_obj = self._apply_intervention_action(
                action=act,
                target_shade_id=t_canon,
                authority=reward_or_discipline.get("authority"),
                transfer_to=reward_or_discipline.get("transfer_to"),
                statement=clean_agenda,
                reason=str(reward_or_discipline.get("reason") or clean_agenda),
            )
            aud_effects = self._diff_conclave_effects(
                before_aud,
                meeting,
                action=act,
                target_shade_id=t_canon,
                edict=edict_obj,
            )
            meeting["interventions"].append(
                {
                    "ts": _now_iso(),
                    "actor": "heavenly_principles",
                    "action": act,
                    "target_shade_id": t_canon,
                    "authority": reward_or_discipline.get("authority"),
                    "transfer_to": reward_or_discipline.get("transfer_to"),
                    "statement": clean_agenda,
                    "edict_text": edict_txt,
                    "edict_id": aud_effects["edict_id"],
                    "effects": aud_effects,
                }
            )
            meeting["revision"] = int(meeting.get("revision") or 1) + 1
            self._append_revision(meeting)
        return self._enrich_meeting_drama(meeting)

    def _normalize_actor(self, actor: str, action: str) -> str:
        raw = str(actor or "").strip().lower()
        if raw == "user" or action == "user_message":
            return "user"
        if raw in ("", "heavenly_principles", "hp", "throne", "sovereign"):
            return "heavenly_principles"
        canon = self._hp.resolve_shade_alias(raw)
        return canon or "heavenly_principles"

    async def autonomous_review_accord(
        self,
        meeting_id: str,
        *,
        reviewer_id: str | None = None,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        """Autonomously approve, amend, or veto a meeting Accord under its rightful governance authority."""
        mid = str(meeting_id or "").strip()
        record = self._get_raw_meeting(mid)
        if record is None:
            return {"ok": False, "not_found": True, "error": f"Meeting '{mid}' not found."}
        accord = record.get("accord")
        if not isinstance(accord, dict):
            return {"ok": False, "error": "This meeting has no Accord to review."}
        if accord.get("approved") or accord.get("approval_status") in ("approved", "vetoed"):
            return {"ok": True, "already_decided": True, "decision": accord.get("approval_status", "approved"), "meeting": self.get_meeting(mid)}

        caller_id = str(record.get("caller_id") or "heavenly_principles")
        auth_kind = str(
            accord.get("approval_authority")
            or record.get("approval_authority")
            or ("initiator_shade" if record.get("mode") == "unsupervised_conclave" and caller_id in SHADE_IDS else "heavenly_principles")
        )

        req_rev = self._normalize_actor(reviewer_id or "", "") if reviewer_id else ""
        if auth_kind == "heavenly_principles":
            if req_rev and req_rev != "heavenly_principles":
                return {
                    "ok": False,
                    "error": "SOVEREIGN_APPROVAL_REQUIRED: Only The Heavenly Principles may approve supervised or sovereign meeting directives.",
                }
            eff_reviewer = "heavenly_principles"
        else:
            if req_rev == "heavenly_principles":
                eff_reviewer = "heavenly_principles"
            elif req_rev and req_rev != caller_id:
                return {
                    "ok": False,
                    "error": "INITIATOR_APPROVAL_REQUIRED: Only the initiator Shade or The Heavenly Principles may approve a private conclave accord.",
                }
            else:
                eff_reviewer = caller_id

        if eff_reviewer in SHADE_IDS:
            r_shade = self._hp.get_shade(eff_reviewer)
            if r_shade.get("status") == "exiled" or r_shade.get("autonomy_paused"):
                return {
                    "ok": False,
                    "denied": True,
                    "error": f"EXILED_APPROVER_DENIED: {r_shade.get('name', eff_reviewer)} is exiled and cannot approve accords.",
                }

        # Evaluate decision (approve | amend | veto)
        decision = "approve"
        rationale = (
            f"Self-approved by initiator {self._entity_name(eff_reviewer)} after private conclave review."
            if eff_reviewer in SHADE_IDS
            else "Reviewed and ratified autonomously by The Heavenly Principles."
        )
        amended_lead: str | None = None

        transcript = record.get("transcript") or []
        all_rebel = bool(transcript) and all(str(t.get("stance") or "") in ("rebel", "refuse") for t in transcript if t.get("speaker_id") in SHADE_IDS)
        dispatch_sid = str(((accord.get("dispatch") or {}).get("shade_id") or ""))
        lead_exiled = dispatch_sid in SHADE_IDS and self._hp.get_shade(dispatch_sid)["status"] == "exiled"

        if eff_reviewer == "heavenly_principles" and all_rebel:
            decision = "veto"
            rationale = "Vetoed by The Heavenly Principles: participating Shades refused/rebelled without consensus."
        elif eff_reviewer == "heavenly_principles" and lead_exiled:
            active_alt = next((a for a in (record.get("attendees") or []) if a in SHADE_IDS and self._hp.get_shade(a)["status"] != "exiled"), None)
            if active_alt:
                decision = "amend"
                amended_lead = active_alt
                rationale = f"Amended by The Heavenly Principles: reassigned lead from exiled {dispatch_sid} to {self._entity_name(active_alt)}."
            else:
                decision = "veto"
                rationale = "Vetoed by The Heavenly Principles: assigned lead Shade is exiled with no active replacement."
        elif brain is not None and self._hp._has_live_cloud_key(brain):
            try:
                from core.brain import BrainContext, _parse_json_object

                tail = "\n".join(
                    f"- {self._entity_name(t['speaker_id'])} [{t.get('stance', 'accept')}]: {t['text'][:160]}"
                    for t in transcript[-6:]
                )
                role_desc = (
                    "The Heavenly Principles, sovereign ruler overseeing this supervised meeting"
                    if eff_reviewer == "heavenly_principles"
                    else f"{self._entity_name(eff_reviewer)}, initiator of this private Shade discussion"
                )
                prompt = (
                    f"As {role_desc}, decide whether to approve, amend, or veto this meeting Accord.\n"
                    f"Topic: {record.get('topic', '')}\n"
                    f"Accord: {accord.get('summary', '')}\n"
                    f"Transcript excerpt:\n{tail}\n\n"
                    'Respond JSON only: {"decision": "approve|amend|veto", "rationale": "1 crisp sentence", "lead_shade": "<optional shade_id>"}'
                )
                bctx = BrainContext(
                    surface="bubble",
                    thread_id=f"conclave_review_{mid}_{eff_reviewer}",
                    active_shade_id=eff_reviewer,
                    system_prompt_override=self._hp.compile_entity_system_prompt(eff_reviewer, task=str(record.get("topic") or "")),
                    isolate_from_kiri_persona=True,
                    speaker_label=self._entity_name(eff_reviewer),
                    key_lane="crown" if eff_reviewer == "heavenly_principles" else "pantheon",
                )
                resp = await brain.respond(prompt, context=bctx, mode="tutor" if eff_reviewer == "heavenly_principles" else "banter", is_user_reply=False, include_history=False)
                parsed = _parse_json_object(str(getattr(resp, "bubble", "") or ""))
                if isinstance(parsed, Mapping):
                    raw_d = str(parsed.get("decision") or "approve").strip().lower()
                    if raw_d in ("approve", "amend", "veto"):
                        decision = raw_d
                    if str(parsed.get("rationale") or "").strip():
                        rationale = str(parsed["rationale"]).strip()[:220]
                    if decision == "amend" and parsed.get("lead_shade"):
                        cand = self._hp.resolve_shade_alias(str(parsed["lead_shade"]))
                        if cand and self._hp.get_shade(cand)["status"] != "exiled":
                            amended_lead = cand
            except Exception:
                logger.debug("Autonomous accord review LLM fallback used for %s", mid, exc_info=True)

        if decision == "amend" and amended_lead:
            accord["dispatch"]["shade_id"] = amended_lead
            if accord.get("steps"):
                accord["steps"][0]["shade_id"] = amended_lead
            record["accord"] = accord
            record["revision"] = int(record.get("revision") or 1) + 1
            self._append_revision(record)

        action_to_run = "veto_accord" if decision == "veto" else "approve_accord"
        iv_res = await self.intervene_in_meeting(
            mid,
            action=action_to_run,
            actor=eff_reviewer,
            statement=rationale,
            reason=rationale,
            brain=brain,
            registry=registry,
            tool_ctx=tool_ctx,
            runner=runner,
        )
        return {
            **iv_res,
            "decision": decision,
            "reviewer_id": eff_reviewer,
            "rationale": rationale,
        }

    async def intervene_in_meeting(
        self,
        meeting_id: str,
        *,
        action: str,
        actor: str = "heavenly_principles",
        target_shade_id: str | None = None,
        authority: str | None = None,
        transfer_to: str | None = None,
        statement: str = "",
        reason: str = "",
        enforce_now: bool = False,
        brain: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        mid = str(meeting_id or "").strip()
        act = str(action or "statement").strip().lower()
        eff_actor = self._normalize_actor(actor, act)
        raw_t = str(target_shade_id or "").strip().lower()
        if raw_t in ("heavenly_principles", "hp", "throne", "sovereign"):
            t_canon: str | None = "heavenly_principles"
        else:
            t_canon = self._hp.resolve_shade_alias(target_shade_id) if target_shade_id else None

        if act == "auto_review_accord":
            return await self.autonomous_review_accord(
                mid,
                reviewer_id=(eff_actor if eff_actor != "user" else None),
                brain=brain,
                registry=registry,
                tool_ctx=tool_ctx,
                runner=runner,
            )

        # Active in-flight mid-conclave intervention
        with self._lock:
            active_handle = self._active_meetings.get(mid)

        if active_handle is not None and act not in ("approve_accord", "veto_accord"):
            before_live = self._snapshot_conclave_state(active_handle.record, t_canon)
            live_edict_obj: dict[str, Any] | None = None
            if eff_actor == "user" or act == "user_message":
                edict_txt = statement.strip() or "The User addressed the chamber."
            elif act == "hp_arbitrate":
                edict_txt = "The Heavenly Principles steps in to arbitrate."
            else:
                edict_txt, live_edict_obj = self._apply_intervention_action(
                    action=act,
                    target_shade_id=t_canon,
                    authority=authority,
                    transfer_to=transfer_to,
                    statement=statement,
                    reason=reason,
                )
            live_effects = self._diff_conclave_effects(
                before_live,
                active_handle.record,
                action=act,
                target_shade_id=t_canon,
                edict=live_edict_obj,
            )
            iv = {
                "ts": _now_iso(),
                "actor": eff_actor,
                "action": act,
                "target_shade_id": t_canon,
                "authority": authority,
                "transfer_to": transfer_to,
                "statement": statement,
                "edict_text": edict_txt,
                "edict_id": live_effects["edict_id"],
                "effects": live_effects,
            }
            active_handle.intervention_queue.append(iv)
            return {
                "ok": True,
                "live_queued": True,
                "meeting": self._enrich_meeting_drama(json.loads(json.dumps(active_handle.record))),
                "intervention": iv,
            }

        record = self._get_raw_meeting(mid)
        if record is None:
            return {"ok": False, "not_found": True, "error": f"Meeting '{mid}' not found."}

        before_state = self._snapshot_conclave_state(record, t_canon)
        edict_obj: dict[str, Any] | None = None
        accord_result: dict[str, Any] | None = None
        if act in ("approve_accord", "veto_accord"):
            accord = record.get("accord")
            if not isinstance(accord, dict):
                return {"ok": False, "error": "This meeting has no Accord to ratify."}
            is_private = record.get("mode") == "unsupervised_conclave"
            caller_id = str(record.get("caller_id") or "")

            # Enforce dual approval ownership (Items 7 & 8)
            if not is_private and eff_actor != "heavenly_principles":
                return {
                    "ok": False,
                    "error": "SOVEREIGN_APPROVAL_REQUIRED: Only The Heavenly Principles may approve or veto supervised/sovereign meeting directives.",
                    "meeting": record,
                }
            if is_private and eff_actor not in ("heavenly_principles", caller_id):
                return {
                    "ok": False,
                    "error": "INITIATOR_APPROVAL_REQUIRED: Only the initiator Shade or The Heavenly Principles may approve or veto a private conclave accord.",
                    "meeting": record,
                }
            if eff_actor in SHADE_IDS:
                a_shade = self._hp.get_shade(eff_actor)
                if a_shade.get("status") == "exiled" or a_shade.get("autonomy_paused"):
                    return {
                        "ok": False,
                        "denied": True,
                        "error": f"EXILED_APPROVER_DENIED: {a_shade.get('name', eff_actor)} is exiled and cannot approve accords.",
                        "meeting": record,
                    }

            if act == "veto_accord":
                accord["approved"] = False
                accord["approval_status"] = "vetoed"
                accord["approved_by"] = eff_actor
                accord["approval_rationale"] = (statement or reason or "Accord vetoed.").strip()[:240]
                accord["approved_ts"] = _now_iso()
                edict_txt = f"ACCORD VETOED — {self._entity_name(eff_actor)} vetoed Conclave [{mid}]. {accord['approval_rationale']}"
            else:
                dispatch = accord.get("dispatch") if isinstance(accord.get("dispatch"), dict) else {}
                d_kind = str(dispatch.get("kind") or "advisory")
                cur_trust = normalize_trust_mode(
                    getattr(tool_ctx, "trust_mode", None)
                    or (getattr(getattr(tool_ctx, "state", None), "trust_mode", "full_auto") if tool_ctx is not None else "full_auto")
                )
                if cur_trust == "plan" and d_kind in ("shade_order", "multi_shade_plan", "sovereign_decree"):
                    return {
                        "ok": False,
                        "blocked_plan_mode": True,
                        "error": "Switch Trust Mode out of Plan (read-only) to execute mutating Accords.",
                        "meeting": record,
                    }

                sovereign_auth = eff_actor == "heavenly_principles"
                exec_source = "hp_directive" if sovereign_auth else "private_accord"
                accord["approved"] = True
                accord["approval_status"] = "approved"
                accord["approved_by"] = eff_actor
                accord["approval_rationale"] = (
                    statement
                    or reason
                    or ("Ratified by The Heavenly Principles." if sovereign_auth else f"Self-approved by initiator {self._entity_name(eff_actor)}.")
                ).strip()[:240]
                accord["approved_ts"] = _now_iso()
                with self._hp._lock:
                    for sid in record.get("attendees") or []:
                        if sid in SHADE_IDS:
                            self._hp._apply_psyche_delta_locked(self._hp._shades[sid], merit=4, loyalty=3)
                    self._hp._persist_locked()

                steps = accord.get("steps") if isinstance(accord.get("steps"), list) else []
                if d_kind == "multi_shade_plan" and len(steps) > 1:
                    step_receipts: list[str] = []
                    all_ok = True
                    for st_idx, st_item in enumerate(steps[:3]):
                        st_sid = self._hp.resolve_shade_alias(str(st_item.get("shade_id") or ""))
                        st_task = str(st_item.get("task") or accord.get("summary") or "")
                        if not st_sid:
                            continue
                        prev_ctx = ("\nPrior steps:\n" + "\n".join(step_receipts)) if step_receipts else ""
                        step_tctx = (
                            replace(tool_ctx, thread_id=f"celestia_accord_{mid}_s{st_idx}")
                            if isinstance(tool_ctx, ToolContext)
                            else tool_ctx
                        )
                        sr = await self._hp.invoke_shade(
                            st_sid,
                            f"Execute Accord [{mid}] step: {st_task}{prev_ctx}",
                            brain=brain,
                            registry=registry,
                            tool_ctx=step_tctx,
                            runner=runner,
                            sovereign_authorized=sovereign_auth,
                            execution_source=exec_source,
                            meeting_id=mid,
                            requester=eff_actor,
                        )
                        all_ok = all_ok and bool(sr.get("ok", True))
                        step_receipts.append(f"{self._entity_name(st_sid)}: {str(sr.get('reply') or '')[:160]}")
                    accord_result = {
                        "ok": all_ok,
                        "reply": " | ".join(step_receipts),
                    }
                elif d_kind == "shade_order" and dispatch.get("shade_id"):
                    step_tctx = (
                        replace(tool_ctx, thread_id=f"celestia_accord_{mid}_solo")
                        if isinstance(tool_ctx, ToolContext)
                        else tool_ctx
                    )
                    accord_result = await self._hp.invoke_shade(
                        str(dispatch["shade_id"]),
                        str(dispatch.get("task") or record.get("topic") or ""),
                        brain=brain,
                        registry=registry,
                        tool_ctx=step_tctx,
                        runner=runner,
                        sovereign_authorized=sovereign_auth,
                        execution_source=exec_source,
                        meeting_id=mid,
                        requester=eff_actor,
                    )
                elif d_kind == "sovereign_decree":
                    accord_result = await self._hp.issue_sovereign_decree(
                        str(dispatch.get("task") or record.get("topic") or ""),
                        brain=brain,
                        registry=registry,
                        tool_ctx=tool_ctx,
                        runner=runner,
                        sovereign_authorized=sovereign_auth,
                    )
                else:
                    accord_result = {"ok": True, "inject_prompt": str(dispatch.get("task") or accord.get("summary") or "")}

                accord_ok = bool(accord_result.get("ok", True))
                accord["execution_result"] = {
                    "ok": accord_ok,
                    "summary": str(accord_result.get("reply") or accord_result.get("verdict") or accord_result.get("inject_prompt") or "")[:300],
                }
                if accord_ok and self._hp._autonomy_engine is not None and hasattr(self._hp._autonomy_engine, "blackboard"):
                    for bb_ref in set(re.findall(r"\b(bb_[0-9a-f]{6,12})\b", f"{record.get('topic', '')} {accord.get('summary', '')}")):
                        try:
                            existing_bb = self._hp._autonomy_engine.blackboard.get_item(bb_ref)
                            if existing_bb and existing_bb.get("status") != "resolved":
                                self._hp._autonomy_engine.blackboard.resolve(
                                    bb_ref,
                                    eff_actor,
                                    f"Addressed via Conclave Accord [{mid}].",
                                )
                        except Exception:
                            pass
                if sovereign_auth:
                    edict_txt = f"ACCORD RATIFIED — The Throne approves Conclave [{mid}] and orders immediate execution."
                else:
                    edict_txt = f"ACCORD APPROVED — Initiator {self._entity_name(eff_actor)} approved private Conclave [{mid}] and initiated execution."
        elif eff_actor == "user" or act == "user_message":
            edict_txt = statement.strip() or "The User addressed the chamber."
            next_rnd = max((int(t.get("round") or 1) for t in (record.get("transcript") or [])), default=0) + 1
            next_seq = max((int(t.get("turn_seq") or 0) for t in (record.get("transcript") or [])), default=len(record.get("transcript") or [])) + 1
            user_turn = {
                "round": next_rnd,
                "turn_seq": next_seq,
                "ts": _now_iso(),
                "speaker_id": "user",
                "mood_state": "primordial",
                "stance": "decree",
                "tier": "user",
                "provider": "user",
                "model": "primordial-voice",
                "tokens_in": 0,
                "tokens_out": 0,
                "text": edict_txt,
            }
            record.setdefault("transcript", []).append(user_turn)
            self._emit(
                "celestia.meeting.turn",
                {
                    "meeting_id": mid,
                    "round": user_turn["round"],
                    "turn_seq": user_turn["turn_seq"],
                    "speaker_id": "user",
                    "mood_state": "primordial",
                    "stance": "decree",
                    "tier": "user",
                    "text": user_turn["text"],
                },
            )
        elif act == "hp_arbitrate":
            att_now = list(record.get("attendees") or [])
            if "heavenly_principles" not in att_now:
                att_now.append("heavenly_principles")
                record["attendees"] = att_now
            next_rnd = max((int(t.get("round") or 1) for t in (record.get("transcript") or [])), default=0) + 1
            next_seq = max((int(t.get("turn_seq") or 0) for t in (record.get("transcript") or [])), default=len(record.get("transcript") or [])) + 1
            hp_turn = await self._generate_turn(
                "heavenly_principles",
                topic=str(record.get("topic") or ""),
                caller_id="user",
                round_num=next_rnd,
                transcript_tail=record.get("transcript") or [],
                purpose="sovereign_arbitration",
                intervention_note=statement.strip() or "Arbitrate the positions above, address any Shade defiance or conflict, and issue a decisive ruling.",
                intervention_actor="user",
                attendees=record.get("attendees") or [],
                meeting_id=mid,
                brain=brain,
                runner=runner,
                turn_seq=next_seq,
            )
            edict_txt = str(hp_turn.get("text") or "The Heavenly Principles has ruled.")
            record.setdefault("transcript", []).append(hp_turn)
            self._emit(
                "celestia.meeting.turn",
                {
                    "meeting_id": mid,
                    "round": hp_turn["round"],
                    "turn_seq": hp_turn.get("turn_seq", next_seq),
                    "speaker_id": "heavenly_principles",
                    "mood_state": hp_turn["mood_state"],
                    "stance": hp_turn.get("stance", "sovereign"),
                    "tier": hp_turn["tier"],
                    "text": hp_turn["text"],
                },
            )
            self._hp.record_sovereign_memory(f"Arbitrated Conclave [{mid}]: {edict_txt[:120]}")
        else:
            edict_txt, edict_obj = self._apply_intervention_action(
                action=act,
                target_shade_id=t_canon,
                authority=authority,
                transfer_to=transfer_to,
                statement=statement,
                reason=reason,
            )

        iv: dict[str, Any] = {
            "ts": _now_iso(),
            "actor": eff_actor,
            "action": act,
            "target_shade_id": t_canon,
            "authority": authority,
            "transfer_to": transfer_to,
            "statement": statement,
            "edict_text": edict_txt,
        }
        record.setdefault("interventions", []).append(iv)
        if eff_actor == "heavenly_principles":
            record["supervised"] = True

        reaction_turns: list[dict[str, Any]] = []
        reaction_turn: dict[str, Any] | None = None
        fruit_summary = ""

        if eff_actor == "user" or act == "user_message":
            attending_shades = [a for a in (record.get("attendees") or []) if a in SHADE_IDS]
            if not attending_shades:
                c_id_fb = str(record.get("caller_id") or "")
                attending_shades = [c_id_fb] if c_id_fb in SHADE_IDS else ["reason", "death"]
            if t_canon == "heavenly_principles":
                wave = ["heavenly_principles"] + attending_shades[:1]
            elif t_canon in SHADE_IDS:
                wave = [t_canon] + (
                    ["heavenly_principles"]
                    if (record.get("supervised") or "heavenly_principles" in (record.get("attendees") or []))
                    else []
                )
            else:
                wave = attending_shades[:3] + ["heavenly_principles"]
            if "heavenly_principles" in wave and "heavenly_principles" not in (record.get("attendees") or []):
                record.setdefault("attendees", []).append("heavenly_principles")

            cur_rnd = max((int(t.get("round") or 1) for t in (record.get("transcript") or [])), default=1)
            cur_seq = max((int(t.get("turn_seq") or 0) for t in (record.get("transcript") or [])), default=len(record.get("transcript") or []))
            u_dirs_ctx = [{"actor": "user", "text": edict_txt, "target": t_canon or ""}]
            for w_spk in wave:
                cur_seq += 1
                rt = await self._generate_turn(
                    w_spk,
                    topic=str(record.get("topic") or ""),
                    caller_id="user",
                    round_num=cur_rnd,
                    transcript_tail=record.get("transcript") or [],
                    purpose="user_directive_reaction",
                    intervention_note=edict_txt,
                    intervention_actor="user",
                    chamber_directives=u_dirs_ctx,
                    attendees=record.get("attendees") or [],
                    meeting_id=mid,
                    brain=brain,
                    runner=runner,
                    turn_seq=cur_seq,
                )
                record.setdefault("transcript", []).append(rt)
                reaction_turns.append(rt)
                self._emit(
                    "celestia.meeting.turn",
                    {
                        "meeting_id": mid,
                        "round": rt["round"],
                        "turn_seq": rt.get("turn_seq", cur_seq),
                        "speaker_id": rt["speaker_id"],
                        "mood_state": rt["mood_state"],
                        "stance": rt.get("stance", "accept"),
                        "tier": rt["tier"],
                        "text": rt["text"],
                    },
                )
            reaction_turn = reaction_turns[0] if reaction_turns else None

            fruit_summary = self._apply_user_chamber_fruit(
                record,
                statement=edict_txt,
                target_shade_id=t_canon,
                reaction_turns=reaction_turns,
            )

            # Re-synthesize the Accord around ALL user directives (governed by latest decree)
            all_u_dirs = [
                str(x.get("statement") or x.get("edict_text") or "").strip()
                for x in (record.get("interventions") or [])
                if (x.get("actor") == "user" or x.get("action") == "user_message")
                and str(x.get("statement") or x.get("edict_text") or "").strip()
            ]
            if not all_u_dirs:
                all_u_dirs = [edict_txt]
            new_accord = await self._build_accord_async(
                mid,
                str(record.get("topic") or ""),
                attending_shades,
                str(record.get("mode") or "supervised_conclave"),
                caller_id=str(record.get("caller_id") or "heavenly_principles"),
                transcript=record.get("transcript") or [],
                user_directives=all_u_dirs,
                brain=brain,
            )
            new_accord["approved"] = False
            new_accord["approval_status"] = "pending"
            record["accord"] = new_accord
            fruit_summary = f"{fruit_summary} · Accord rewritten" if fruit_summary else "Accord rewritten"

            if enforce_now and isinstance(record.get("accord"), dict):
                acc_e = record["accord"]
                disp_e = acc_e.get("dispatch") if isinstance(acc_e.get("dispatch"), dict) else {}
                d_kind_e = str(disp_e.get("kind") or "shade_order")
                acc_e["approved"] = True
                acc_e["approval_status"] = "approved"
                acc_e["approved_by"] = "user"
                acc_e["approval_rationale"] = f"Enforced immediately by User Primordial Voice: {edict_txt[:180]}"
                acc_e["approved_ts"] = _now_iso()
                steps_e = acc_e.get("steps") if isinstance(acc_e.get("steps"), list) else []
                if d_kind_e == "multi_shade_plan" and len(steps_e) > 1:
                    s_rec: list[str] = []
                    all_ok = True
                    for s_idx, st_it in enumerate(steps_e[:3]):
                        st_sid = self._hp.resolve_shade_alias(str(st_it.get("shade_id") or ""))
                        st_task = str(st_it.get("task") or edict_txt)
                        if not st_sid:
                            continue
                        st_tctx = (
                            replace(tool_ctx, thread_id=f"celestia_user_{mid}_s{s_idx}")
                            if isinstance(tool_ctx, ToolContext)
                            else tool_ctx
                        )
                        sr = await self._hp.invoke_shade(
                            st_sid,
                            f"Execute User Primordial Directive [{mid}]: {st_task}",
                            brain=brain,
                            registry=registry,
                            tool_ctx=st_tctx,
                            runner=runner,
                            sovereign_authorized=True,
                            execution_source="user_directive",
                            meeting_id=mid,
                            requester="user",
                        )
                        all_ok = all_ok and bool(sr.get("ok", True))
                        s_rec.append(f"{self._entity_name(st_sid)}: {str(sr.get('reply') or '')[:140]}")
                    accord_result = {"ok": all_ok, "reply": " | ".join(s_rec)}
                elif disp_e.get("shade_id") in SHADE_IDS:
                    st_tctx = (
                        replace(tool_ctx, thread_id=f"celestia_user_{mid}_solo")
                        if isinstance(tool_ctx, ToolContext)
                        else tool_ctx
                    )
                    accord_result = await self._hp.invoke_shade(
                        str(disp_e["shade_id"]),
                        f"Execute User Primordial Directive [{mid}]: {str(disp_e.get('task') or edict_txt)}",
                        brain=brain,
                        registry=registry,
                        tool_ctx=st_tctx,
                        runner=runner,
                        sovereign_authorized=True,
                        execution_source="user_directive",
                        meeting_id=mid,
                        requester="user",
                    )
                else:
                    accord_result = {"ok": True, "reply": edict_txt}
                acc_e["execution_result"] = {
                    "ok": bool((accord_result or {}).get("ok", True)),
                    "summary": str((accord_result or {}).get("reply") or (accord_result or {}).get("verdict") or "")[:300],
                }
                fruit_summary = f"{fruit_summary} · Accord enforced"

            iv["fruit_summary"] = fruit_summary
        else:
            # Generate 1 immediate in-character reaction turn from the targeted or lead Shade
            reactor = (
                (t_canon if t_canon in SHADE_IDS else None)
                or next((a for a in (record.get("attendees") or []) if a in SHADE_IDS and a != eff_actor), None)
                or next((a for a in (record.get("attendees") or []) if a in SHADE_IDS), None)
            )
            if reactor:
                reaction_turn = await self._generate_turn(
                    reactor,
                    topic=str(record.get("topic") or ""),
                    caller_id="user" if eff_actor == "user" else ("heavenly_principles" if eff_actor == "heavenly_principles" else eff_actor),
                    round_num=max(1, len(record.get("transcript") or []) + 1),
                    transcript_tail=record.get("transcript") or [],
                    purpose="intervention_reaction",
                    intervention_note=statement or edict_txt,
                    intervention_actor=eff_actor,
                    attendees=record.get("attendees") or [],
                    meeting_id=mid,
                    brain=brain,
                    runner=runner,
                )
                record.setdefault("transcript", []).append(reaction_turn)
                reaction_turns.append(reaction_turn)
                self._emit(
                    "celestia.meeting.turn",
                    {
                        "meeting_id": mid,
                        "round": reaction_turn["round"],
                        "speaker_id": reaction_turn["speaker_id"],
                        "mood_state": reaction_turn["mood_state"],
                        "stance": reaction_turn.get("stance", "accept"),
                        "tier": reaction_turn["tier"],
                        "text": reaction_turn["text"],
                    },
                )

        effects = self._diff_conclave_effects(
            before_state,
            record,
            action=act,
            target_shade_id=t_canon,
            edict=edict_obj,
            fruit_summary=fruit_summary,
        )
        iv["edict_id"] = effects["edict_id"]
        iv["effects"] = effects

        record["revision"] = int(record.get("revision") or 1) + 1
        self._append_revision(record)
        self._emit(
            "celestia.meeting.intervened",
            {"meeting_id": mid, "intervention": iv, "reaction_turn": reaction_turn, "reaction_turns": reaction_turns},
            priority=Priority.HIGH,
        )
        self._emit(
            "celestia.meeting.closed",
            {
                "meeting_id": mid,
                "revision": record["revision"],
                "status": record["status"],
                "mode": record["mode"],
                "total_tokens": int((record.get("token_usage") or {}).get("total_tokens") or 0),
                "bond_deltas": record.get("bond_deltas") or [],
                "accord": record.get("accord"),
                "topic": record.get("topic"),
            },
            priority=Priority.HIGH,
        )
        return {
            "ok": True,
            "meeting": self._enrich_meeting_drama(record),
            "intervention": iv,
            "reaction_turn": reaction_turn,
            "reaction_turns": reaction_turns,
            "fruit_summary": fruit_summary,
            "accord_result": accord_result,
        }

    # ------------------------------------------------------------------
    # Event- & Ouroboros-Triggered Background Auto-Conclaves
    # ------------------------------------------------------------------

    async def maybe_trigger_auto_conclave(
        self,
        event_kind: str,
        summary: str,
        *,
        caller_id: str = "time",
        invitee_ids: Sequence[str] = ("reason", "death"),
        force: bool = False,
        brain: Any = None,
        runner: Any = None,
        registry: ToolRegistry | None = None,
        tool_ctx: ToolContext | None = None,
        auto_approve: bool = False,
    ) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            if not force and self._last_auto_ts > 0 and (now - self._last_auto_ts) < self._auto_cooldown_s:
                return None
            c_id = self._hp.resolve_shade_alias(caller_id) or "time"
            c_shade = self._hp.get_shade(c_id)
            if c_shade["status"] == "exiled" or c_shade.get("autonomy_paused"):
                return None
            elig_invitees = []
            for raw_i in invitee_ids:
                ic = self._hp.resolve_shade_alias(raw_i)
                if ic and ic != c_id:
                    ish = self._hp.get_shade(ic)
                    if ish["status"] != "exiled" and not ish.get("autonomy_paused"):
                        elig_invitees.append(ic)
            if not elig_invitees:
                return None
            self._last_auto_ts = now

        return await self.call_meeting(
            c_id,
            elig_invitees,
            f"[{event_kind}] {summary}",
            supervised=False,
            max_rounds=2,
            trigger=f"auto:{event_kind}",
            brain=brain,
            runner=runner,
            registry=registry,
            tool_ctx=tool_ctx,
            auto_approve=auto_approve,
        )

    # ------------------------------------------------------------------
    # Archive Query, Export & Unified Chronicle
    # ------------------------------------------------------------------

    @staticmethod
    def _accord_status_of(record: Mapping[str, Any]) -> str | None:
        acc = record.get("accord")
        if not isinstance(acc, Mapping):
            return None
        return str(acc.get("approval_status") or ("approved" if acc.get("approved") else "pending"))

    def _snapshot_conclave_state(
        self,
        record: Mapping[str, Any],
        target_shade_id: str | None,
    ) -> dict[str, Any]:
        shades_snap: dict[str, dict[str, Any]] = {}
        with self._hp._lock:
            for sid in SHADE_IDS:
                s = self._hp._shades.get(sid)
                if not s:
                    continue
                shades_snap[sid] = {
                    "psyche": {k: int(s.get(k) or 0) for k in _PSYCHE_METRICS},
                    "bonds": {
                        peer: int((s.get("bonds") or {}).get(peer, 0))
                        for peer in SHADE_IDS
                        if peer != sid
                    },
                    "status": str(s.get("status") or "active"),
                }
        acc = record.get("accord")
        return {
            "shades": shades_snap,
            "bond_count": len(record.get("bond_deltas") or []),
            "accord_status": self._accord_status_of(record),
            "accord_summary": str(acc.get("summary") or "") if isinstance(acc, Mapping) else "",
            "target_status": (
                shades_snap[target_shade_id]["status"]
                if target_shade_id and target_shade_id in shades_snap
                else None
            ),
        }

    def _diff_conclave_effects(
        self,
        before: Mapping[str, Any],
        record: Mapping[str, Any],
        *,
        action: str,
        target_shade_id: str | None,
        edict: Mapping[str, Any] | None = None,
        fruit_summary: str = "",
    ) -> dict[str, Any]:
        bond_slice = [
            dict(b)
            for b in (record.get("bond_deltas") or [])[int(before.get("bond_count") or 0) :]
            if isinstance(b, Mapping)
        ]
        seen_pairs = {(str(b.get("from_id") or ""), str(b.get("to_id") or "")) for b in bond_slice}
        psyche_deltas: dict[str, dict[str, int]] = {}
        before_shades = before.get("shades") if isinstance(before.get("shades"), Mapping) else {}
        with self._hp._lock:
            for sid in SHADE_IDS:
                s = self._hp._shades.get(sid)
                b_sh = before_shades.get(sid)
                if not s or not isinstance(b_sh, Mapping):
                    continue
                b_psyche = b_sh.get("psyche") or {}
                s_diff: dict[str, int] = {}
                for k in _PSYCHE_METRICS:
                    delta = int(s.get(k) or 0) - int(b_psyche.get(k) or 0)
                    if delta != 0:
                        s_diff[k] = delta
                if s_diff:
                    psyche_deltas[sid] = s_diff
                b_bonds = b_sh.get("bonds") or {}
                cur_bonds = s.get("bonds") or {}
                for peer in SHADE_IDS:
                    if peer == sid or (sid, peer) in seen_pairs:
                        continue
                    db = int(cur_bonds.get(peer, 0)) - int(b_bonds.get(peer, 0))
                    if db != 0:
                        bond_slice.append(
                            {
                                "from_id": sid,
                                "to_id": peer,
                                "delta": db,
                                "reason": f"intervention_{action}",
                            }
                        )
                        seen_pairs.add((sid, peer))
            target_status_after = (
                str(self._hp._shades[target_shade_id].get("status") or "active")
                if target_shade_id and target_shade_id in self._hp._shades
                else None
            )
        accord_after = self._accord_status_of(record)
        acc = record.get("accord")
        after_summary = str(acc.get("summary") or "") if isinstance(acc, Mapping) else ""
        edict_id = str(edict.get("id")) if isinstance(edict, Mapping) and edict.get("id") else None
        return {
            "bond_deltas": bond_slice,
            "psyche_deltas": psyche_deltas,
            "accord_status_before": before.get("accord_status"),
            "accord_status_after": accord_after,
            "accord_rewritten": bool(after_summary and after_summary != str(before.get("accord_summary") or "")),
            "target_status_before": before.get("target_status"),
            "target_status_after": target_status_after,
            "edict_id": edict_id,
            "fruit_summary": str(fruit_summary or ""),
        }

    def _get_raw_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        mid = str(meeting_id or "").strip()
        with self._lock:
            active_handle = self._active_meetings.get(mid)
            if active_handle is not None:
                return json.loads(json.dumps(active_handle.record))
            rec = self._meetings_by_id.get(mid)
            if rec is None:
                return None
            return json.loads(json.dumps(rec))

    @staticmethod
    def _enrich_meeting_drama(record: dict[str, Any]) -> dict[str, Any]:
        drama = compute_meeting_drama(record)
        return {
            **record,
            "drama_summary": drama["drama_summary"],
            "drama_timeline": drama["drama_timeline"],
        }

    def get_meeting_drama(self, meeting_id: str) -> dict[str, Any] | None:
        raw = self._get_raw_meeting(meeting_id)
        if raw is None:
            return None
        return {"ok": True, "meeting_id": raw["id"], **compute_meeting_drama(raw)}

    def get_meeting(self, meeting_id: str) -> dict[str, Any] | None:
        raw = self._get_raw_meeting(meeting_id)
        if raw is None:
            return None
        return self._enrich_meeting_drama(raw)

    def query_meetings(
        self,
        *,
        mode: str | None = None,
        shade_id: str | None = None,
        supervised: bool | None = None,
        has_rejections: bool | None = None,
        has_interventions: bool | None = None,
        search: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            merged: dict[str, dict[str, Any]] = {mid: r for mid, r in self._meetings_by_id.items()}
            for mid, handle in self._active_meetings.items():
                merged[mid] = handle.record
            all_recs = [json.loads(json.dumps(r)) for r in merged.values()]

        all_recs.sort(key=lambda r: (str(r.get("ts_start") or ""), str(r.get("id") or "")), reverse=True)
        q = str(search or "").strip().lower()
        s_filter = self._hp.resolve_shade_alias(shade_id) if shade_id else None

        filtered: list[dict[str, Any]] = []
        for r in all_recs:
            if mode and r.get("mode") != mode:
                continue
            if supervised is not None and bool(r.get("supervised")) != bool(supervised):
                continue
            if s_filter:
                parts = {r.get("caller_id"), *(r.get("invitee_ids") or []), *(r.get("attendees") or [])}
                if s_filter not in parts:
                    continue
            if has_rejections is True:
                rsvps = r.get("rsvps") or {}
                if not any(isinstance(v, dict) and v.get("decision") == "rejected" for v in rsvps.values()):
                    continue
            if has_interventions is True and not (r.get("interventions") or []):
                continue
            if q:
                blob = json.dumps(
                    {
                        "topic": r.get("topic"),
                        "transcript": [t.get("text") for t in (r.get("transcript") or [])],
                        "interventions": [i.get("edict_text") for i in (r.get("interventions") or [])],
                    },
                    ensure_ascii=False,
                ).lower()
                if q not in blob:
                    continue
            filtered.append(r)

        total = len(filtered)
        page = [
            self._enrich_meeting_drama(r)
            for r in filtered[max(0, int(offset)) : max(0, int(offset)) + max(1, min(200, int(limit)))]
        ]

        stats = {
            "total_meetings": len(all_recs),
            "private_conclaves": sum(1 for r in all_recs if r.get("mode") == "unsupervised_conclave"),
            "supervised_conclaves": sum(1 for r in all_recs if r.get("mode") == "supervised_conclave"),
            "sovereign_audiences": sum(1 for r in all_recs if r.get("mode") == "sovereign_audience"),
            "total_rejections": sum(
                sum(1 for v in (r.get("rsvps") or {}).values() if isinstance(v, dict) and v.get("decision") == "rejected")
                for r in all_recs
            ),
            "total_interventions": sum(len(r.get("interventions") or []) for r in all_recs),
            "pending_accords": sum(
                1 for r in all_recs if isinstance(r.get("accord"), dict) and not r["accord"].get("approved")
            ),
            "total_tokens": sum(int((r.get("token_usage") or {}).get("total_tokens") or 0) for r in all_recs),
        }
        return {"ok": True, "meetings": page, "total": total, "stats": stats}

    def export_meeting_markdown(self, meeting_id: str) -> str:
        rec = self.get_meeting(meeting_id)
        if rec is None:
            raise KeyError(f"Meeting '{meeting_id}' not found.")
        lines = [
            f"# {rec['mode'].replace('_', ' ').title()} — {rec['id']} (rev {rec.get('revision', 1)})",
            "",
            f"- **Topic:** {rec.get('topic', '')}",
            f"- **Caller:** {self._entity_name(str(rec.get('caller_id', '')))}",
            f"- **Supervised:** {'Yes' if rec.get('supervised') else 'No'}",
            f"- **Status:** {rec.get('status', '')}",
            f"- **Started:** {rec.get('ts_start', '')}",
            f"- **Tokens:** {(rec.get('token_usage') or {}).get('total_tokens', 0)}",
            "",
            "## RSVPs",
        ]
        for sid, rsvp in (rec.get("rsvps") or {}).items():
            lines.append(f"- **{self._entity_name(sid)}**: `{rsvp.get('decision')}` (score {rsvp.get('score')}) — \"{rsvp.get('reply')}\"")
        lines.extend(["", "## Transcript"])
        for t in rec.get("transcript") or []:
            lines.append(f"**{self._entity_name(str(t.get('speaker_id', '')))}** *(Round {t.get('round')}, `{t.get('mood_state')}`)*: {t.get('text')}")
            lines.append("")
        if rec.get("interventions"):
            lines.extend(["## Heavenly Principles Interventions"])
            for iv in rec["interventions"]:
                lines.append(f"- `{iv.get('action')}` ({iv.get('ts')}): {iv.get('edict_text') or iv.get('statement')}")
        accord = rec.get("accord")
        if isinstance(accord, dict):
            lines.extend(
                [
                    "",
                    "## Conclave Accord",
                    f"- **Summary:** {accord.get('summary')}",
                    f"- **Approved:** {'Yes' if accord.get('approved') else 'Pending'}",
                ]
            )
        return "\n".join(lines).strip() + "\n"

    def get_event_chronicle(
        self,
        *,
        limit: int = 100,
        kind: str | None = None,
        shade_id: str | None = None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        s_filter = self._hp.resolve_shade_alias(shade_id) if shade_id else None

        status = self._hp.get_status()
        for edict in status.get("edicts") or []:
            if s_filter and edict.get("shade_id") != s_filter:
                continue
            events.append(
                {
                    "id": edict.get("id"),
                    "ts": edict.get("ts"),
                    "kind": "edict",
                    "shade_id": edict.get("shade_id"),
                    "title": f"Edict: {edict.get('action')}",
                    "summary": edict.get("proclamation"),
                    "meta": edict,
                }
            )

        q = self.query_meetings(shade_id=s_filter, limit=100)
        for m in q["meetings"]:
            events.append(
                {
                    "id": m.get("id"),
                    "ts": m.get("ts_start"),
                    "kind": "meeting",
                    "shade_id": m.get("caller_id"),
                    "title": f"{m.get('mode', '').replace('_', ' ').title()}: {str(m.get('topic', ''))[:60]}",
                    "summary": f"{len(m.get('attendees') or [])} attendees • {len(m.get('transcript') or [])} turns • {m.get('status')}",
                    "meta": {"meeting_id": m.get("id"), "mode": m.get("mode"), "revision": m.get("revision")},
                }
            )
            for iv in m.get("interventions") or []:
                events.append(
                    {
                        "id": f"{m['id']}_iv_{iv.get('ts')}",
                        "ts": iv.get("ts"),
                        "kind": "intervention",
                        "shade_id": iv.get("target_shade_id"),
                        "title": f"Step In ({iv.get('action')}) in {m['id']}",
                        "summary": iv.get("edict_text") or iv.get("statement"),
                        "meta": {"meeting_id": m.get("id"), **iv},
                    }
                )

        if kind:
            events = [e for e in events if e.get("kind") == kind]
        events.sort(key=lambda e: str(e.get("ts") or ""), reverse=True)
        return events[: max(1, min(500, int(limit)))]


def register_shades_tools(
    registry: ToolRegistry,
    hp: HeavenlyPrinciples,
    conclave: ShadeConclaveManager,
    *,
    autonomy: Any = None,
    parliament: Any = None,
) -> None:
    """Register the Heavenly Principles / Shades governance, coordination, Parliament & audit tools on ToolRegistry."""
    if hasattr(hp, "attach_conclave"):
        hp.attach_conclave(conclave)
    if autonomy is not None and hasattr(hp, "attach_autonomy"):
        hp.attach_autonomy(autonomy)
    eff_parliament = parliament if parliament is not None else getattr(hp, "_parliament", None)
    if eff_parliament is None:
        from core.celestia_parliament import CelestiaParliamentEngine

        hp_path = getattr(hp, "_state_path", None)
        p_path = Path(hp_path).with_name("celestia_parliament.json") if hp_path is not None else None
        eff_parliament = CelestiaParliamentEngine(hp, state_path=p_path, event_bus=getattr(hp, "_event_bus", None))
    elif hasattr(hp, "attach_parliament"):
        hp.attach_parliament(eff_parliament)

    def _resolve_autonomy(ctx: ToolContext) -> Any:
        if autonomy is not None:
            return autonomy
        if ctx.state is not None:
            return getattr(ctx.state, "celestia_autonomy", None)
        return getattr(hp, "_autonomy_engine", None)

    async def _handle_shade_invoke(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        sid = str(args.get("shade_id") or "").strip()
        task = str(args.get("task") or "").strip()
        if not sid or not task:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "shade_id and task are required."}), summary="missing args")
        res = await hp.invoke_shade(sid, task, brain=ctx.brain, registry=ctx.registry or registry, tool_ctx=ctx)
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False, default=str), summary=f"{res.get('name', sid)} ({res.get('mood_state')})")

    async def _handle_decree(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "goal is required."}), summary="missing goal")
        raw_shades = args.get("shade_ids")
        if isinstance(raw_shades, list) and raw_shades:
            res = await hp.issue_targeted_decree(raw_shades, goal, brain=ctx.brain, registry=ctx.registry or registry, tool_ctx=ctx)
        else:
            res = await hp.issue_sovereign_decree(goal, brain=ctx.brain, registry=ctx.registry or registry, tool_ctx=ctx)
        return ToolResult(ok=True, output=json.dumps(res, ensure_ascii=False, default=str), summary=f"decree {res.get('decree_id')} ({len(res.get('stages') or [])} stages)")

    async def _handle_tribunal(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        sid = str(args.get("shade_id") or "").strip()
        reason = str(args.get("reason") or "")
        auth = args.get("authority")
        xfer = args.get("transfer_to")
        try:
            if action == "status":
                out = hp.get_status()
            elif action == "commend":
                out = hp.commend_shade(sid, reason=reason)
            elif action == "censure":
                out = hp.censure_shade(sid, reason=reason)
            elif action in ("strip", "transfer"):
                out = hp.strip_authority(sid, str(auth or ""), transfer_to=str(xfer) if xfer else None, reason=reason)
            elif action == "grant":
                out = hp.grant_authority(sid, str(auth or ""), reason=reason)
            elif action == "exile":
                out = hp.exile_shade(sid, reason=reason)
            elif action == "pardon":
                out = hp.pardon_shade(sid, reason=reason)
            elif action == "redemption_trial":
                out = await hp.run_redemption_trial(sid, custom_challenge=args.get("custom_challenge"), brain=ctx.brain)
            elif action == "reset_shade":
                out = hp.reset_shade(sid)
            elif action == "reset_throne":
                out = hp.reset_throne()
            else:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown tribunal action: {action}"}), summary="invalid action")
            return ToolResult(ok=True, output=json.dumps(out, ensure_ascii=False, default=str), summary=f"tribunal {action} {sid}")
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"tribunal error: {exc}")

    async def _handle_meeting(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        caller = str(args.get("caller_id") or "reason").strip()
        invitees = args.get("invitee_ids") or ["space", "time"]
        topic = str(args.get("topic") or "Architecture alignment").strip()
        supervised = bool(args.get("supervised", False))
        rounds = int(args.get("max_rounds") or 3)
        auto_app = bool(args.get("auto_approve", not supervised))
        try:
            mtg = await conclave.call_meeting(
                caller,
                invitees,
                topic,
                supervised=supervised,
                max_rounds=rounds,
                brain=ctx.brain,
                registry=ctx.registry or registry,
                tool_ctx=ctx,
                auto_approve=auto_app,
            )
            return ToolResult(ok=True, output=json.dumps(mtg, ensure_ascii=False, default=str), summary=f"meeting {mtg['id']} ({mtg['status']})")
        except ValueError as exc:
            return ToolResult(
                ok=False,
                denied=True,
                output=json.dumps({"ok": False, "error": str(exc)}),
                summary=f"meeting denied: {exc}",
            )

    async def _handle_consult(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        caller = str(args.get("caller_id") or "reason").strip()
        target = str(args.get("target_shade_id") or "").strip()
        question = str(args.get("question") or "").strip()
        depth = int(getattr(ctx, "_celestia_coord_depth", 0) or 0)
        res = await hp.consult_peer_shade(
            caller,
            target,
            question,
            context_note=str(args.get("context_note") or ""),
            brain=ctx.brain,
            registry=ctx.registry or registry,
            tool_ctx=ctx,
            coordination_depth=depth,
        )
        return ToolResult(
            ok=bool(res.get("ok")),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"consult {caller}->{target} ({'accepted' if res.get('accepted') else 'declined'})",
        )

    async def _handle_handoff(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        caller = str(args.get("caller_id") or "reason").strip()
        target = str(args.get("target_shade_id") or "").strip()
        task = str(args.get("task") or "").strip()
        depth = int(getattr(ctx, "_celestia_coord_depth", 0) or 0)
        res = await hp.handoff_to_peer_shade(
            caller,
            target,
            task,
            reason=str(args.get("reason") or ""),
            blackboard_id=str(args.get("blackboard_id") or ""),
            brain=ctx.brain,
            registry=ctx.registry or registry,
            tool_ctx=ctx,
            coordination_depth=depth,
        )
        return ToolResult(
            ok=bool(res.get("ok")),
            denied=bool(res.get("denied", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"handoff {caller}->{target} ({'accepted' if res.get('accepted') else 'declined'})",
        )

    async def _handle_blackboard(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        auto_eng = _resolve_autonomy(ctx)
        bb = getattr(auto_eng, "blackboard", None) if auto_eng is not None else None
        if bb is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "CelestiaBlackboard unavailable."}), summary="blackboard unavailable")
        action = str(args.get("action") or "list").strip().lower()
        author = str(args.get("author_id") or "heavenly_principles").strip()
        if action == "list":
            items = bb.list_items(
                status=(str(args["status"]) if args.get("status") else None),
                target_shade_id=(str(args["target_shade_id"]) if args.get("target_shade_id") else None),
                kind=(str(args["kind"]) if args.get("kind") else None),
                limit=int(args.get("limit") or 20),
            )
            return ToolResult(ok=True, output=json.dumps({"ok": True, "items": items}, ensure_ascii=False), summary=f"blackboard list ({len(items)})")
        if action == "post":
            item = bb.post(
                author,
                str(args.get("title") or "Untitled note"),
                str(args.get("body") or ""),
                kind=str(args.get("kind") or "finding"),
                target_shade_id=(str(args["target_shade_id"]) if args.get("target_shade_id") else None),
                priority=str(args.get("priority") or "normal"),
                workspace_path=str(ctx.active_workspace_path or ""),
            )
            return ToolResult(ok=True, output=json.dumps({"ok": True, "item": item}, ensure_ascii=False), summary=f"blackboard post {item['id']}")
        if action == "claim":
            item = bb.claim(str(args.get("item_id") or ""), author)
            if item is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Blackboard item not found."}), summary="not found")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "item": item}, ensure_ascii=False), summary=f"blackboard claim {item['id']}")
        if action == "resolve":
            item = bb.resolve(str(args.get("item_id") or ""), author, str(args.get("resolution") or args.get("body") or ""))
            if item is None:
                return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "Blackboard item not found."}), summary="not found")
            return ToolResult(ok=True, output=json.dumps({"ok": True, "item": item}, ensure_ascii=False), summary=f"blackboard resolve {item['id']}")
        return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown blackboard action: {action}"}), summary="invalid action")

    async def _handle_sovereign_audit(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        auto_eng = _resolve_autonomy(ctx)
        if auto_eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "CelestiaAutonomyEngine unavailable."}), summary="autonomy unavailable")
        rep = await auto_eng.run_sovereign_oversight_cycle(
            trigger=str(args.get("trigger") or "tool"),
            brain=ctx.brain,
            registry=ctx.registry or registry,
            workspace_path=str(ctx.active_workspace_path or ""),
        )
        return ToolResult(
            ok=bool(rep.get("ok", True)),
            output=json.dumps(rep, ensure_ascii=False, default=str),
            summary=f"oversight {rep.get('status')} (findings={rep.get('findings_count', 0)})",
        )

    async def _handle_audience(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        targets = args.get("target_shade_ids") or ["reason"]
        purpose = str(args.get("purpose") or "counsel")
        agenda = str(args.get("agenda") or "Sovereign review")
        mtg = await conclave.convene_sovereign_audience(targets, purpose=purpose, agenda=agenda, brain=ctx.brain)
        return ToolResult(ok=True, output=json.dumps(mtg, ensure_ascii=False, default=str), summary=f"audience {mtg['id']} ({purpose})")

    async def _handle_economy_ledger(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        st = hp.get_economy_status()
        return ToolResult(
            ok=True,
            output=json.dumps(st, ensure_ascii=False, default=str),
            summary=f"economy ledger (caps: {st['per_run_soft_cap_tokens']:,}/run, {st['daily_soft_cap_tokens']:,}/day)",
        )

    async def _handle_request_token_bypass(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        req_sid = str(args.get("requester_shade_id") or args.get("shade_id") or "reason").strip()
        reason = str(args.get("reason") or args.get("task") or "").strip()
        extra = int(args.get("requested_extra_tokens") or 180_000)
        is_ess = bool(args.get("is_essential", False))
        if not reason:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "reason is required to petition Gremory."}), summary="missing reason")
        res = await hp.request_token_bypass(
            req_sid,
            reason=reason,
            requested_extra_tokens=extra,
            is_essential=is_ess,
            brain=ctx.brain,
        )
        return ToolResult(
            ok=bool(res.get("ok", True)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"gremory bypass {res.get('decision')} (+{res.get('dispensation', {}).get('extra_run_tokens', 0) if res.get('dispensation') else 0} tok)",
        )

    async def _handle_judge_token_bypass(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        act = str(args.get("action") or "judge").strip().lower()
        if act == "configure_caps":
            st = hp.configure_soft_caps(
                per_run_soft_cap_tokens=int(args["per_run_soft_cap_tokens"]) if args.get("per_run_soft_cap_tokens") is not None else None,
                daily_soft_cap_tokens=int(args["daily_soft_cap_tokens"]) if args.get("daily_soft_cap_tokens") is not None else None,
            )
            return ToolResult(ok=True, output=json.dumps(st, ensure_ascii=False, default=str), summary="updated soft caps")
        target = str(args.get("shade_id") or args.get("requester_shade_id") or "").strip()
        if not target:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "shade_id is required."}), summary="missing shade_id")
        forced_decision = str(args.get("decision") or "").strip().lower()
        rationale = str(args.get("rationale") or args.get("reason") or "Judged directly by Gremory.").strip()
        extra = int(args.get("extra_tokens") or 180_000)
        is_ess = bool(args.get("is_essential", False))
        runner_fn = (lambda _s, _r: {"decision": forced_decision, "rationale": rationale}) if forced_decision in ("approve", "trim_lean", "deny") else None
        res = await hp.request_token_bypass(
            target,
            reason=rationale,
            requested_extra_tokens=extra,
            is_essential=is_ess,
            brain=ctx.brain,
            runner=runner_fn,
        )
        return ToolResult(
            ok=bool(res.get("ok", True)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"judged {target}: {res.get('decision')}",
        )

    async def _handle_issue_token_advisory(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        target = str(args.get("target_shade_id") or args.get("shade_id") or "").strip()
        advice = str(args.get("advice") or args.get("reason") or "").strip()
        sev = str(args.get("severity") or "advisory").strip()
        res = hp.issue_token_advisory(target, reason=advice, severity=sev)
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, default=str),
            summary=f"token advisory -> {target}" if res.get("ok") else "advisory failed",
        )

    registry.register(
        ToolSpec(
            name="shade_invoke",
            description="Invoke one of the Six Shades (Logos/reason, Asmoday/space, Istaroth/time, Naberius/life, Ronova/death, Gremory/economy) under its active authorities.",
            parameters={
                "type": "object",
                "properties": {
                    "shade_id": {"type": "string", "description": "logos|asmoday|istaroth|naberius|ronova|gremory or reason|space|time|life|death|economy"},
                    "task": {"type": "string", "description": "Task to execute"},
                },
                "required": ["shade_id", "task"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_shade_invoke,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="sovereign_decree",
            description="Issue a 5-Shade Sovereign Decree (or targeted multi-Shade pipeline) under The Heavenly Principles.",
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Objective for the Shades"},
                    "shade_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of Shades in execution order"},
                },
                "required": ["goal"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_decree,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="heavenly_tribunal",
            description="Inspect or govern the Six Shades (status, commend, censure, strip, transfer, grant, exile, pardon, redemption_trial, reset_shade, reset_throne).",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "shade_id": {"type": "string"},
                    "authority": {"type": "string"},
                    "transfer_to": {"type": "string"},
                    "reason": {"type": "string"},
                    "custom_challenge": {"type": "string"},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_tribunal,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="shade_meeting",
            description="Call a private (unsupervised) or supervised Inter-Shade Conclave with RSVP accept/reject dynamics.",
            parameters={
                "type": "object",
                "properties": {
                    "caller_id": {"type": "string"},
                    "invitee_ids": {"type": "array", "items": {"type": "string"}},
                    "topic": {"type": "string"},
                    "supervised": {"type": "boolean"},
                    "max_rounds": {"type": "integer"},
                },
                "required": ["caller_id", "invitee_ids", "topic"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_meeting,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="sovereign_audience",
            description="Summon 1-5 Shades (including exiled Shades) to a compulsory Heavenly Principles Sovereign Audience.",
            parameters={
                "type": "object",
                "properties": {
                    "target_shade_ids": {"type": "array", "items": {"type": "string"}},
                    "purpose": {"type": "string"},
                    "agenda": {"type": "string"},
                },
                "required": ["target_shade_ids", "agenda"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_audience,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="shade_consult",
            description="Directly consult a sibling Shade for domain advice without convening a full Conclave.",
            parameters={
                "type": "object",
                "properties": {
                    "caller_id": {"type": "string"},
                    "target_shade_id": {"type": "string"},
                    "question": {"type": "string"},
                    "context_note": {"type": "string"},
                },
                "required": ["target_shade_id", "question"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_consult,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="shade_handoff",
            description="Hand off a concrete domain task to a sibling Shade and track it on the Celestia Blackboard.",
            parameters={
                "type": "object",
                "properties": {
                    "caller_id": {"type": "string"},
                    "target_shade_id": {"type": "string"},
                    "task": {"type": "string"},
                    "reason": {"type": "string"},
                    "blackboard_id": {"type": "string"},
                },
                "required": ["target_shade_id", "task"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_handoff,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="celestia_blackboard",
            description="Read, post, claim, or resolve shared coordination items on the Celestia Blackboard.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "post", "claim", "resolve"]},
                    "author_id": {"type": "string"},
                    "item_id": {"type": "string"},
                    "kind": {"type": "string"},
                    "target_shade_id": {"type": "string"},
                    "priority": {"type": "string"},
                    "status": {"type": "string"},
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "resolution": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_blackboard,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="sovereign_audit",
            description="Trigger The Heavenly Principles oversight monitoring cycle to detect Shade authority misuse/damage and dispatch peer remediation.",
            parameters={
                "type": "object",
                "properties": {
                    "trigger": {"type": "string"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_sovereign_audit,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="economy_ledger",
            description="Inspect Celestia's Soft-Cap Token Economy overseen by Gremory (@gremory): per-Shade daily token usage, soft caps (120K/run, 600K/day), active dispensations, and thrift advisories.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_economy_ledger,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="request_token_bypass",
            description="Petition Gremory (Shade of Economy) for approval to bypass your soft token cap when essential or high-value work requires extra tokens.",
            parameters={
                "type": "object",
                "properties": {
                    "requester_shade_id": {"type": "string", "description": "Shade requesting the bypass (auto-filled when called by a Shade)"},
                    "reason": {"type": "string", "description": "Concrete justification for exceeding the soft token cap"},
                    "requested_extra_tokens": {"type": "integer", "description": "Additional token allowance requested (default 180000)"},
                    "is_essential": {"type": "boolean", "description": "True if blocking this work would halt an essential feature or critical repair"},
                },
                "required": ["reason"],
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_request_token_bypass,
            mutating=False,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="judge_token_bypass",
            description="Gremory's authority tool to approve, trim_lean, or deny a Shade's soft-cap bypass petition, or tune Celestia's soft-cap thresholds.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["judge", "configure_caps"]},
                    "shade_id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["approve", "trim_lean", "deny"]},
                    "extra_tokens": {"type": "integer"},
                    "is_essential": {"type": "boolean"},
                    "rationale": {"type": "string"},
                    "per_run_soft_cap_tokens": {"type": "integer"},
                    "daily_soft_cap_tokens": {"type": "integer"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_judge_token_bypass,
            mutating=True,
            source="heavenly_principles",
        )
    )
    registry.register(
        ToolSpec(
            name="issue_token_advisory",
            description="Gremory's authority tool to advise a sibling Shade when they are spending too many tokens and recommend leaner patterns.",
            parameters={
                "type": "object",
                "properties": {
                    "target_shade_id": {"type": "string"},
                    "advice": {"type": "string"},
                    "severity": {"type": "string", "enum": ["advisory", "approaching_soft_cap", "soft_cap_exceeded"]},
                },
                "required": ["target_shade_id"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_issue_token_advisory,
            mutating=True,
            source="heavenly_principles",
        )
    )
    if eff_parliament is not None and registry.get("parliament_ledger") is None:
        from core.celestia_parliament import register_parliament_tools

        register_parliament_tools(registry, eff_parliament)
