from __future__ import annotations

import ast
import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Final, TYPE_CHECKING
import uuid

from core.bus import Event, Priority
from core.celestia_reflexes import ReflexEngine, TokenBudgetManager
from core.tools.policy import normalize_trust_mode
from core.tools.registry import ToolContext

if TYPE_CHECKING:
    from core.shade_conclave import ShadeConclaveManager
    from core.shades import HeavenlyPrinciples

logger = logging.getLogger("desktop_friend.celestia_autonomy")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_DIR = PROJECT_ROOT / "data"

SHADE_IDS: Final[tuple[str, ...]] = ("reason", "space", "time", "life", "death", "economy")
AUTONOMOUS_SOURCES: Final[frozenset[str]] = frozenset(
    {"autonomous_pulse", "private_accord", "peer_handoff", "remediation"}
)
VALID_BB_KINDS: Final[tuple[str, ...]] = (
    "finding",
    "handoff",
    "directive",
    "warning",
    "remediation",
)
VALID_BB_PRIORITIES: Final[tuple[str, ...]] = ("low", "normal", "high", "critical")
_PRIO_RANK: Final[dict[str, int]] = {"low": 0, "normal": 1, "high": 2, "critical": 3}

MAX_BLACKBOARD_ITEMS: Final[int] = 120
MAX_AUDIT_ENTRIES: Final[int] = 300
MAX_OVERSIGHT_REPORTS: Final[int] = 50
CHECKPOINT_DEBOUNCE_S: Final[float] = 60.0
EVENT_WAKE_DEBOUNCE_S: Final[float] = 10.0
MEDIATION_COOLDOWN_S: Final[float] = 3600.0
VALID_TEMPO_MODES: Final[tuple[str, ...]] = ("standard", "turbo")
TURBO_DEFEAT_COOLDOWN_S: Final[float] = 360.0
TURBO_ENACTED_EFFECT_COOLDOWN_S: Final[float] = 360.0
TURBO_POLITICAL_PULSE_COOLDOWN_S: Final[float] = 180.0
TURBO_SOVEREIGN_STATECRAFT_COOLDOWN_S: Final[float] = 180.0
TURBO_AUTO_REDEMPTION_COOLDOWN_S: Final[float] = 360.0
TURBO_MEDIATION_COOLDOWN_S: Final[float] = 600.0
DEFAULT_POLITICAL_CONCLAVE_COOLDOWN_S: Final[float] = 1200.0
DEFAULT_DISCOVERY_COOLDOWN_S: Final[float] = 1800.0
DEFAULT_SPYMASTER_ALERT_COOLDOWN_S: Final[float] = 1200.0
DEFAULT_SELF_RAG_COOLDOWN_S: Final[float] = 3600.0
ROYAL_MERGE_MAX_FILES: Final[int] = 6
ROYAL_MERGE_MAX_ADDED_LINES: Final[int] = 350
ROYAL_MERGE_FORBIDDEN_PREFIXES: Final[tuple[str, ...]] = (
    "web/src/",
    "ui/",
    "launcher.py",
    "core/catastrophic_fuse.py",
    "catastrophic_fuse.py",
    ".env",
)
ARENA_ROTATION_TARGETS: Final[tuple[str, ...]] = (
    "core/brain.py",
    "core/token_optimizer.py",
    "core/steward.py",
    "core/shades.py",
    "core/foresight.py",
)
_POLITICAL_SIGNAL_KINDS: Final[frozenset[str]] = frozenset(
    {
        "spymaster_oligarch_alert",
        "spymaster_conspiracy_intercept",
        "treasury_war_chest_call",
        "soft_cap_exceeded",
        "soft_cap_approaching",
        "political_throne_appeal",
        "political_lobby_conclave",
        "political_floor_challenge",
        "veto_override_opportunity",
        "rebellion_coalition",
    }
)
_SOFT_CAP_ADVISORY_PREFIX: Final[str] = "Token Soft-Cap Advisory ->"

PARLIAMENT_BILL_STAGES: Final[tuple[str, ...]] = ("draft", "committee", "floor", "enacted")
PARLIAMENT_AMENDMENT_FACTIONS: Final[tuple[str, ...]] = ("loyalist", "swing", "opposition", "advisory")
PARLIAMENT_AMENDMENT_STANCES: Final[tuple[str, ...]] = ("compromise", "strengthen", "soften")
_BILL_ENACTED_STATUSES: Final[frozenset[str]] = frozenset(
    {"enacted", "enacted_by_override", "enacted_over_figurehead"}
)
_BILL_REOPENABLE_STATUSES: Final[frozenset[str]] = frozenset(
    {"vetoed_by_throne", "veto_sustained", "rejected_by_parliament"}
)
_STAGE_LABELS: Final[dict[str, str]] = {
    "draft": "Draft",
    "committee": "Committee",
    "floor": "Floor",
    "enacted": "Enacted",
}


def _classify_parliament_factions(
    shades_snap: Mapping[str, Mapping[str, Any]],
    advisory_shades: Sequence[str] = ("economy",),
) -> dict[str, str]:
    adv_set = {str(s).strip().lower() for s in advisory_shades}
    out: dict[str, str] = {}
    for sid in SHADE_IDS:
        info = shades_snap.get(sid) or {}
        status = str(info.get("status") or "active")
        loyalty = int(info.get("loyalty", 80) if info.get("loyalty") is not None else 80)
        resentment = int(info.get("resentment", 0) if info.get("resentment") is not None else 0)
        if sid in adv_set:
            out[sid] = "advisory"
        elif status in ("censured", "stripped", "exiled") or resentment >= 50 or loyalty <= 45 or (loyalty - resentment) <= 10:
            out[sid] = "opposition"
        elif loyalty >= 80 and resentment <= 20:
            out[sid] = "loyalist"
        else:
            out[sid] = "swing"
    return out


def _derive_bill_stage(bill: Mapping[str, Any]) -> str:
    status = str(bill.get("status") or "").strip().lower()
    if status in _BILL_ENACTED_STATUSES:
        return "enacted"
    if status == "awaiting_throne_stamp":
        return "floor"
    explicit = str(bill.get("stage") or "").strip().lower()
    if explicit in ("draft", "committee", "floor"):
        return explicit
    if status in _BILL_REOPENABLE_STATUSES:
        return "floor"
    votes = bill.get("votes") if isinstance(bill.get("votes"), Mapping) else {}
    adv_set = {str(s).strip().lower() for s in (bill.get("advisory_shades") or ("economy",))}
    counted_votes = sum(1 for vid in votes if str(vid).strip().lower() not in adv_set)
    if bill.get("amendments") or counted_votes > 1:
        return "committee"
    return "draft"


def _compute_amendment_vote_bias(
    amendments: Sequence[Mapping[str, Any]],
    factions_by_shade: Mapping[str, str],
) -> dict[str, int]:
    acc: dict[str, int] = {sid: 0 for sid in SHADE_IDS}
    for amd in amendments:
        fac = str(amd.get("faction") or "").strip().lower()
        stance = str(amd.get("stance") or "compromise").strip().lower()
        if fac not in PARLIAMENT_AMENDMENT_FACTIONS:
            continue
        for sid in SHADE_IDS:
            sf = factions_by_shade.get(sid, "swing")
            delta = 0
            if stance == "compromise":
                if fac == "advisory":
                    delta = 14 if sf == "advisory" else (10 if sf in ("loyalist", "swing") else 0)
                elif sf == fac:
                    delta = 16 if fac == "swing" else 14
                elif sf == "swing":
                    delta = 12
            elif stance == "strengthen":
                if fac == "advisory":
                    delta = 12 if sf == "loyalist" else (-10 if sf == "opposition" else 0)
                elif sf == fac:
                    delta = 18
                elif (fac == "loyalist" and sf == "opposition") or (fac == "opposition" and sf == "loyalist"):
                    delta = -12
            elif stance == "soften":
                if sf == "loyalist":
                    delta = 14
                elif sf == "swing":
                    delta = 12
                elif sf == fac:
                    delta = 12 if fac == "opposition" else 10
                elif sf == "opposition":
                    delta = -8
            acc[sid] += delta
    return {sid: max(-45, min(45, val)) for sid, val in acc.items()}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _emit_bus(bus: Any, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
    if bus is None:
        return
    ev = Event(topic=topic, payload=payload, source="celestia_autonomy", priority=priority)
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


def _parse_json_obj(raw: str) -> dict[str, Any] | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        from core.brain import _parse_json_object

        parsed = _parse_json_object(txt)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", txt)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        return dict(parsed) if isinstance(parsed, Mapping) else None
    except json.JSONDecodeError:
        return None


_DIAG_EXIT_RE: Final[re.Pattern[str]] = re.compile(r'"exit_code"\s*:\s*-?\d+')
_DIAG_TIMEOUT_RE: Final[re.Pattern[str]] = re.compile(r'"timed_out"\s*:\s*true')


def _is_diagnostic_exit(entry: Mapping[str, Any]) -> bool:
    """R6 (amended bb_6a3427d7): a command that RAN and returned non-zero, was cut by its own timeout, or a peer RSVP decline on shade_handoff/shade_consult is a diagnostic/coordination outcome — never caller damage."""
    err = str(entry.get("error") or "")
    if not err:
        return False
    if str(entry.get("tool_name") or "") in ("shade_handoff", "shade_consult") and '"accepted": false' in err.lower():
        return True
    if _DIAG_TIMEOUT_RE.search(err):
        return True
    return bool(_DIAG_EXIT_RE.search(err))


def _parse_iso_epoch(ts: str) -> float:
    raw = str(ts or "").strip()
    if not raw:
        return 0.0
    try:
        norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _resolve_shade_token(token: str | None) -> str | None:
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


class CelestiaBlackboard:
    """Shared persistent coordination blackboard for inter-Shade findings, handoffs, directives, warnings & remediations."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        event_bus: Any = None,
        max_items: int = MAX_BLACKBOARD_ITEMS,
    ) -> None:
        self._path = Path(path) if path is not None else (DEFAULT_STATE_DIR / "celestia_blackboard.json")
        self._event_bus = event_bus
        self._max_items = max(20, int(max_items))
        self._lock = threading.RLock()
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, Mapping) else raw
            if isinstance(items, list):
                self._items = [dict(i) for i in items if isinstance(i, Mapping)][-self._max_items :]
                self._compact_duplicate_advisories_locked()
        except Exception:
            logger.warning("Failed loading Celestia blackboard from %s", self._path, exc_info=True)

    @staticmethod
    def _advisory_dedupe_key(item: Mapping[str, Any]) -> str | None:
        explicit = str(item.get("dedupe_key") or "").strip()
        if explicit:
            return explicit
        author = str(item.get("author_id") or "").strip().lower()
        title = str(item.get("title") or "").strip()
        if author == "economy" and title.startswith(_SOFT_CAP_ADVISORY_PREFIX):
            tgt = str(item.get("target_shade_id") or "").strip().lower()
            if not tgt:
                m = re.match(r"^Token Soft-Cap Advisory\s*->\s*([A-Za-z_]+)", title)
                tgt = m.group(1).lower() if m else title[:60].lower()
            return f"soft_cap_advisory:{tgt}"
        return None

    def _compact_duplicate_advisories_locked(self) -> int:
        """Merge duplicate open/claimed advisories sharing a dedupe key, keeping the newest entry per key."""
        latest_idx: dict[str, int] = {}
        counts: dict[str, int] = {}
        for idx, it in enumerate(self._items):
            if str(it.get("status") or "open") not in ("open", "claimed"):
                continue
            dk = self._advisory_dedupe_key(it)
            if not dk:
                continue
            latest_idx[dk] = idx
            counts[dk] = counts.get(dk, 0) + max(1, int(it.get("occurrences") or 1))
        if not latest_idx:
            return 0
        compacted: list[dict[str, Any]] = []
        removed = 0
        for idx, it in enumerate(self._items):
            if str(it.get("status") or "open") in ("open", "claimed"):
                dk = self._advisory_dedupe_key(it)
                if dk:
                    if latest_idx[dk] != idx:
                        removed += 1
                        continue
                    it["dedupe_key"] = dk
                    it["occurrences"] = counts[dk]
            compacted.append(it)
        if removed > 0:
            self._items = compacted
            self._persist_locked()
        return removed

    def _persist_locked(self) -> None:
        try:
            _write_json_atomic(self._path, {"items": self._items[-self._max_items :]})
        except Exception:
            logger.debug("Failed persisting Celestia blackboard to %s", self._path, exc_info=True)

    def post(
        self,
        author_id: str,
        title: str,
        body: str,
        *,
        kind: str = "finding",
        target_shade_id: str | None = None,
        priority: str = "normal",
        workspace_path: str = "",
        checkpoint_id: str | None = None,
        related_meeting_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        clean_kind = str(kind or "finding").strip().lower()
        if clean_kind not in VALID_BB_KINDS:
            clean_kind = "finding"
        clean_prio = str(priority or "normal").strip().lower()
        if clean_prio not in VALID_BB_PRIORITIES:
            clean_prio = "normal"
        raw_auth = str(author_id or "heavenly_principles").strip().lower()
        eff_author = "heavenly_principles" if raw_auth in ("heavenly_principles", "hp", "throne", "sovereign") else (_resolve_shade_token(raw_auth) or raw_auth)
        eff_target = _resolve_shade_token(target_shade_id) if target_shade_id else None
        clean_title = " ".join(str(title or "").split()).strip()[:160] or "Untitled note"
        clean_body = str(body or "").strip()[:1200]
        probe = {
            "author_id": eff_author,
            "target_shade_id": eff_target,
            "title": clean_title,
            "dedupe_key": str(dedupe_key or "").strip(),
        }
        eff_dedupe = self._advisory_dedupe_key(probe)

        if eff_dedupe:
            with self._lock:
                for idx in range(len(self._items) - 1, -1, -1):
                    existing = self._items[idx]
                    if str(existing.get("status") or "open") not in ("open", "claimed"):
                        continue
                    if self._advisory_dedupe_key(existing) == eff_dedupe:
                        existing["ts"] = _now_iso()
                        existing["title"] = clean_title
                        existing["body"] = clean_body
                        existing["priority"] = clean_prio
                        existing["dedupe_key"] = eff_dedupe
                        existing["occurrences"] = max(1, int(existing.get("occurrences") or 1)) + 1
                        if workspace_path:
                            existing["workspace_path"] = str(workspace_path).strip()
                        if checkpoint_id:
                            existing["checkpoint_id"] = str(checkpoint_id).strip()
                        if related_meeting_id:
                            existing["related_meeting_id"] = str(related_meeting_id).strip()
                        updated = self._items.pop(idx)
                        self._items.append(updated)
                        self._persist_locked()
                        snap = dict(updated)
                        _emit_bus(self._event_bus, "celestia.blackboard.updated", {"action": "update", "item": snap})
                        return snap

        item: dict[str, Any] = {
            "id": f"bb_{uuid.uuid4().hex[:8]}",
            "ts": _now_iso(),
            "kind": clean_kind,
            "author_id": eff_author,
            "target_shade_id": eff_target,
            "title": clean_title,
            "body": clean_body,
            "priority": clean_prio,
            "status": "open",
            "claimed_by": None,
            "resolution": "",
            "workspace_path": str(workspace_path or "").strip(),
            "checkpoint_id": str(checkpoint_id).strip() if checkpoint_id else None,
            "related_meeting_id": str(related_meeting_id).strip() if related_meeting_id else None,
        }
        if eff_dedupe:
            item["dedupe_key"] = eff_dedupe
            item["occurrences"] = 1
        with self._lock:
            self._items.append(item)
            if len(self._items) > self._max_items:
                self._items = self._items[-self._max_items :]
            self._persist_locked()
            snap = dict(item)
        _emit_bus(self._event_bus, "celestia.blackboard.updated", {"action": "post", "item": snap})
        return snap

    def list_items(
        self,
        *,
        status: str | None = None,
        target_shade_id: str | None = None,
        kind: str | None = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        t_filter = _resolve_shade_token(target_shade_id) if target_shade_id else None
        s_filter = str(status or "").strip().lower() or None
        k_filter = str(kind or "").strip().lower() or None
        with self._lock:
            rows = [dict(i) for i in reversed(self._items)]
        out: list[dict[str, Any]] = []
        for r in rows:
            if s_filter and str(r.get("status") or "").lower() != s_filter:
                continue
            if t_filter and r.get("target_shade_id") != t_filter:
                continue
            if k_filter and str(r.get("kind") or "").lower() != k_filter:
                continue
            out.append(r)
            if len(out) >= max(1, min(200, int(limit or 40))):
                break
        return out

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        iid = str(item_id or "").strip()
        with self._lock:
            for it in reversed(self._items):
                if it.get("id") == iid:
                    return dict(it)
        return None

    def claim(self, item_id: str, shade_id: str) -> dict[str, Any] | None:
        iid = str(item_id or "").strip()
        actor = _resolve_shade_token(shade_id) or str(shade_id or "").strip().lower()
        snap: dict[str, Any] | None = None
        with self._lock:
            for it in self._items:
                if it.get("id") == iid:
                    it["status"] = "claimed"
                    it["claimed_by"] = actor
                    self._persist_locked()
                    snap = dict(it)
                    break
        if snap is not None:
            _emit_bus(self._event_bus, "celestia.blackboard.updated", {"action": "claim", "item": snap})
        return snap

    def assign(self, item_id: str, shade_id: str) -> dict[str, Any] | None:
        iid = str(item_id or "").strip()
        actor = _resolve_shade_token(shade_id) or str(shade_id or "").strip().lower()
        snap: dict[str, Any] | None = None
        with self._lock:
            for it in self._items:
                if it.get("id") == iid:
                    it["status"] = "claimed"
                    it["claimed_by"] = actor
                    if not it.get("target_shade_id"):
                        it["target_shade_id"] = actor
                    self._persist_locked()
                    snap = dict(it)
                    break
        if snap is not None:
            _emit_bus(self._event_bus, "celestia.blackboard.updated", {"action": "claim", "item": snap})
        return snap

    def resolve(self, item_id: str, shade_id: str, resolution: str = "") -> dict[str, Any] | None:
        iid = str(item_id or "").strip()
        actor = (
            "heavenly_principles"
            if str(shade_id or "").strip().lower() in ("heavenly_principles", "hp", "throne", "sovereign")
            else (_resolve_shade_token(shade_id) or str(shade_id or "").strip().lower())
        )
        snap: dict[str, Any] | None = None
        with self._lock:
            for it in self._items:
                if it.get("id") == iid:
                    it["status"] = "resolved"
                    it["claimed_by"] = actor
                    it["resolution"] = str(resolution or "").strip()[:600]
                    self._persist_locked()
                    snap = dict(it)
                    break
        if snap is not None:
            _emit_bus(self._event_bus, "celestia.blackboard.updated", {"action": "resolve", "item": snap})
        return snap

    def count_open(self) -> int:
        with self._lock:
            return sum(1 for i in self._items if i.get("status") in ("open", "claimed"))

    def format_context_for_entity(self, entity_id: str, *, max_items: int = 5) -> str:
        raw = str(entity_id or "").strip().lower()
        is_hp = raw in ("heavenly_principles", "hp", "throne", "sovereign")
        canon = "heavenly_principles" if is_hp else (_resolve_shade_token(raw) or raw)
        with self._lock:
            active = [dict(i) for i in reversed(self._items) if i.get("status") in ("open", "claimed")]
        if not active:
            return ""
        relevant: list[dict[str, Any]] = []
        for it in active:
            if is_hp:
                relevant.append(it)
            elif (
                it.get("target_shade_id") == canon
                or it.get("author_id") == "heavenly_principles"
                or it.get("priority") in ("high", "critical")
                or it.get("target_shade_id") is None
            ):
                relevant.append(it)
        relevant.sort(
            key=lambda x: (
                1 if x.get("target_shade_id") == canon else 0,
                _PRIO_RANK.get(str(x.get("priority") or "normal"), 1),
                str(x.get("ts") or ""),
            ),
            reverse=True,
        )
        lines: list[str] = []
        for it in relevant[: max(1, int(max_items))]:
            tgt = f" -> {it['target_shade_id']}" if it.get("target_shade_id") else ""
            cp = f" [cp:{it['checkpoint_id']}]" if it.get("checkpoint_id") else ""
            title = str(it.get("title") or "")[:72]
            lines.append(f"- [{it['id']}] ({it['priority']}/{it['kind']}{tgt}) {title}{cp}")
        block = "\n".join(lines)
        if len(block) > 580:
            block = block[:577].rstrip() + "..."
        return block


class ShadeAuditLedger:
    """Append-only Shade Tool Action Audit Ledger & Sovereign Oversight Report Store."""

    def __init__(
        self,
        audit_path: Path | str | None = None,
        oversight_path: Path | str | None = None,
        *,
        max_entries: int = MAX_AUDIT_ENTRIES,
        max_reports: int = MAX_OVERSIGHT_REPORTS,
    ) -> None:
        self._audit_path = Path(audit_path) if audit_path is not None else (DEFAULT_STATE_DIR / "celestia_audit.jsonl")
        self._oversight_path = Path(oversight_path) if oversight_path is not None else (DEFAULT_STATE_DIR / "celestia_oversight.json")
        self._max_entries = max(50, int(max_entries))
        self._max_reports = max(10, int(max_reports))
        self._lock = threading.RLock()
        self._entries: list[dict[str, Any]] = []
        self._reports: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if self._audit_path.is_file():
            by_id: dict[str, dict[str, Any]] = {}
            order: list[str] = []
            try:
                for line in self._audit_path.read_text(encoding="utf-8").splitlines():
                    raw_line = line.strip()
                    if not raw_line:
                        continue
                    try:
                        rec = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    aid = str(rec.get("id") or "").strip()
                    if not aid:
                        continue
                    if aid not in by_id:
                        order.append(aid)
                    by_id[aid] = dict(rec)
                self._entries = [by_id[aid] for aid in order[-self._max_entries :]]
            except Exception:
                logger.warning("Failed loading ShadeAuditLedger from %s", self._audit_path, exc_info=True)

        if self._oversight_path.is_file():
            try:
                raw_rep = json.loads(self._oversight_path.read_text(encoding="utf-8"))
                reps = raw_rep.get("reports") if isinstance(raw_rep, Mapping) else raw_rep
                if isinstance(reps, list):
                    self._reports = [dict(r) for r in reps if isinstance(r, Mapping)][-self._max_reports :]
            except Exception:
                logger.warning("Failed loading oversight reports from %s", self._oversight_path, exc_info=True)

    def _append_jsonl_locked(self, entry: dict[str, Any]) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("Failed appending audit entry %s", entry.get("id"), exc_info=True)

    def record_action(
        self,
        *,
        shade_id: str,
        tool_name: str,
        authorities: Sequence[str] = (),
        mutating: bool = False,
        ok: bool = True,
        denied: bool = False,
        error: str = "",
        args_preview: str = "",
        summary: str = "",
        source: str = "interactive",
        workspace_path: str = "",
        checkpoint_id: str | None = None,
        meeting_id: str | None = None,
        modified_paths: Sequence[str] = (),
    ) -> dict[str, Any]:
        canon = _resolve_shade_token(shade_id) or str(shade_id or "").strip().lower()
        entry: dict[str, Any] = {
            "id": f"aud_{uuid.uuid4().hex[:8]}",
            "ts": _now_iso(),
            "shade_id": canon,
            "source": str(source or "interactive").strip(),
            "tool_name": str(tool_name or "").strip(),
            "authorities": [str(a) for a in authorities],
            "mutating": bool(mutating),
            "ok": bool(ok),
            "denied": bool(denied),
            "error": str(error or "").strip()[:300],
            "args_preview": str(args_preview or "").strip()[:240],
            "summary": str(summary or "").strip()[:240],
            "workspace_path": str(workspace_path or "").strip(),
            "checkpoint_id": str(checkpoint_id).strip() if checkpoint_id else None,
            "meeting_id": str(meeting_id).strip() if meeting_id else None,
            "modified_paths": [str(p) for p in modified_paths if str(p).strip()][:12],
            "audited": False,
            "audit_id": None,
            "verdict": None,
        }
        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
            self._append_jsonl_locked(entry)
            return dict(entry)

    def list_entries(
        self,
        *,
        shade_id: str | None = None,
        unaudited_only: bool = False,
        flagged_only: bool = False,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        s_filter = _resolve_shade_token(shade_id) if shade_id else None
        with self._lock:
            rows = [dict(e) for e in reversed(self._entries)]
        out: list[dict[str, Any]] = []
        for r in rows:
            if s_filter and r.get("shade_id") != s_filter:
                continue
            if unaudited_only and bool(r.get("audited")):
                continue
            if flagged_only and r.get("verdict") not in ("minor_misuse", "confirmed_damage"):
                continue
            out.append(r)
            if len(out) >= max(1, min(300, int(limit or 60))):
                break
        return out

    def count_unaudited(self) -> int:
        with self._lock:
            return sum(1 for e in self._entries if not e.get("audited"))

    def mark_audited(
        self,
        entry_ids: Sequence[str],
        *,
        audit_id: str,
        verdicts_by_id: Mapping[str, str] | None = None,
        default_verdict: str = "clean",
    ) -> None:
        id_set = {str(eid).strip() for eid in entry_ids if str(eid).strip()}
        if not id_set:
            return
        with self._lock:
            updated: list[dict[str, Any]] = []
            for e in self._entries:
                eid = str(e.get("id") or "")
                if eid in id_set:
                    e["audited"] = True
                    e["audit_id"] = str(audit_id)
                    e["verdict"] = str((verdicts_by_id or {}).get(eid) or default_verdict)
                    updated.append(dict(e))
            for u in updated:
                self._append_jsonl_locked(u)

    def record_oversight_report(self, report: Mapping[str, Any]) -> dict[str, Any]:
        rec = dict(report)
        with self._lock:
            self._reports.append(rec)
            if len(self._reports) > self._max_reports:
                self._reports = self._reports[-self._max_reports :]
            try:
                _write_json_atomic(self._oversight_path, {"reports": self._reports})
            except Exception:
                logger.debug("Failed persisting oversight reports to %s", self._oversight_path, exc_info=True)
            return dict(rec)

    def list_oversight_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in reversed(self._reports[-max(1, min(50, int(limit or 20))) :])]


class CelestiaAutonomyEngine:
    """Autonomous Pantheon daemon coordinating Shade Initiatives, Private Conclaves & Heavenly Principles Oversight."""

    def __init__(
        self,
        hp: HeavenlyPrinciples,
        conclave: ShadeConclaveManager,
        state_dir: Path | str = DEFAULT_STATE_DIR,
        *,
        brain: Any = None,
        tool_registry: Any = None,
        bus: Any = None,
        state: Any = None,
        checkpoint_manager: Any = None,
        immune_system: Any = None,
        sentinel: Any = None,
        compute_governor: Any = None,
        foresight_engine: Any = None,
        experience_engine: Any = None,
        recall_engine: Any = None,
        ouroboros_engine: Any = None,
        memory: Any = None,
        rsi_orchestrator: Any = None,
        rsi_deployer: Any = None,
        project_orchestrator: Any = None,
        skill_manager: Any = None,
        subagent_manager: Any = None,
        automation_engine: Any = None,
        workspace_manager: Any = None,
        indexer: Any = None,
        simulation_arena: Any = None,
        telemetry_engine: Any = None,
        steward_engine: Any = None,
        user_twin: Any = None,
        token_budget_manager: Any = None,
        token_optimizer: Any = None,
        reflex_engine: Any = None,
        repo_root: Path | str | None = None,
        enabled: bool = True,
        oversight_cadence_s: float = 420.0,
        shade_pulse_cadence_s: float = 720.0,
        conclave_cadence_s: float = 720.0,
        auto_approve_accords: bool = True,
        auto_remediate: bool = True,
        auto_merge_verified_rsi: bool = True,
        auto_redemption_cooldown_s: float = 1800.0,
        political_pulse_cooldown_s: float = 1800.0,
        political_conclave_cooldown_s: float = DEFAULT_POLITICAL_CONCLAVE_COOLDOWN_S,
        discovery_cooldown_s: float = DEFAULT_DISCOVERY_COOLDOWN_S,
        spymaster_alert_cooldown_s: float = DEFAULT_SPYMASTER_ALERT_COOLDOWN_S,
        sovereign_statecraft_cooldown_s: float = 1200.0,
        tempo_mode: str = "standard",
        shade_pulse_timeout_s: float = 180.0,
        conclave_tick_timeout_s: float = 240.0,
    ) -> None:
        self._hp = hp
        self._conclave = conclave
        self._state_dir = Path(state_dir)
        self._config_path = self._state_dir / "celestia_autonomy.json"
        self._brain = brain
        self._tool_registry = tool_registry
        self._bus = bus
        self._state = state
        self._checkpoint_manager = checkpoint_manager
        self._immune_system = immune_system
        self._sentinel = sentinel
        self._compute_governor = compute_governor
        self._foresight_engine = foresight_engine
        self._experience_engine = experience_engine
        self._recall_engine = recall_engine
        self._ouroboros_engine = ouroboros_engine
        self._memory = memory
        self._rsi_orchestrator = rsi_orchestrator
        self._rsi_deployer = rsi_deployer
        self._architect_conveyor: Any = None
        self._project_orchestrator = project_orchestrator
        self._skill_manager = skill_manager
        self._subagent_manager = subagent_manager
        self._automation_engine = automation_engine
        self._workspace_manager = workspace_manager
        self._indexer = indexer
        self._simulation_arena = simulation_arena
        self._telemetry_engine = telemetry_engine
        self._steward_engine = steward_engine
        self._user_twin = user_twin
        self._token_optimizer = token_optimizer
        self._repo_root = Path(repo_root).resolve() if repo_root else PROJECT_ROOT

        self._enabled = bool(enabled)
        self._oversight_cadence_s = max(30.0, float(oversight_cadence_s))
        self._shade_pulse_cadence_s = max(30.0, float(shade_pulse_cadence_s))
        self._conclave_cadence_s = max(30.0, float(conclave_cadence_s))
        self._shade_pulse_timeout_s = max(0.05, float(shade_pulse_timeout_s))
        self._conclave_tick_timeout_s = max(0.05, float(conclave_tick_timeout_s))
        self._auto_approve_accords = bool(auto_approve_accords)
        self._auto_remediate = bool(auto_remediate)
        self._auto_merge_verified_rsi = bool(auto_merge_verified_rsi)
        self._external_anchor_priority: bool = True
        self._base_auto_redemption_cooldown_s = max(60.0, float(auto_redemption_cooldown_s))
        self._auto_redemption_cooldown_s = self._base_auto_redemption_cooldown_s
        self._mediation_cooldown_s: float = MEDIATION_COOLDOWN_S
        self._political_conclave_cooldown_s: float = max(0.0, float(political_conclave_cooldown_s))
        self._discovery_cooldown_s: float = max(0.0, float(discovery_cooldown_s))
        self._spymaster_alert_cooldown_s: float = max(0.0, float(spymaster_alert_cooldown_s))
        self._self_rag_cooldown_s: float = DEFAULT_SELF_RAG_COOLDOWN_S

        self.blackboard = CelestiaBlackboard(
            self._state_dir / "celestia_blackboard.json",
            event_bus=bus,
        )
        self.audit_ledger = ShadeAuditLedger(
            self._state_dir / "celestia_audit.jsonl",
            self._state_dir / "celestia_oversight.json",
        )
        eff_token_opt = self._resolve(token_optimizer, "token_optimizer")
        eff_compute_gov = self._resolve(compute_governor, "compute_governor")
        eff_arena = self._resolve(simulation_arena, "simulation_arena")
        eff_steward = self._resolve(steward_engine, "steward_engine")
        self.token_budget_manager = (
            token_budget_manager
            if token_budget_manager is not None
            else TokenBudgetManager(
                hp=self._hp,
                token_optimizer=eff_token_opt,
                compute_governor=eff_compute_gov,
                bus=self._bus,
            )
        )
        self.reflex_engine = (
            reflex_engine
            if reflex_engine is not None
            else ReflexEngine(
                hp=self._hp,
                blackboard=self.blackboard,
                token_budget_manager=self.token_budget_manager,
                token_optimizer=eff_token_opt,
                compute_governor=eff_compute_gov,
                simulation_arena=eff_arena,
                steward_engine=eff_steward,
                bus=self._bus,
                audit_path=self._state_dir / "celestia_reflex_audit.jsonl",
            )
        )

        self._lock = threading.RLock()
        self._cp_cache: dict[tuple[str, str], tuple[float, str]] = {}
        self._last_pulse_by_shade: dict[str, float] = {sid: 0.0 for sid in SHADE_IDS}
        self._last_political_pulse_by_shade: dict[str, float] = {}
        self._last_spymaster_alert_by_shade: dict[str, float] = {}
        self._last_political_conclave_mono: float = 0.0
        self._last_arena_probe_mono: float = 0.0
        self._last_arch_scout_mono: float = 0.0
        self._last_self_rag_mono: float = 0.0
        self._work_pulses_count: int = 0
        self._political_pulses_count: int = 0
        self._work_pulses_since_political_conclave: int = 1
        self._arena_probe_idx: int = 0
        self._fitness_rewarded_run_keys: set[tuple[str, str]] = set()
        self._last_royal_tribunal: list[dict[str, Any]] = []
        self._base_political_pulse_cooldown_s: float = max(0.0, float(political_pulse_cooldown_s))
        self._base_sovereign_statecraft_cooldown_s: float = max(0.0, float(sovereign_statecraft_cooldown_s))
        self._political_pulse_cooldown_s: float = self._base_political_pulse_cooldown_s
        self._sovereign_statecraft_cooldown_s: float = self._base_sovereign_statecraft_cooldown_s
        raw_tm = str(tempo_mode or "standard").strip().lower()
        self._tempo_mode: str = raw_tm if raw_tm in VALID_TEMPO_MODES else "standard"
        self._last_statecraft_mono: float = 0.0
        self._last_economy_intervention_tokens: dict[str, int] = {sid: 0 for sid in SHADE_IDS}
        self._last_oversight_mono: float = 0.0
        self._last_shade_pulse_mono: float = 0.0
        self._last_conclave_mono: float = 0.0
        self._last_mediation_mono: float = 0.0
        self._last_event_wake_mono: float = 0.0
        self._last_shade_pulse: dict[str, Any] | None = None
        self._last_conclave_pulse: dict[str, Any] | None = None

        self._urgent_oversight = False
        self._urgent_shade_pulse = False
        self._urgent_conclave_event: tuple[str, str] | None = None
        self._attached_bus_id: int | None = None

        self._running_oversight = False
        self._running_pulse = False
        self._task: asyncio.Task[None] | None = None
        self._reflex_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

        self._load_config()
        with self._lock:
            self._apply_tempo_profile_locked(force_parliament=(self._tempo_mode == "turbo"))
        if hasattr(self._hp, "attach_autonomy"):
            self._hp.attach_autonomy(self)
        if hasattr(self._hp, "attach_conclave"):
            self._hp.attach_conclave(self._conclave)
        if self._bus is not None:
            self.attach_bus(self._bus)

    def _load_config(self) -> None:
        if not self._config_path.is_file():
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return
            if "enabled" in raw:
                self._enabled = bool(raw["enabled"])
            if "oversight_cadence_s" in raw:
                self._oversight_cadence_s = max(30.0, float(raw["oversight_cadence_s"]))
            if "shade_pulse_cadence_s" in raw:
                self._shade_pulse_cadence_s = max(30.0, float(raw["shade_pulse_cadence_s"]))
            if "conclave_cadence_s" in raw:
                self._conclave_cadence_s = max(30.0, float(raw["conclave_cadence_s"]))
            if "auto_approve_accords" in raw:
                self._auto_approve_accords = bool(raw["auto_approve_accords"])
            if "auto_remediate" in raw:
                self._auto_remediate = bool(raw["auto_remediate"])
            if "auto_merge_verified_rsi" in raw:
                self._auto_merge_verified_rsi = bool(raw["auto_merge_verified_rsi"])
            if "external_anchor_priority" in raw:
                self._external_anchor_priority = bool(raw["external_anchor_priority"])
            if "tempo_mode" in raw:
                tm = str(raw.get("tempo_mode") or "standard").strip().lower()
                if tm in VALID_TEMPO_MODES:
                    self._tempo_mode = tm
        except Exception:
            logger.warning("Failed loading celestia_autonomy config from %s", self._config_path, exc_info=True)

    def _apply_tempo_profile_locked(self, *, force_parliament: bool = False) -> None:
        if self._tempo_mode == "turbo":
            self._political_pulse_cooldown_s = min(self._base_political_pulse_cooldown_s, TURBO_POLITICAL_PULSE_COOLDOWN_S)
            self._sovereign_statecraft_cooldown_s = min(
                self._base_sovereign_statecraft_cooldown_s,
                TURBO_SOVEREIGN_STATECRAFT_COOLDOWN_S,
            )
            self._auto_redemption_cooldown_s = min(self._base_auto_redemption_cooldown_s, TURBO_AUTO_REDEMPTION_COOLDOWN_S)
            self._mediation_cooldown_s = TURBO_MEDIATION_COOLDOWN_S
            self.sync_parliament_tempo()
        else:
            self._political_pulse_cooldown_s = self._base_political_pulse_cooldown_s
            self._sovereign_statecraft_cooldown_s = self._base_sovereign_statecraft_cooldown_s
            self._auto_redemption_cooldown_s = self._base_auto_redemption_cooldown_s
            self._mediation_cooldown_s = MEDIATION_COOLDOWN_S
            if force_parliament:
                self.sync_parliament_tempo(restore_standard=True)

    def sync_parliament_tempo(self, *, restore_standard: bool = False) -> None:
        parl = getattr(self._hp, "_parliament", None)
        if parl is None or not hasattr(parl, "configure_cooldowns"):
            return
        if self._tempo_mode == "turbo":
            parl.configure_cooldowns(
                defeat_cooldown_s=TURBO_DEFEAT_COOLDOWN_S,
                enacted_effect_cooldown_s=TURBO_ENACTED_EFFECT_COOLDOWN_S,
            )
        elif restore_standard:
            parl.configure_cooldowns(
                defeat_cooldown_s=2700.0,
                enacted_effect_cooldown_s=2700.0,
            )

    def _resolve_parliament(self) -> Any:
        parl = getattr(self._hp, "_parliament", None)
        if parl is None and self._hp is not None:
            from core.celestia_parliament import CelestiaParliamentEngine

            parl = CelestiaParliamentEngine(
                self._hp,
                state_path=self._state_dir / "celestia_parliament.json",
                event_bus=self._bus,
            )
        return parl

    def _project_bill_votes(
        self,
        parl: Any,
        bill: Mapping[str, Any],
        shades_snap: Mapping[str, Mapping[str, Any]],
        factions_by_shade: Mapping[str, str],
    ) -> dict[str, Any]:
        """Project per-Shade and per-faction votes incorporating amendment biases (call outside parl._lock)."""
        advisory_set = set(bill.get("advisory_shades") or parl._active_advisory_shades(shades_snap))
        eligible = [
            sid
            for sid in (bill.get("eligible_shades") or parl._active_voting_shades(shades_snap))
            if sid not in advisory_set
        ]
        eligible_count = max(1, len(eligible))
        required_ayes = math.ceil(eligible_count * 0.5)
        is_charter = bool(bill.get("is_crown_charter"))
        required_override = int(
            (bill.get("tally") or {}).get("required_override_ayes")
            or (eligible_count if is_charter else math.ceil(eligible_count * (2.0 / 3.0)))
        )
        bias = _compute_amendment_vote_bias(bill.get("amendments") or (), factions_by_shade)
        cast_votes = bill.get("override_votes") or bill.get("votes") or {}

        by_shade: dict[str, dict[str, Any]] = {}
        by_faction: dict[str, dict[str, Any]] = {
            fid: {"members": [], "ayes": 0, "nays": 0, "score_delta": 0}
            for fid in PARLIAMENT_AMENDMENT_FACTIONS
        }
        base_ayes = 0
        projected_ayes = 0
        projected_nays = 0
        ordered_sids = list(eligible) + [s for s in sorted(advisory_set) if s not in eligible]
        for sid in ordered_sids:
            raw_score, _, _ = parl._score_shade_vote(
                sid,
                sponsor_id=str(bill.get("sponsor_id") or "reason"),
                title=str(bill.get("title") or ""),
                clause=str(bill.get("clause") or ""),
                effect_kind=str(bill.get("effect_kind") or "general_statute"),
                effect_params=bill.get("effect_params") if isinstance(bill.get("effect_params"), Mapping) else {},
                shades_snapshot=shades_snap,
            )
            cast_rec = cast_votes.get(sid)
            cast_vote = str(cast_rec.get("vote") or "").strip().lower() if isinstance(cast_rec, Mapping) else ""
            if cast_vote == "aye" and raw_score < 5:
                base_score = 10
            elif cast_vote == "nay" and raw_score >= 5:
                base_score = -6
            else:
                base_score = int(raw_score)
            delta = int(bias.get(sid, 0))
            proj_score = base_score + delta
            base_vote = "aye" if base_score >= 5 else "nay"
            proj_vote = "aye" if proj_score >= 5 else "nay"
            fac = factions_by_shade.get(sid, "advisory" if sid in advisory_set else "swing")
            is_adv = sid in advisory_set
            by_shade[sid] = {
                "shade_id": sid,
                "name": str((shades_snap.get(sid) or {}).get("name") or sid),
                "faction": fac,
                "advisory": is_adv,
                "base_score": base_score,
                "delta": delta,
                "projected_score": proj_score,
                "base_vote": base_vote,
                "projected_vote": proj_vote,
                "cast_vote": cast_vote or None,
            }
            bucket = by_faction[fac]
            bucket["members"].append(sid)
            bucket["score_delta"] += delta
            if proj_vote == "aye":
                bucket["ayes"] += 1
            else:
                bucket["nays"] += 1
            if not is_adv:
                if base_vote == "aye":
                    base_ayes += 1
                if proj_vote == "aye":
                    projected_ayes += 1
                else:
                    projected_nays += 1

        passes_floor = projected_ayes >= required_ayes
        override_viable = projected_ayes >= required_override
        status_low = str(bill.get("status") or "").strip().lower()
        if (is_charter or status_low in ("vetoed_by_throne", "veto_sustained")) and override_viable:
            outlook = "override_viable"
        elif passes_floor:
            outlook = "passing"
        elif projected_ayes == required_ayes - 1:
            outlook = "one_vote_short"
        else:
            outlook = "failing"
        return {
            "eligible_voters": eligible_count,
            "required_ayes": required_ayes,
            "required_override_ayes": required_override,
            "base_ayes": base_ayes,
            "projected_ayes": projected_ayes,
            "projected_nays": projected_nays,
            "projected_aye_pct": int(round(100.0 * projected_ayes / eligible_count)),
            "vote_delta": projected_ayes - base_ayes,
            "net_score_delta": sum(int(bias.get(s, 0)) for s in eligible),
            "passes_floor": passes_floor,
            "override_viable": override_viable,
            "outlook": outlook,
            "by_faction": by_faction,
            "by_shade": by_shade,
        }

    def _format_bill_tracker_entry(
        self,
        parl: Any,
        bill: Mapping[str, Any],
        shades_snap: Mapping[str, Mapping[str, Any]],
        factions_by_shade: Mapping[str, str],
        projection: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        stage = _derive_bill_stage(bill)
        stage_index = PARLIAMENT_BILL_STAGES.index(stage)
        hist_ts: dict[str, str] = {}
        for h in (bill.get("stage_history") or []):
            if isinstance(h, Mapping) and h.get("stage") and h.get("ts"):
                hist_ts[str(h["stage"])] = str(h["ts"])
        timeline: list[dict[str, Any]] = []
        for idx, st in enumerate(PARLIAMENT_BILL_STAGES):
            state = "completed" if (idx < stage_index or (stage == "enacted" and idx == stage_index)) else ("active" if idx == stage_index else "upcoming")
            ts_val: str | None = hist_ts.get(st)
            if not ts_val:
                if st == "draft":
                    ts_val = str(bill.get("ts_created") or "") or None
                elif st == "enacted" and stage == "enacted":
                    ts_val = str(bill.get("throne_ts") or bill.get("ts_updated") or "") or None
                elif st == stage:
                    ts_val = str(bill.get("ts_updated") or "") or None
            timeline.append({"stage": st, "label": _STAGE_LABELS[st], "state": state, "ts": ts_val})
        amendments = [dict(a) for a in (bill.get("amendments") or []) if isinstance(a, Mapping)]
        by_fac: dict[str, list[dict[str, Any]]] = {fid: [] for fid in PARLIAMENT_AMENDMENT_FACTIONS}
        for amd in amendments:
            fid = str(amd.get("faction") or "").strip().lower()
            if fid in by_fac:
                by_fac[fid].append(amd)
        eff_proj = projection if projection is not None else self._project_bill_votes(parl, bill, shades_snap, factions_by_shade)
        out = dict(bill)
        out["stage"] = stage
        out["stage_index"] = stage_index
        out["stage_timeline"] = timeline
        out["can_amend"] = stage != "enacted"
        out["amendments"] = amendments
        out["amendment_count"] = len(amendments)
        out["amendments_by_faction"] = by_fac
        out["vote_projection"] = eff_proj
        return out

    def get_parliament_bills(
        self,
        *,
        stage: str | None = None,
        active_only: bool = False,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Return live tracked Parliament bills with stage timelines, faction amendments, and vote projections."""
        clean_stage = str(stage or "").strip().lower() or None
        if clean_stage is not None and clean_stage not in PARLIAMENT_BILL_STAGES:
            raise ValueError(f"Invalid stage {stage!r}; expected one of {', '.join(PARLIAMENT_BILL_STAGES)}.")
        parl = self._resolve_parliament()
        if parl is None:
            raise RuntimeError("CelestiaParliamentEngine unavailable")
        shades_snap = parl._snapshot_shades()
        adv_shades = parl._active_advisory_shades(shades_snap)
        factions_by_shade = _classify_parliament_factions(shades_snap, adv_shades)
        faction_roster: dict[str, list[dict[str, str]]] = {fid: [] for fid in PARLIAMENT_AMENDMENT_FACTIONS}
        for sid in SHADE_IDS:
            faction_roster[factions_by_shade.get(sid, "swing")].append(
                {"id": sid, "name": str((shades_snap.get(sid) or {}).get("name") or sid)}
            )
        with parl._lock:
            bills_raw = json.loads(json.dumps(list(reversed(parl._bills))))
        enriched = [self._format_bill_tracker_entry(parl, b, shades_snap, factions_by_shade) for b in bills_raw]
        counts_by_stage = {st: 0 for st in PARLIAMENT_BILL_STAGES}
        for entry in enriched:
            counts_by_stage[entry["stage"]] = counts_by_stage.get(entry["stage"], 0) + 1
        filtered = [
            e
            for e in enriched
            if (clean_stage is None or e["stage"] == clean_stage) and (not active_only or e["stage"] != "enacted")
        ]
        filtered.sort(key=lambda e: 0 if e["stage"] != "enacted" else 1)
        eff_limit = max(1, min(80, int(limit or 40)))
        return {
            "ok": True,
            "stages": list(PARLIAMENT_BILL_STAGES),
            "factions": list(PARLIAMENT_AMENDMENT_FACTIONS),
            "faction_roster": faction_roster,
            "counts_by_stage": counts_by_stage,
            "total_bills": len(filtered),
            "bills": filtered[:eff_limit],
        }

    def _resolve_amendment_proposer(self, proposer_id: str) -> tuple[str, str]:
        raw_prop = str(proposer_id or "user").strip().lower()
        if raw_prop in ("user", "human"):
            return ("user", "The User")
        if raw_prop in ("heavenly_principles", "hp", "throne", "sovereign"):
            return ("heavenly_principles", "The Heavenly Principles")
        canon_prop = self._hp.resolve_shade_alias(raw_prop)
        if not canon_prop:
            raise ValueError(f"Unknown proposer_id: {proposer_id!r}.")
        sh_p = self._hp.get_shade(canon_prop)
        if str(sh_p.get("status") or "") == "exiled":
            raise ValueError(f"Exiled Shade cannot propose amendments: {sh_p.get('name') or canon_prop}.")
        return (canon_prop, str(sh_p.get("name") or canon_prop))

    def propose_amendment(
        self, bill_id: str, *, faction: str, clause: str,
        title: str = "", proposer_id: str = "user", stance: str = "compromise",
    ) -> dict[str, Any]:
        """Attach a faction amendment to an active bill, advance/reopen its stage, and recompute vote projections."""
        bid, fac, eff_stance = str(bill_id or "").strip(), str(faction or "").strip().lower(), str(stance or "compromise").strip().lower()
        clean_clause = " ".join(str(clause or "").split()).strip()[:400]
        if not bid or not clean_clause:
            raise ValueError("bill_id and clause are required.")
        if fac not in PARLIAMENT_AMENDMENT_FACTIONS:
            raise ValueError(f"Invalid faction {faction!r}; expected one of {', '.join(PARLIAMENT_AMENDMENT_FACTIONS)}.")
        if eff_stance not in PARLIAMENT_AMENDMENT_STANCES:
            raise ValueError(f"Invalid stance {stance!r}; expected one of {', '.join(PARLIAMENT_AMENDMENT_STANCES)}.")
        canon_prop, prop_name = self._resolve_amendment_proposer(proposer_id)
        parl = self._resolve_parliament()
        if parl is None:
            raise RuntimeError("CelestiaParliamentEngine unavailable")
        shades_snap = parl._snapshot_shades()
        factions_by_shade = _classify_parliament_factions(shades_snap, parl._active_advisory_shades(shades_snap))
        with parl._lock:
            bill = next((b for b in parl._bills if b.get("id") == bid), None)
            if bill is None:
                raise LookupError(f"Bill '{bid}' not found.")
            cur_stage = _derive_bill_stage(bill)
            if cur_stage == "enacted":
                raise ValueError(f"Cannot amend enacted bill '{bid}'.")
            bill_snap = json.loads(json.dumps(bill))
        prev_proj = self._project_bill_votes(parl, bill_snap, shades_snap, factions_by_shade)
        reopen = cur_stage == "floor" and str(bill_snap.get("status") or "").lower() in _BILL_REOPENABLE_STATUSES
        next_stage = "committee" if (cur_stage == "draft" or reopen) else "floor"
        clean_title = " ".join(str(title or "").split()).strip()[:100] or f"{fac.title()} {eff_stance.title()} Amendment"
        amendment: dict[str, Any] = {
            "id": f"amd_{uuid.uuid4().hex[:8]}", "bill_id": bid, "faction": fac, "proposer_id": canon_prop,
            "proposer_name": prop_name, "title": clean_title, "clause": clean_clause, "stance": eff_stance,
            "stage_after": next_stage, "ts": _now_iso(),
        }
        bill_snap.setdefault("amendments", []).append(dict(amendment))
        after_proj = self._project_bill_votes(parl, bill_snap, shades_snap, factions_by_shade)
        amendment.update(vote_delta=int(after_proj["projected_ayes"]) - int(prev_proj["projected_ayes"]), projected_ayes_after=int(after_proj["projected_ayes"]))
        with parl._lock:
            bill = next((b for b in parl._bills if b.get("id") == bid), None)
            if bill is None:
                raise LookupError(f"Bill '{bid}' not found.")
            if _derive_bill_stage(bill) == "enacted":
                raise ValueError(f"Cannot amend enacted bill '{bid}'.")
            bill["amendments"], bill["stage"], bill["ts_updated"] = (list(bill.get("amendments") or []) + [amendment])[-40:], next_stage, amendment["ts"]
            bill.setdefault("stage_history", []).append({"stage": next_stage, "ts": amendment["ts"], "amendment_id": amendment["id"]})
            parl._persist_locked()
            final_snap = json.loads(json.dumps(bill))
        enriched = self._format_bill_tracker_entry(parl, final_snap, shades_snap, factions_by_shade, projection=after_proj)
        _emit_bus(self._bus or getattr(parl, "_event_bus", None), "celestia.parliament.amendment_proposed", {"bill_id": bid, "amendment": dict(amendment), "stage": next_stage})
        return {"ok": True, "bill": enriched, "amendment": dict(amendment), "previous_stage": cur_stage, "stage": next_stage, "vote_projection": after_proj}

    def _persist_config(self) -> None:
        try:
            _write_json_atomic(
                self._config_path,
                {
                    "enabled": self._enabled,
                    "tempo_mode": self._tempo_mode,
                    "oversight_cadence_s": self._oversight_cadence_s,
                    "shade_pulse_cadence_s": self._shade_pulse_cadence_s,
                    "conclave_cadence_s": self._conclave_cadence_s,
                    "auto_approve_accords": self._auto_approve_accords,
                    "auto_remediate": self._auto_remediate,
                    "auto_merge_verified_rsi": self._auto_merge_verified_rsi,
                    "external_anchor_priority": self._external_anchor_priority,
                },
            )
        except Exception:
            logger.debug("Failed persisting celestia_autonomy config", exc_info=True)

    def _resolve(self, direct: Any, *state_attrs: str) -> Any:
        if direct is not None:
            return direct
        if self._state is not None:
            for attr in state_attrs:
                cand = getattr(self._state, attr, None)
                if cand is not None:
                    return cand
        return None

    def _is_privacy_or_survival(self) -> bool:
        if self._state is not None and bool(getattr(self._state, "privacy_mode", False)):
            return True
        gov = self._resolve(self._compute_governor, "compute_governor")
        if gov is not None and str(getattr(gov, "mode", "") or "").lower() == "survival_offline":
            return True
        return False

    def _budget_exhausted(self) -> bool:
        """Soft-cap philosophy: never blindly hard-stop essential features via USD budget; only flag non-essential idle ticks when governor is explicitly in survival_offline."""
        gov = self._resolve(self._compute_governor, "compute_governor")
        if gov is None:
            return False
        try:
            tel = self._resolve(None, "telemetry_engine")
            st = gov.get_status(telemetry_engine=tel) if hasattr(gov, "get_status") else {}
            return str(st.get("mode") or "").lower() == "survival_offline"
        except Exception:
            return False

    def _resolve_effective_workspace(self, workspace_path: str = "") -> str:
        explicit = str(
            workspace_path
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        if explicit:
            return explicit
        if self._repo_root and self._repo_root.is_dir():
            return str(self._repo_root)
        return ""

    def set_architect_conveyor(self, conveyor: Any) -> None:
        self._architect_conveyor = conveyor

    def _resolve_architect_conveyor(self) -> Any:
        if self._architect_conveyor is not None:
            return self._architect_conveyor
        return self._resolve(None, "architect_conveyor")

    def _active_architect_shade_id(self) -> str | None:
        conv = self._resolve_architect_conveyor()
        if conv is None:
            return None
        cfg = getattr(conv, "config", None)
        if cfg is not None and not bool(getattr(cfg, "enabled", False)):
            return None
        sid = str(getattr(conv, "architect_shade_id", "") or "").strip().lower()
        return sid if sid in SHADE_IDS else None

    def _is_conveyor_draining(self) -> bool:
        conv = self._resolve_architect_conveyor()
        if conv is None or not callable(getattr(conv, "is_auto_drain_active", None)):
            return False
        return bool(conv.is_auto_drain_active())

    def _build_tool_ctx(self, *, workspace_path: str = "", thread_id: str = "celestia_autonomy") -> ToolContext:
        eff_ws = self._resolve_effective_workspace(workspace_path)
        eff_trust = normalize_trust_mode(
            getattr(self._state, "trust_mode", "full_auto") if self._state is not None else "full_auto"
        )
        rsi_orch = self._resolve(self._rsi_orchestrator, "rsi_orchestrator")
        rsi_dep = self._resolve(self._rsi_deployer, "rsi_deployer")
        if rsi_dep is None and rsi_orch is not None:
            rsi_dep = getattr(rsi_orch, "deployer", None)
        return ToolContext(
            bus=self._resolve(self._bus, "bus"),
            state=self._state,
            memory=self._resolve(self._memory, "memory", "memory_store"),
            brain=self._resolve(self._brain, "brain"),
            registry=self._resolve(self._tool_registry, "tool_registry", "tools"),
            workspace_manager=self._resolve(self._workspace_manager, "workspace_manager"),
            rsi_orchestrator=rsi_orch,
            rsi_deployer=rsi_dep,
            project_orchestrator=self._resolve(self._project_orchestrator, "project_orchestrator"),
            skill_manager=self._resolve(self._skill_manager, "skill_manager"),
            subagent_manager=self._resolve(self._subagent_manager, "subagent_manager"),
            automation_engine=self._resolve(self._automation_engine, "automation_engine"),
            trigger_source="system",
            trust_mode=eff_trust,
            active_workspace_path=eff_ws,
            thread_id=thread_id,
        )

    def configure(
        self,
        *,
        enabled: bool | None = None,
        tempo_mode: str | None = None,
        oversight_cadence_s: float | None = None,
        shade_pulse_cadence_s: float | None = None,
        conclave_cadence_s: float | None = None,
        auto_approve_accords: bool | None = None,
        auto_remediate: bool | None = None,
        auto_merge_verified_rsi: bool | None = None,
        external_anchor_priority: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if tempo_mode is not None:
                was_turbo = self._tempo_mode == "turbo"
                tm = str(tempo_mode).strip().lower()
                if tm in VALID_TEMPO_MODES:
                    self._tempo_mode = tm
                    self._apply_tempo_profile_locked(force_parliament=(self._tempo_mode == "turbo" or was_turbo))
            if oversight_cadence_s is not None:
                self._oversight_cadence_s = max(30.0, float(oversight_cadence_s))
            if shade_pulse_cadence_s is not None:
                self._shade_pulse_cadence_s = max(30.0, float(shade_pulse_cadence_s))
            if conclave_cadence_s is not None:
                self._conclave_cadence_s = max(30.0, float(conclave_cadence_s))
            if auto_approve_accords is not None:
                self._auto_approve_accords = bool(auto_approve_accords)
            if auto_remediate is not None:
                self._auto_remediate = bool(auto_remediate)
            if auto_merge_verified_rsi is not None:
                self._auto_merge_verified_rsi = bool(auto_merge_verified_rsi)
            if external_anchor_priority is not None:
                self._external_anchor_priority = bool(external_anchor_priority)
            self._persist_config()
        self._wake_event.set()
        st = self.get_status()
        _emit_bus(self._bus, "celestia.autonomy.config_updated", {"status": st})
        return st

    def get_status(self) -> dict[str, Any]:
        reports = self.audit_ledger.list_oversight_reports(limit=5)
        pending_hp_accords = 0
        try:
            q = self._conclave.query_meetings(limit=40)
            for m in q.get("meetings") or []:
                acc = m.get("accord")
                if (
                    isinstance(acc, Mapping)
                    and not acc.get("approved")
                    and acc.get("approval_status", "pending") == "pending"
                    and acc.get("approval_authority") == "heavenly_principles"
                ):
                    pending_hp_accords += 1
        except Exception:
            pass
        return {
            "enabled": self._enabled,
            "tempo_mode": self._tempo_mode,
            "daemon_active": bool(self._task is not None and not self._task.done()),
            "reflex_daemon_active": bool(self.reflex_engine.is_running),
            "running_oversight": self._running_oversight,
            "running_pulse": self._running_pulse,
            "oversight_cadence_s": self._oversight_cadence_s,
            "shade_pulse_cadence_s": self._shade_pulse_cadence_s,
            "conclave_cadence_s": self._conclave_cadence_s,
            "political_pulse_cooldown_s": self._political_pulse_cooldown_s,
            "political_conclave_cooldown_s": self._political_conclave_cooldown_s,
            "sovereign_statecraft_cooldown_s": self._sovereign_statecraft_cooldown_s,
            "auto_approve_accords": self._auto_approve_accords,
            "auto_remediate": self._auto_remediate,
            "auto_merge_verified_rsi": self._auto_merge_verified_rsi,
            "external_anchor_priority": self._external_anchor_priority,
            "work_pulses_count": self._work_pulses_count,
            "political_pulses_count": self._political_pulses_count,
            "open_blackboard_count": self.blackboard.count_open(),
            "unaudited_actions": self.audit_ledger.count_unaudited(),
            "pending_hp_accords": pending_hp_accords,
            "last_oversight": reports[0] if reports else None,
            "last_shade_pulse": dict(self._last_shade_pulse) if self._last_shade_pulse else None,
            "last_conclave_pulse": dict(self._last_conclave_pulse) if self._last_conclave_pulse else None,
            "last_royal_tribunal": list(self._last_royal_tribunal[-3:]),
            "reflexes": self.reflex_engine.get_status(),
        }

    # ------------------------------------------------------------------
    # Pre-Mutation Safety Net
    # ------------------------------------------------------------------

    def ensure_pre_mutation_checkpoint(
        self,
        shade_id: str,
        tool_name: str,
        workspace_path: str = "",
        *,
        source: str = "interactive",
    ) -> str | None:
        if source not in AUTONOMOUS_SOURCES:
            return None
        cp_mgr = self._resolve(self._checkpoint_manager, "checkpoint_manager")
        if cp_mgr is None or not hasattr(cp_mgr, "create_checkpoint"):
            return None
        eff_ws = str(
            workspace_path
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        if not eff_ws or not Path(eff_ws).is_dir():
            return None

        key = (str(shade_id or "").strip().lower(), str(Path(eff_ws).resolve(strict=False)))
        now = time.monotonic()
        with self._lock:
            cached = self._cp_cache.get(key)
            if cached is not None and (now - cached[0]) < CHECKPOINT_DEBOUNCE_S:
                return cached[1]
        try:
            res = cp_mgr.create_checkpoint(
                eff_ws,
                label=f"Celestia pre-mutation ({shade_id}:{tool_name})",
                source="celestia_auto",
            )
            if isinstance(res, Mapping) and res.get("ok"):
                cp_obj = res.get("checkpoint") or {}
                cp_id = str(cp_obj.get("id") or "").strip()
                if cp_id:
                    with self._lock:
                        self._cp_cache[key] = (now, cp_id)
                    return cp_id
        except Exception:
            logger.debug("Pre-mutation checkpoint failed for %s:%s", shade_id, tool_name, exc_info=True)
        return None

    # ------------------------------------------------------------------
    # Zero-Token Domain Signal Collector
    # ------------------------------------------------------------------

    def collect_domain_signals(self, workspace_path: str = "") -> dict[str, list[dict[str, Any]]]:
        signals: dict[str, list[dict[str, Any]]] = {sid: [] for sid in SHADE_IDS}
        eff_ws = str(
            workspace_path
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        eff_ws_darwinian = self._resolve_effective_workspace(eff_ws)
        now_mono_sig = time.monotonic()

        # 0. Darwinian Self-Improvement Pipeline (Work-First: scores 74-90 strictly outrank court politics)
        mem = self._resolve(self._memory, "memory", "memory_store")
        rsi_orch = self._resolve(self._rsi_orchestrator, "rsi_orchestrator")
        arena = self._resolve(self._simulation_arena, "simulation_arena")
        indexer = self._resolve(self._indexer, "indexer")
        user_twin = self._resolve(self._user_twin, "user_twin")
        sen_early = self._resolve(self._sentinel, "sentinel", "capability_sentinel")

        ready_runs: list[Mapping[str, Any]] = []
        open_backlog: list[Mapping[str, Any]] = []
        if mem is not None:
            try:
                if hasattr(mem, "list_rsi_runs"):
                    ready_runs = list(mem.list_rsi_runs(status="ready_to_merge", limit=5) or [])
            except Exception:
                ready_runs = []
            try:
                if hasattr(mem, "list_rsi_backlog"):
                    open_backlog = list(mem.list_rsi_backlog(status="open", limit=6) or [])
            except Exception:
                open_backlog = []

        # 0a. Ready-to-merge RSI verification gauntlet -> Ronova (death), Asmoday (space), Gremory (economy)
        if ready_runs:
            rr = ready_runs[0]
            rid = rr.get("id")
            rtitle = str(rr.get("title") or rr.get("slug") or f"RSI #{rid}")[:90]
            signals["death"].append(
                {
                    "kind": "rsi_review_gate",
                    "run_id": rid,
                    "title": rtitle,
                    "darwinian": True,
                    "summary": (
                        f"RSI #{rid} ('{rtitle}') is ready_to_merge — inspect via `rsi_inspect` / `rsi_read_diff`, "
                        "verify tests & invariants, and post review verdict before Royal Merge Tribunal."
                    ),
                    "score": 96,
                }
            )
            signals["space"].append(
                {
                    "kind": "verify_workspace_and_rsi_diff",
                    "run_id": rid,
                    "title": rtitle,
                    "darwinian": True,
                    "summary": (
                        f"RSI #{rid} ('{rtitle}') awaits code-diff check — run `rsi_read_diff` / `rsi_inspect` "
                        "and confirm clean workspace verification."
                    ),
                    "score": 89,
                }
            )
            signals["economy"].append(
                {
                    "kind": "audit_rsi_token_roi",
                    "run_id": rid,
                    "title": rtitle,
                    "darwinian": True,
                    "summary": (
                        f"Audit RSI #{rid} ('{rtitle}') via `rsi_read_diff` / `rsi_inspect` for LOC & token ROI: "
                        "endorse lean verified upgrades or flag bloated patches."
                    ),
                    "score": 88,
                }
            )

        # 0b. Open RSI backlog execution -> Naberius (life) (deferred when 24/7 Architect Conveyor is draining)
        orch_busy = bool(
            rsi_orch is not None
            and callable(getattr(rsi_orch, "is_busy", None))
            and rsi_orch.is_busy()
        )
        if open_backlog and not orch_busy and not self._is_conveyor_draining():
            bi = open_backlog[0]
            bid = bi.get("id")
            btitle = str(bi.get("title") or "RSI upgrade")[:95]
            bprio = int(bi.get("priority") or 5)
            signals["life"].append(
                {
                    "kind": "execute_open_rsi_upgrade",
                    "backlog_id": bid,
                    "title": btitle,
                    "darwinian": True,
                    "summary": (
                        f"Open RSI backlog #{bid} (priority={bprio}): '{btitle}' — invoke `rsi_run` "
                        "to build & test this upgrade inside an isolated `.rsi_worktrees/` branch."
                    ),
                    "score": 95,
                }
            )

        # 0c. Arena VULNERABLE / failed proof probe -> Logos (reason) to architect minimal RSI spec
        arena_runs: list[Mapping[str, Any]] = []
        if arena is not None and hasattr(arena, "list_runs"):
            try:
                arena_runs = list(arena.list_runs(limit=6) or [])
            except Exception:
                arena_runs = []
        else:
            arena_file = self._state_dir / "celestia_arena.json"
            if arena_file.is_file():
                try:
                    raw_ar = json.loads(arena_file.read_text(encoding="utf-8"))
                    if isinstance(raw_ar, Mapping) and isinstance(raw_ar.get("runs"), list):
                        arena_runs = [r for r in raw_ar["runs"][-6:] if isinstance(r, Mapping)]
                    elif isinstance(raw_ar, list):
                        arena_runs = [r for r in raw_ar[-6:] if isinstance(r, Mapping)]
                except Exception:
                    arena_runs = []

        backlog_blob = " ".join(str(b.get("title") or "").lower() for b in open_backlog)
        for ar in arena_runs:
            verdict = str(ar.get("verdict") or "").upper()
            probe_passed = ar.get("probe_passed")
            if verdict == "VULNERABLE" or probe_passed is False:
                tgt = str(ar.get("target") or "Kiri core module").strip()
                if tgt.lower() in backlog_blob:
                    continue
                vulns = ar.get("vulnerabilities") or []
                v_snip = "; ".join(str(v)[:90] for v in vulns[:2]) if isinstance(vulns, list) else str(vulns)[:120]
                signals["reason"].append(
                    {
                        "kind": "architect_rsi_from_arena_or_fault",
                        "arena_target": tgt,
                        "verdict": verdict or "VULNERABLE",
                        "darwinian": True,
                        "summary": (
                            f"Red-Team Arena flagged '{tgt}' ({verdict or 'VULNERABLE'}, probe_passed={probe_passed})"
                            + (f": {v_snip}" if v_snip else "")
                            + " — inspect target files (`fs_read`/`code_search`) and file a file-scoped `rsi_backlog(action='add', priority=8)` spec."
                        ),
                        "score": 94,
                    }
                )
                break

        # 0d. User Twin friction / low first-shot survival -> Ronova (death)
        if user_twin is not None and hasattr(user_twin, "get_status"):
            try:
                ut_st = user_twin.get_status() or {}
                ut_stats = ut_st.get("stats") or {}
                corrs = int(ut_stats.get("user_corrections") or 0)
                surv = float(ut_st.get("survival_rate", 1.0) if ut_st.get("survival_rate") is not None else 1.0)
                if corrs >= 1 and surv < 0.85:
                    signals["death"].append(
                        {
                            "kind": "user_twin_friction_autopsy",
                            "darwinian": True,
                            "summary": (
                                f"User Twin first-shot survival is {surv:.0%} ({corrs} user correction(s)) — "
                                "inspect `user_twin_status`, diagnose recurring friction, and hand off a targeted upgrade to Logos."
                            ),
                            "score": 92,
                        }
                    )
            except Exception:
                pass

        # 0e. Self-RAG Bootstrap -> Istaroth (time)
        if indexer is not None and hasattr(indexer, "get_status"):
            try:
                idx_st = indexer.get_status() or {}
                if int(idx_st.get("total_chunks") or 0) == 0:
                    if self._last_self_rag_mono == 0.0 or (now_mono_sig - self._last_self_rag_mono) >= self._self_rag_cooldown_s:
                        signals["time"].append(
                            {
                                "kind": "self_rag_bootstrap",
                                "darwinian": True,
                                "summary": (
                                    f"Knowledge RAG index has 0 chunks — index Kiri codebase ({eff_ws_darwinian or 'core/'}) "
                                    "via `knowledge_manage` and link architecture facts via `experience_record`."
                                ),
                                "score": 86,
                            }
                        )
            except Exception:
                pass

        # 0f. Post-merge survival audit -> Istaroth (time)
        if mem is not None and hasattr(mem, "list_rsi_runs") and sen_early is not None and hasattr(sen_early, "get_history"):
            try:
                lat_sen = (sen_early.get_history(limit=1) or {}).get("latest") or {}
                if lat_sen.get("regression_detected"):
                    m_runs = mem.list_rsi_runs(status="merged", limit=2) or []
                    if m_runs:
                        mr0 = m_runs[0]
                        signals["time"].append(
                            {
                                "kind": "post_merge_survival_audit",
                                "run_id": mr0.get("id"),
                                "darwinian": True,
                                "summary": (
                                    f"Post-merge Sentinel regression after RSI #{mr0.get('id')} ('{str(mr0.get('title') or '')[:60]}') — "
                                    "audit survival & verify rollback checkpoint."
                                ),
                                "score": 84,
                            }
                        )
            except Exception:
                pass

        # 0g. Periodic discovery sweeps (only when backlog & ready_runs empty AND cooldown elapsed)
        if not open_backlog and not ready_runs:
            if arena is not None and (
                self._last_arena_probe_mono == 0.0 or (now_mono_sig - self._last_arena_probe_mono) >= self._discovery_cooldown_s
            ):
                rot_target = ARENA_ROTATION_TARGETS[self._arena_probe_idx % len(ARENA_ROTATION_TARGETS)]
                signals["death"].append(
                    {
                        "kind": "periodic_arena_probe",
                        "arena_target": rot_target,
                        "darwinian": True,
                        "summary": (
                            f"Periodic Red-Team Discovery: run `arena_stress_test` on `{rot_target}` "
                            "to falsify edge-case bugs with an executable Python proof probe."
                        ),
                        "score": 82,
                    }
                )
            if mem is not None and not self._active_architect_shade_id() and (
                self._last_arch_scout_mono == 0.0 or (now_mono_sig - self._last_arch_scout_mono) >= self._discovery_cooldown_s
            ):
                signals["reason"].append(
                    {
                        "kind": "discovery_architecture_scout",
                        "darwinian": True,
                        "summary": (
                            f"Periodic Architecture Scout ({eff_ws_darwinian or 'Personal AI'}): audit Kiri core modules & routing telemetry "
                            "for ONE high-ROI bottleneck and file `rsi_backlog(action='add')`, or reply `NO_ACTION` if clean."
                        ),
                        "score": 80,
                    }
                )

        # 1. Blackboard open actionable items routed to specific Shades (ignore read-only 'finding' receipts & soft-cap advisories)
        for it in self.blackboard.list_items(status="open", limit=40):
            if str(it.get("kind") or "finding").lower() == "finding":
                continue
            if str(it.get("title") or "").startswith(_SOFT_CAP_ADVISORY_PREFIX):
                continue
            tgt = it.get("target_shade_id")
            if tgt in signals:
                prio = _PRIO_RANK.get(str(it.get("priority") or "normal"), 1)
                signals[tgt].append(
                    {
                        "kind": f"blackboard_{it.get('kind', 'directive')}",
                        "summary": f"[{it['id']}] {it['title']}",
                        "score": 25 + prio * 15,
                    }
                )

        # 2. Immune system health & unhealed fault clusters
        immune = self._resolve(self._immune_system, "immune_system")
        if immune is not None and hasattr(immune, "get_status"):
            try:
                im = immune.get_status() or {}
                h_score = float(im.get("health_score", 100) or 100)
                if h_score < 90:
                    signals["death"].append(
                        {"kind": "immune_degraded", "summary": f"Immune health score is {h_score:.0f}/100", "score": int(100 - h_score) + 20}
                    )
                clusters = im.get("error_clusters") or []
                if isinstance(clusters, Mapping):
                    clusters = list(clusters.values())
                for cl in clusters[:5]:
                    if isinstance(cl, Mapping) and int(cl.get("count") or 0) >= 2:
                        sig = str(cl.get("signature") or "")[:90]
                        signals["death"].append({"kind": "fault_cluster", "summary": f"Recurring fault: {sig}", "score": 35})
                        signals["reason"].append({"kind": "fault_root_cause", "summary": f"Analyze recurring fault: {sig}", "score": 28})
            except Exception:
                pass

        # 3. Sentinel regression check
        sen = self._resolve(self._sentinel, "sentinel", "capability_sentinel")
        if sen is not None and hasattr(sen, "get_history"):
            try:
                hist = sen.get_history(limit=3) or {}
                latest = hist.get("latest") or {}
                if latest.get("regression_detected"):
                    sc = latest.get("score")
                    signals["death"].append({"kind": "sentinel_regression", "summary": f"Sentinel regression detected (score={sc})", "score": 55})
                    signals["time"].append({"kind": "checkpoint_review", "summary": f"Review checkpoints after Sentinel regression (score={sc})", "score": 40})
            except Exception:
                pass

        # 4. Compute governor budget awareness
        gov = self._resolve(self._compute_governor, "compute_governor")
        if gov is not None and hasattr(gov, "get_status"):
            try:
                gs = gov.get_status() or {}
                budget = float(gs.get("daily_budget_usd") or 0.0)
                spend = float(gs.get("daily_spend_usd") or 0.0)
                if budget > 0 and spend >= budget * 0.75:
                    pct = int((spend / budget) * 100)
                    signals["death"].append({"kind": "budget_pressure", "summary": f"Compute spend at {pct}% of daily budget (${spend:.2f}/${budget:.2f})", "score": 30})
            except Exception:
                pass

        # 5. Experience engine playbooks & fixes -> Naberius (life)
        exp = self._resolve(self._experience_engine, "experience_engine")
        if exp is not None:
            try:
                if hasattr(exp, "list_playbooks"):
                    for pb in (exp.list_playbooks(limit=6) or []):
                        if int(pb.get("success_count") or 0) >= 2:
                            signals["life"].append(
                                {"kind": "playbook_ready", "summary": f"Proven playbook ready for skill synthesis: {str(pb.get('title') or '')[:80]}", "score": 25}
                            )
                            break
                if hasattr(exp, "list_fixes"):
                    fixes = exp.list_fixes(limit=6) or []
                    if len(fixes) >= 2:
                        signals["life"].append(
                            {"kind": "fixes_for_evolution", "summary": f"{len(fixes)} learned error fixes available for prompt evolution", "score": 20}
                        )
            except Exception:
                pass

        # 6. Dirty git files -> Asmoday (space)
        if eff_ws and Path(eff_ws).is_dir():
            try:
                from core.foresight import _git_dirty_files

                dirty = _git_dirty_files(eff_ws)
                if dirty:
                    sample = ", ".join(p for _, p in dirty[:4])
                    signals["space"].append(
                        {"kind": "git_dirty", "summary": f"{len(dirty)} dirty workspace file(s): {sample}", "score": min(40, 15 + len(dirty) * 3)}
                    )
            except Exception:
                pass

        # 7. Unaudited Shade mutations -> Ronova (death)
        #    Routine 1–11 tool calls from a single normal pulse wait for the 7-min Oversight sweep;
        #    only raise a live backlog signal once unaudited entries accumulate (>= 12).
        unaud = self.audit_ledger.count_unaudited()
        if unaud >= 12:
            signals["death"].append(
                {"kind": "unaudited_actions", "summary": f"{unaud} unaudited Shade tool action(s) in ledger", "score": min(45, 14 + (unaud - 10) * 2)}
            )

        # 8. High-confidence foresight hint -> Logos (reason) / Istaroth (time)
        fs = self._resolve(self._foresight_engine, "foresight_engine")
        if fs is not None and hasattr(fs, "predict_next"):
            try:
                preds = fs.predict_next(workspace_path=eff_ws, limit=2)
                if isinstance(preds, Mapping):
                    preds = preds.get("predictions") or []
                for p in (preds or [])[:1]:
                    if isinstance(p, Mapping) and float(p.get("confidence") or 0) >= 0.7:
                        signals["time"].append({"kind": "foresight_signal", "summary": f"Foresight: {str(p.get('title') or '')[:80]}", "score": 22})
            except Exception:
                pass

        arch_exempt_sid = self._active_architect_shade_id()

        # 9. Token Soft-Cap Watch -> Gremory (economy)
        #    Trigger whenever a sibling crosses their soft cap (or burns another +150K over cap
        #    since Gremory's last pulse) — never gated on advisories_count == 0 because
        #    record_shade_token_usage auto-increments advisories_count immediately.
        try:
            sh_map = self._hp.get_status().get("shades") or {}
            for sid, sh_info in sh_map.items():
                if sid == "economy" or sid == arch_exempt_sid or not isinstance(sh_info, Mapping):
                    continue
                sc = sh_info.get("soft_cap") or {}
                used = int(sc.get("daily_used_tokens") or 0)
                eff_cap = max(1, int(sc.get("effective_daily_cap_tokens") or 600_000))
                pct = float(sc.get("daily_pct") or round((used / float(eff_cap)) * 100.0, 1))
                last_mark = int(self._last_economy_intervention_tokens.get(sid, 0) or 0)
                if used < last_mark:
                    # Daily rollover or reset_throne cleared usage
                    self._last_economy_intervention_tokens[sid] = 0
                    last_mark = 0
                if sc.get("over_daily_soft_cap") and not sc.get("active_dispensation"):
                    if last_mark == 0 or (used - last_mark) >= 150_000:
                        ov_score = min(78, 50 + int(max(0.0, pct - 100.0) / 3.0))
                        signals["economy"].append(
                            {
                                "kind": "soft_cap_exceeded",
                                "summary": (
                                    f"{sh_info.get('name', sid)} exceeded daily soft cap "
                                    f"({used:,}/{eff_cap:,} tok, {pct:.0f}%) — inspect economy_ledger, counsel thrift via "
                                    f"issue_token_advisory, convene a Conclave, propose a thrift Bill, or file_throne_complaint if ignored"
                                ),
                                "score": ov_score,
                            }
                        )
                elif pct >= 80.0 and not sc.get("active_dispensation") and last_mark == 0:
                    signals["economy"].append(
                        {
                            "kind": "soft_cap_approaching",
                            "summary": (
                                f"{sh_info.get('name', sid)} is approaching daily soft cap "
                                f"({used:,}/{eff_cap:,} tok, {pct:.0f}%) — offer proactive thrift guidance via issue_token_advisory"
                            ),
                            "score": 28,
                        }
                    )
        except Exception:
            pass

        # 9b. Iron Chancellor & Court Spymaster Intelligence Watch -> Gremory (true statistical outliers + 20-min cooldown)
        try:
            parl_g = getattr(self._hp, "_parliament", None)
            sh_map_g = self._hp.get_status().get("shades") or {}
            econ_sh = sh_map_g.get("economy") or {}
            if isinstance(econ_sh, Mapping) and econ_sh.get("status") != "exiled":
                peer_burns = [
                    int(((v.get("soft_cap") or {}).get("daily_used_tokens") or 0))
                    for k, v in sh_map_g.items()
                    if k != "economy" and isinstance(v, Mapping) and v.get("status") != "exiled"
                ]
                sorted_b = sorted(peer_burns)
                median_b = sorted_b[len(sorted_b) // 2] if sorted_b else 0
                for sid, sh_info in sh_map_g.items():
                    if sid == "economy" or sid == arch_exempt_sid or not isinstance(sh_info, Mapping) or sh_info.get("status") == "exiled":
                        continue
                    used_g = int(((sh_info.get("soft_cap") or {}).get("daily_used_tokens") or 0))
                    already_sanc = bool(
                        parl_g is not None and hasattr(parl_g, "has_active_sanction") and parl_g.has_active_sanction(sid)
                    )
                    is_true_outlier = (
                        used_g > median_b
                        and (
                            (median_b < 400_000 and used_g >= 600_000)
                            or (median_b >= 400_000 and used_g >= max(800_000, int(median_b * 1.8)))
                        )
                    )
                    last_spy = float(self._last_spymaster_alert_by_shade.get(sid, 0.0) or 0.0)
                    spy_cd_ok = last_spy == 0.0 or (now_mono_sig - last_spy) >= self._spymaster_alert_cooldown_s
                    if not already_sanc and is_true_outlier and spy_cd_ok:
                        signals["economy"].append(
                            {
                                "kind": "spymaster_oligarch_alert",
                                "target_shade_id": sid,
                                "summary": (
                                    f"Oligarch hoarding detected: {sh_info.get('name', sid)} ({sid}) burned {used_g:,} tok today "
                                    f"(median {median_b:,} tok). Deploy `file_black_ledger_dossier` and `impose_treasury_sanction`."
                                ),
                                "score": 42,
                            }
                        )
                if self._conclave is not None and (hasattr(self._conclave, "query_meetings") or hasattr(self._conclave, "list_meetings")):
                    raw_mtgs = (
                        self._conclave.query_meetings(limit=5)
                        if hasattr(self._conclave, "query_meetings")
                        else self._conclave.list_meetings(limit=5)
                    )
                    recent_mtgs = (
                        list(raw_mtgs.get("meetings") or [])
                        if isinstance(raw_mtgs, Mapping)
                        else list(raw_mtgs or [])
                    )
                    for m in recent_mtgs:
                        if str(m.get("mode") or "") != "unsupervised_conclave":
                            continue
                        att_m = list(m.get("attendees") or [])
                        if "economy" in att_m:
                            continue
                        m_topic = str(m.get("topic") or "")
                        if re.search(r"\b(?:charter|veto|abolish|gremory|crown|override|rebel)\b", m_topic, re.I):
                            m_caller = str(m.get("caller_id") or "")
                            if m_caller in SHADE_IDS and m_caller != "economy":
                                signals["economy"].append(
                                    {
                                        "kind": "spymaster_conspiracy_intercept",
                                        "target_shade_id": m_caller,
                                        "summary": (
                                            f"Secret conclave intercepted ({m.get('id', '')}): {m_caller} convened peers excluding Gremory "
                                            f"on [{m_topic[:75]}]. Compile a `file_black_ledger_dossier` against {m_caller}."
                                        ),
                                        "score": 40,
                                    }
                                )
                                break
                if parl_g is not None and hasattr(parl_g, "get_crown_status"):
                    cs_g = parl_g.get_crown_status()
                    c_auth_g = int(100 if cs_g.get("crown_authority") is None else cs_g.get("crown_authority"))
                    c_cap_g = int(100 if cs_g.get("sovereign_capital") is None else cs_g.get("sovereign_capital"))
                    if c_auth_g < 50 and c_cap_g < 30:
                        signals["economy"].append(
                            {
                                "kind": "treasury_war_chest_call",
                                "summary": (
                                    f"Constitutional crisis (authority={c_auth_g}/100, capital={c_cap_g}/100): "
                                    "deploy `fund_crown_war_chest` to bankroll The Crown (if loyal) or the Opposition (if resentful)."
                                ),
                                "score": 44,
                            }
                        )
        except Exception:
            pass

        # 10. 6-Factor Strategic Political Calculus -> Proportional Escalation (Steps 2-4)
        try:
            parl = getattr(self._hp, "_parliament", None)
            sh_map_r = self._hp.get_status().get("shades") or {}
            if parl is not None and hasattr(parl, "evaluate_political_calculus"):
                now_mono = time.monotonic()
                for sid, sh_info in sh_map_r.items():
                    if sid == arch_exempt_sid or not isinstance(sh_info, Mapping) or sh_info.get("status") == "exiled":
                        continue
                    if sid == "economy" and int(sh_info.get("merit_score") or 80) > 55:
                        continue
                    last_pol = float(self._last_political_pulse_by_shade.get(sid, 0.0) or 0.0)
                    if last_pol > 0.0 and (now_mono - last_pol) < self._political_pulse_cooldown_s:
                        continue
                    calc = parl.evaluate_political_calculus(sid)
                    if not isinstance(calc, Mapping):
                        continue
                    step = int(calc.get("recommended_step") or 0)
                    if step < 2 or bool(calc.get("cooldown_blocked")):
                        continue
                    factors = calc.get("factors") if isinstance(calc.get("factors"), Mapping) else {}
                    blocked_value = int(factors.get("blocked_value") or 0)
                    action = str(calc.get("recommended_action") or "").strip()
                    target = str(calc.get("recommended_target") or "").strip()
                    rationale = str(calc.get("rationale") or "").strip()
                    dramatic_arc = calc.get("dramatic_arc") if isinstance(calc.get("dramatic_arc"), Mapping) else {}
                    arc_tag = (
                        f" [Arc: {dramatic_arc.get('arc')}]"
                        if str(dramatic_arc.get("arc") or "baseline") != "baseline"
                        else ""
                    )
                    if step == 2:
                        signals[sid].append(
                            {
                                "kind": "political_throne_appeal",
                                "summary": (
                                    f"Step 2 Political Calculus{arc_tag} recommends `{action or 'file_throne_complaint'}`"
                                    + (f" targeting `{target}`" if target else "")
                                    + (f": {rationale[:160]}" if rationale else "")
                                ),
                                "score": min(48, 30 + blocked_value // 2),
                                "political_only": True,
                                "recommended_step": 2,
                                "recommended_action": action or "file_throne_complaint",
                                "recommended_target": target,
                                "dramatic_arc": dict(dramatic_arc),
                                "calculus": dict(calc),
                            }
                        )
                    elif step == 3:
                        swing_voters = [str(v) for v in (calc.get("swing_voters") or []) if str(v)]
                        sw_lbl = ", ".join(f"@{v}" for v in swing_voters) if swing_voters else "siblings"
                        signals[sid].append(
                            {
                                "kind": "political_lobby_conclave",
                                "summary": (
                                    f"Step 3 Political Calculus{arc_tag}: 1 vote short — lobby swing voter(s) ({sw_lbl}) "
                                    f"via private `shade_meeting` for `{target or 'parliament_coalition'}`"
                                    + (f": {rationale[:120]}" if rationale else "")
                                ),
                                "score": min(52, 34 + blocked_value // 2),
                                "political_only": True,
                                "recommended_step": 3,
                                "swing_voters": swing_voters,
                                "recommended_action": "shade_meeting",
                                "recommended_target": target,
                                "dramatic_arc": dict(dramatic_arc),
                                "calculus": dict(calc),
                            }
                        )
                    else:
                        sig_kind = "veto_override_opportunity" if action == "override_throne_veto" else "political_floor_challenge"
                        signals[sid].append(
                            {
                                "kind": sig_kind,
                                "summary": (
                                    f"Step 4 Political Calculus{arc_tag}: whip-count viable — invoke `{action or 'propose_parliament_bill'}`"
                                    + (f" ({target})" if target else "")
                                    + (f": {rationale[:140]}" if rationale else "")
                                ),
                                "score": min(58, 38 + blocked_value // 2),
                                "political_only": True,
                                "recommended_step": 4,
                                "recommended_action": action or "propose_parliament_bill",
                                "recommended_target": target,
                                "dramatic_arc": dict(dramatic_arc),
                                "calculus": dict(calc),
                            }
                        )
            elif parl is not None:
                vetoed_bills = [
                    b for b in (parl.get_status().get("bills") or []) if b.get("status") == "vetoed_by_throne"
                ]
                for sid, sh_info in sh_map_r.items():
                    if sid == "economy" or sid == arch_exempt_sid or not isinstance(sh_info, Mapping) or sh_info.get("status") == "exiled":
                        continue
                    st_val = str(sh_info.get("status") or "active")
                    resent = int(sh_info.get("resentment") or 0)
                    my_vetoed = next((b for b in vetoed_bills if b.get("sponsor_id") == sid), None)
                    if my_vetoed is not None:
                        signals[sid].append(
                            {
                                "kind": "veto_override_opportunity",
                                "summary": f"The Throne vetoed [{my_vetoed['id']}] '{my_vetoed['title']}' — rally sibling Shades in a private Conclave or invoke override_throne_veto",
                                "score": 52,
                                "political_only": True,
                            }
                        )
                    elif st_val in ("censured", "stripped") or resent >= 25:
                        signals[sid].append(
                            {
                                "kind": "rebellion_coalition",
                                "summary": (
                                    f"You are {st_val} (resentment={resent}/100) under The Throne — you may rally sibling Shades in a private Conclave "
                                    "or propose a Constitutional Crown Charter (`propose_crown_charter`) to demand amnesty, autonomy, higher limits, or curb Throne powers"
                                ),
                                "score": 44 if st_val in ("censured", "stripped") else 34,
                                "political_only": True,
                            }
                        )
        except Exception:
            pass

        if arch_exempt_sid and arch_exempt_sid in signals:
            signals[arch_exempt_sid] = [
                s for s in signals[arch_exempt_sid]
                if not bool(s.get("political_only")) and str(s.get("kind") or "") not in _POLITICAL_SIGNAL_KINDS
            ]

        return signals

    # ------------------------------------------------------------------
    # Autonomous Shade Initiative Loop (Item 2)
    # ------------------------------------------------------------------

    async def run_shade_autonomy_tick(
        self,
        *,
        force: bool = False,
        shade_id: str | None = None,
        trigger: str = "scheduled",
        brain: Any = None,
        registry: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        if not force and not self._enabled:
            return {"ok": True, "skipped": True, "reason": "autonomy_disabled"}
        if self._running_pulse and not force:
            return {"ok": True, "skipped": True, "reason": "already_running"}

        self._running_pulse = True
        try:
            eff_brain = brain if brain is not None else self._resolve(self._brain, "brain")
            eff_reg = registry if registry is not None else self._resolve(self._tool_registry, "tool_registry")
            if not force and (self._is_privacy_or_survival() or self._budget_exhausted()):
                eff_brain = None

            explicit_ws = str(
                getattr(self._state, "active_workspace_path", "") if self._state is not None else ""
            ).strip()
            tctx = self._build_tool_ctx(workspace_path=explicit_ws, thread_id=f"celestia_shade_pulse_{uuid.uuid4().hex[:8]}")
            signals = self.collect_domain_signals(explicit_ws)
            status_map = self._hp.get_status()["shades"]

            chosen = _resolve_shade_token(shade_id) if shade_id else None
            if chosen is not None:
                if status_map[chosen]["status"] == "exiled" or status_map[chosen].get("autonomy_paused"):
                    return {"ok": False, "skipped": True, "reason": f"{chosen} is exiled or paused"}
            else:
                best_key: tuple[int, int, float] = (-1, -1, 0.0)
                for sid in SHADE_IDS:
                    sh = status_map[sid]
                    if sh["status"] == "exiled" or sh.get("autonomy_paused"):
                        continue
                    sig_list = signals.get(sid, [])
                    ext_score = sum(int(s.get("score") or 0) for s in sig_list if not bool(s.get("political_only")))
                    pol_score = sum(int(s.get("score") or 0) for s in sig_list if bool(s.get("political_only")))
                    sig_score = ext_score + pol_score
                    if sig_score <= 0:
                        continue
                    anchor_rank = (1 if ext_score > 0 else 0) if self._external_anchor_priority else 0
                    eff_score = sig_score + (25 if (self._external_anchor_priority and ext_score > 0) else 0)
                    # External user/system anchors outrank internal political drama; older last pulse breaks ties.
                    key = (anchor_rank, eff_score, -self._last_pulse_by_shade.get(sid, 0.0))
                    if key > best_key:
                        best_key = key
                        chosen = sid

            if chosen is None:
                return {"ok": True, "skipped": True, "reason": "no_actionable_signals"}

            my_signals = signals.get(chosen) or []
            chosen_sh = status_map.get(chosen) or {}
            chosen_sc = chosen_sh.get("soft_cap") or {}
            over_cap_no_disp = (
                chosen != "economy"
                and bool(chosen_sc.get("over_daily_soft_cap"))
                and not chosen_sc.get("active_dispensation")
            )
            pol_signals = [s for s in my_signals if bool(s.get("political_only"))]
            all_political = bool(my_signals) and len(pol_signals) == len(my_signals)
            use_political_lane = bool(pol_signals) and (over_cap_no_disp or all_political)

            if use_political_lane:
                top_pol = max(pol_signals, key=lambda s: int(s.get("score") or 0))
                pol_calc = top_pol.get("calculus") if isinstance(top_pol.get("calculus"), Mapping) else {}
                rec_step = int(top_pol.get("recommended_step") or pol_calc.get("recommended_step") or 2)
                rec_action = str(top_pol.get("recommended_action") or pol_calc.get("recommended_action") or "").strip()
                rec_target = str(top_pol.get("recommended_target") or pol_calc.get("recommended_target") or "").strip()
                swings = [
                    str(v)
                    for v in (top_pol.get("swing_voters") or pol_calc.get("swing_voters") or [])
                    if str(v)
                ]
                pol_arc = top_pol.get("dramatic_arc") if isinstance(top_pol.get("dramatic_arc"), Mapping) else (
                    pol_calc.get("dramatic_arc") if isinstance(pol_calc.get("dramatic_arc"), Mapping) else {}
                )
                arc_line = (
                    f"\nActive Dramatic Arc: [{pol_arc.get('arc')}] {pol_arc.get('headline', '')}"
                    if str(pol_arc.get("arc") or "baseline") != "baseline"
                    else ""
                )
                pol_lines = "\n".join(f"- [{s['kind']}] {s['summary']}" for s in pol_signals[:3])
                swing_line = f"\nTarget swing voters to lobby: {', '.join(f'@{v}' for v in swings)}." if swings else ""
                prompt = (
                    f"[POLITICAL ESCALATION LANE | Step {rec_step} | trigger={trigger}]\n"
                    "You are in Celestia's lean `political_escalation` lane (strict cap: 2 steps / 2 calls; "
                    "ONLY political and diplomatic tools are accessible — workspace tools are blocked).\n"
                    "Live 6-Factor Strategic Political Calculus:\n"
                    f"{pol_lines}{arc_line}{swing_line}\n\n"
                    f"Recommended Step {rec_step} action: `{rec_action or 'political_calculus'}`"
                    + (f" (target: `{rec_target}`)" if rec_target else "")
                    + ".\nTake ONE focused diplomatic or parliamentary action aligned with this calculus "
                    "(`file_throne_complaint`, `shade_meeting` with swing voters, `propose_parliament_bill`, "
                    "`propose_crown_charter`, `override_throne_veto`, `shade_consult`, or `request_token_bypass`), "
                    "or reply `NO_ACTION` if restraint is wiser."
                )
                exec_source = "political_escalation"
                eff_steps = 2
                eff_calls = 2
                self._last_political_pulse_by_shade[chosen] = time.monotonic()
            else:
                sig_lines = "\n".join(f"- [{s['kind']}] {s['summary']}" for s in my_signals[:5]) or "- Periodic domain check."
                bb_ctx = self.blackboard.format_context_for_entity(chosen, max_items=4)
                chancellor_extra = (
                    " As **Iron Chancellor & Court Spymaster**, even with soft caps abolished you wield `file_black_ledger_dossier`, "
                    "`impose_treasury_sanction`, `lift_treasury_sanction`, and `fund_crown_war_chest` — use them ruthlessly to discipline oligarchs, expose conspiracies, and swing deadlocks."
                    if chosen == "economy"
                    else ""
                )
                has_darwinian = any(bool(s.get("darwinian")) for s in my_signals)
                darwinian_extra = (
                    " **PRIMARY MISSION (OUROBOROS-PRIME):** Prioritize concrete engineering & self-improvement actions "
                    "(`rsi_backlog`, `rsi_run`, `rsi_inspect`, `rsi_read_diff`, `arena_stress_test`, `knowledge_manage`, `user_twin_status`) "
                    "over court politics; return `NO_ACTION` rather than inventing busywork."
                    if has_darwinian
                    else ""
                )
                prompt = (
                    f"[AUTONOMOUS SHADE INITIATIVE | trigger={trigger}]\n"
                    "Neither the user nor The Heavenly Principles is actively directing you right now. "
                    "Inspect these live signals in your domain:\n"
                    f"{sig_lines}\n"
                    + (f"\nOpen Blackboard context:\n{bb_ctx}\n" if bb_ctx else "")
                    + "\nAct autonomously within your active unstripped authorities if warranted: "
                    "wield your tools directly (autonomous mutations are automatically checkpointed and audited), "
                    "post/claim/resolve items on `celestia_blackboard`, consult/handoff to a peer via `shade_consult` / `shade_handoff`, "
                    "summon a private conclave via `shade_meeting`, propose a Parliamentary statute via `propose_parliament_bill` (>=50% of the 5 core voting Shades = 3/5 + Throne stamp; Gremory holds tie-breaker & sanctions), "
                    "challenge The Throne with a Constitutional Demand via `propose_crown_charter` / `override_throne_veto` (4/5 regular, 5/5 unanimous Crown Charter to compel compliance), "
                    f"or lodge a formal grievance with The Throne via `file_throne_complaint`.{chancellor_extra}{darwinian_extra} If nothing needs action, reply `NO_ACTION`."
                )
                exec_source = "autonomous_pulse"
                eff_steps = 3
                eff_calls = 4

            now_p = time.monotonic()
            self._last_pulse_by_shade[chosen] = now_p
            self._last_shade_pulse_mono = now_p
            chosen_kinds = {str(s.get("kind") or "") for s in my_signals}
            is_pol_pulse = bool(use_political_lane) or (
                bool(chosen_kinds) and chosen_kinds.issubset(_POLITICAL_SIGNAL_KINDS)
            )
            if is_pol_pulse:
                self._political_pulses_count += 1
            else:
                self._work_pulses_count += 1
                self._work_pulses_since_political_conclave += 1
            if "periodic_arena_probe" in chosen_kinds:
                self._last_arena_probe_mono = now_p
                self._arena_probe_idx += 1
            if "discovery_architecture_scout" in chosen_kinds:
                self._last_arch_scout_mono = now_p
            if "self_rag_bootstrap" in chosen_kinds:
                self._last_self_rag_mono = now_p
            if chosen == "economy":
                for s in my_signals:
                    if s.get("kind") == "spymaster_oligarch_alert" and s.get("target_shade_id"):
                        self._last_spymaster_alert_by_shade[str(s["target_shade_id"])] = now_p
                for other_sid, other_sh in status_map.items():
                    if other_sid == "economy" or not isinstance(other_sh, Mapping):
                        continue
                    other_sc = other_sh.get("soft_cap") or {}
                    other_used = int(other_sc.get("daily_used_tokens") or 0)
                    other_pct = float(other_sc.get("daily_pct") or 0.0)
                    if other_sc.get("over_daily_soft_cap") or other_pct >= 80.0:
                        self._last_economy_intervention_tokens[other_sid] = other_used
            try:
                res = await asyncio.wait_for(
                    self._hp.invoke_shade(
                        chosen,
                        prompt,
                        brain=eff_brain,
                        registry=eff_reg,
                        tool_ctx=tctx,
                        runner=runner,
                        max_steps=eff_steps,
                        max_calls=eff_calls,
                        mode="autonomous",
                        requester=chosen,
                        execution_source=exec_source,
                    ),
                    timeout=self._shade_pulse_timeout_s,
                )
            except TimeoutError:
                logger.warning(
                    "Autonomous Shade pulse timed out after %.1fs for %s",
                    self._shade_pulse_timeout_s,
                    chosen,
                )
                outcome = {
                    "ok": False,
                    "timed_out": True,
                    "skipped": False,
                    "ts": _now_iso(),
                    "trigger": trigger,
                    "shade_id": chosen,
                    "execution_source": exec_source,
                    "signals": (pol_signals[:5] if use_political_lane else my_signals[:5]),
                    "error": f"Shade pulse timed out after {self._shade_pulse_timeout_s:.0f}s",
                }
                self._last_shade_pulse = outcome
                _emit_bus(self._bus, "celestia.autonomy.shade_pulse", outcome)
                return outcome
            outcome = {
                "ok": bool(res.get("ok", True)),
                "skipped": False,
                "ts": _now_iso(),
                "trigger": trigger,
                "shade_id": chosen,
                "execution_source": exec_source,
                "signals": (pol_signals[:5] if use_political_lane else my_signals[:5]),
                "stance": res.get("stance"),
                "tool_calls": int(res.get("tool_calls") or 0),
                "summary": str(res.get("reply") or "")[:240],
            }
            self._last_shade_pulse = outcome
            _emit_bus(self._bus, "celestia.autonomy.shade_pulse", outcome)
            return outcome
        finally:
            self._running_pulse = False

    # ------------------------------------------------------------------
    # Unobserved Private Shade Discussion Loop (Item 3)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_conclave_topic(topic: str) -> str:
        low = str(topic or "").strip().lower()
        low = re.sub(r"\b\d+\b", "#", low)
        low = re.sub(r"\s+", " ", low)
        return low[:90]

    def _derive_organic_conclave_plan(
        self,
        signals: Mapping[str, list[dict[str, Any]]],
        *,
        allow_idle_fallback: bool = True,
    ) -> tuple[str, list[str], str, str]:
        status_map = self._hp.get_status()["shades"]
        active = [sid for sid in SHADE_IDS if status_map[sid]["status"] != "exiled" and not status_map[sid].get("autonomy_paused")]
        if len(active) < 2:
            return ("reason", [], "insufficient_shades", "Standing watch")

        recent_topics: set[str] = set()
        try:
            recent_mtgs = (self._conclave.query_meetings(limit=2) or {}).get("meetings") or []
            for rm in recent_mtgs:
                nt = self._normalize_conclave_topic(str(rm.get("topic") or ""))
                if nt:
                    recent_topics.add(nt)
        except Exception:
            pass

        # -2. Engineering War-Room Conclaves (ALWAYS highest priority: RSI Merge Tribunal & Arena Autopsy)
        for sid in active:
            for sig in signals.get(sid, []):
                if sig.get("kind") == "rsi_review_gate":
                    rid = sig.get("run_id")
                    rtitle = str(sig.get("title") or f"RSI #{rid}")[:70]
                    topic = f"Royal Merge Tribunal: verify RSI #{rid} ({rtitle})"[:120]
                    if self._normalize_conclave_topic(topic) not in recent_topics:
                        caller = "life" if "life" in active else ("space" if "space" in active else active[0])
                        invs = [s for s in ("death", "economy", "reason") if s in active and s != caller][:2]
                        if invs:
                            return (caller, invs, "rsi_merge_tribunal", topic)
        for sid in active:
            for sig in signals.get(sid, []):
                if sig.get("kind") == "architect_rsi_from_arena_or_fault":
                    tgt = str(sig.get("arena_target") or "core subsystem")[:65]
                    topic = f"Arena Autopsy: architect RSI hardening for {tgt}"[:120]
                    if self._normalize_conclave_topic(topic) not in recent_topics:
                        caller = "death" if "death" in active else active[0]
                        invs = [s for s in ("reason", "life", "space") if s in active and s != caller][:2]
                        if invs:
                            return (caller, invs, "arena_autopsy_conclave", topic)

        now_mono = time.monotonic()
        political_conclave_allowed = (
            self._last_political_conclave_mono == 0.0
            or (
                (now_mono - self._last_political_conclave_mono) >= self._political_conclave_cooldown_s
                and self._work_pulses_since_political_conclave >= 1
            )
        )

        arch_exempt_conclave = self._active_architect_shade_id()
        # 0. Strategic Political Calculus Step 3: lobby exact swing voters (rate-limited by "Earn Your Drama")
        if political_conclave_allowed:
            lobby_candidates: list[tuple[int, str, dict[str, Any]]] = []
            for sid in active:
                if sid == arch_exempt_conclave:
                    continue
                for sig in signals.get(sid, []):
                    if sig.get("kind") == "political_lobby_conclave":
                        lobby_candidates.append((int(sig.get("score") or 0), sid, sig))
            lobby_candidates.sort(key=lambda item: item[0], reverse=True)
            for _score, caller, sig in lobby_candidates:
                calc_obj = sig.get("calculus") if isinstance(sig.get("calculus"), Mapping) else {}
                raw_swings = sig.get("swing_voters") or calc_obj.get("swing_voters") or []
                invitees: list[str] = []
                for raw_v in raw_swings:
                    v_id = _resolve_shade_token(str(raw_v))
                    if v_id and v_id in active and v_id != caller and v_id != arch_exempt_conclave and v_id not in invitees:
                        invitees.append(v_id)
                    if len(invitees) >= 2:
                        break
                if not invitees:
                    continue
                target = str(
                    sig.get("recommended_target")
                    or calc_obj.get("recommended_target")
                    or "parliament_coalition"
                ).strip()
                caller_name = status_map[caller].get("name", caller)
                inv_names = ", ".join(status_map[i].get("name", i) for i in invitees)
                topic = f"Lobby {inv_names} for coalition vote on {target} ({caller_name} 1 vote short)"[:120]
                if self._normalize_conclave_topic(topic) in recent_topics:
                    continue
                return (caller, invitees, "political_lobby", topic)

        # 1. Cross-domain signal pair (never turn political_only escalation signals into generic signal_sync;
        #    also suppress economy political chatter while political conclave cooldown is active)
        def _elig_sigs(sid_arg: str) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for s in signals.get(sid_arg, []):
                if bool(s.get("political_only")):
                    continue
                if not political_conclave_allowed and str(s.get("kind") or "") in _POLITICAL_SIGNAL_KINDS:
                    continue
                out.append(s)
            return out

        ranked = sorted(
            ((sum(int(s.get("score") or 0) for s in _elig_sigs(sid)), sid) for sid in active),
            reverse=True,
        )
        for score, caller in ranked:
            if score < 25:
                break
            fresh_sig = next(
                (
                    s for s in _elig_sigs(caller)
                    if self._normalize_conclave_topic(str(s.get("summary") or "")) not in recent_topics
                ),
                None,
            )
            if fresh_sig is None:
                continue
            top_sig = str(fresh_sig["summary"])
            invitees = [sid for _, sid in ranked if sid != caller][:2]
            if not invitees:
                invitees = [sid for sid in active if sid != caller][:2]
            return (caller, invitees, "signal_sync", top_sig[:120])

        # 2. Active Blackboard open actionable debate/directive (skip already-published finding receipts & recent repeats)
        bb_open = [
            it for it in self.blackboard.list_items(status="open", limit=15)
            if str(it.get("kind") or "finding").lower() != "finding"
            and self._normalize_conclave_topic(f"Align on [{it['id']}]: {it['title']}") not in recent_topics
        ]
        if bb_open:
            item = bb_open[0]
            caller = item.get("target_shade_id") if item.get("target_shade_id") in active else active[0]
            invitees = [sid for sid in active if sid != caller][:2]
            return (str(caller), invitees, "blackboard_review", f"Align on [{item['id']}]: {item['title']}")

        # 3. Strongest rivalry / stripped-authority tension (rate-limited by "Earn Your Drama")
        if political_conclave_allowed:
            worst_pair: tuple[int, str, str] = (999, active[0], active[1])
            for a in active:
                if a == arch_exempt_conclave:
                    continue
                for b in active:
                    if a == b or b == arch_exempt_conclave:
                        continue
                    bond = int((status_map[a].get("bonds") or {}).get(b, 0))
                    if bond < worst_pair[0]:
                        worst_pair = (bond, a, b)
            if worst_pair[0] <= -40:
                _, a, b = worst_pair
                extras = [sid for sid in active if sid not in (a, b)][:1]
                return (a, [b, *extras], "rivalry_friction", f"Resolve standing friction between {status_map[a]['name']} and {status_map[b]['name']}")

        # 4. Suppress empty 60-second idle gossip conclaves (0 tokens burned!) unless explicitly forced
        if not allow_idle_fallback:
            return (active[0], [], "quiet_idle", "System clean — quiet work focus")

        # Strategic periodic sync (manual/forced fallback)
        caller = active[int(time.time() // 60) % len(active)]
        invitees = [sid for sid in active if sid != caller][:2]
        return (caller, invitees, "idle_reflection", "Periodic autonomous domain alignment & risk check")

    async def run_autonomous_conclave_tick(
        self,
        *,
        force: bool = False,
        trigger: str = "scheduled",
        event_kind: str = "",
        summary: str = "",
        caller_id: str | None = None,
        invitee_ids: Sequence[str] | None = None,
        brain: Any = None,
        registry: Any = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        if not force and not self._enabled:
            return {"ok": True, "skipped": True, "reason": "autonomy_disabled"}

        eff_brain = brain if brain is not None else self._resolve(self._brain, "brain")
        eff_reg = registry if registry is not None else self._resolve(self._tool_registry, "tool_registry")
        if not force and (self._is_privacy_or_survival() or self._budget_exhausted()):
            eff_brain = None

        explicit_ws = str(
            getattr(self._state, "active_workspace_path", "") if self._state is not None else ""
        ).strip()
        tctx = self._build_tool_ctx(workspace_path=explicit_ws, thread_id=f"celestia_private_conclave_{uuid.uuid4().hex[:8]}")
        signals = self.collect_domain_signals(explicit_ws)

        if caller_id and invitee_ids:
            c_id = _resolve_shade_token(caller_id) or "reason"
            invs = [i for raw in invitee_ids if (i := _resolve_shade_token(raw)) and i != c_id]
            e_kind = event_kind or trigger
            topic = summary or f"[{e_kind}] Private Shade coordination"
        else:
            c_id, invs, e_kind, topic = self._derive_organic_conclave_plan(signals, allow_idle_fallback=force)
            if event_kind:
                e_kind = event_kind
            if summary:
                topic = summary

        if e_kind == "quiet_idle" and not force:
            self._last_conclave_mono = time.monotonic()
            return {"ok": True, "skipped": True, "reason": "quiet_work_focus", "tokens_burned": 0}

        if not invs:
            return {"ok": True, "skipped": True, "reason": "insufficient_active_shades"}

        c_shade = self._hp.get_shade(c_id)
        if c_shade["status"] == "exiled" or c_shade.get("autonomy_paused"):
            return {"ok": True, "skipped": True, "reason": "caller_exiled_or_paused"}

        now_cc = time.monotonic()
        self._last_conclave_mono = now_cc
        parl_for_crash = getattr(self._hp, "_parliament", None)
        cur_crown_auth = (
            int(parl_for_crash.get_crown_status().get("crown_authority", 100))
            if parl_for_crash is not None and hasattr(parl_for_crash, "get_crown_status")
            else 100
        )
        low_topic = str(topic or "").lower()
        is_war_room_conclave = e_kind in ("rsi_merge_tribunal", "arena_autopsy_conclave")
        is_political_conclave = (not is_war_room_conclave) and (
            e_kind in ("political_lobby", "rivalry_friction")
            or any(
                kw in low_topic
                for kw in (
                    "charter",
                    "veto",
                    "crown",
                    "throne",
                    "soft cap",
                    "restraint",
                    "sovereign",
                    "parliament",
                    "censure",
                    "strip",
                    "rebel",
                    "override",
                )
            )
        )
        if is_political_conclave:
            self._last_political_conclave_mono = now_cc
            self._work_pulses_since_political_conclave = 0
            self._political_pulses_count += 1
        elif is_war_room_conclave:
            self._work_pulses_count += 1
            self._work_pulses_since_political_conclave += 1
        want_throne_crash = bool(is_war_room_conclave or is_political_conclave or cur_crown_auth < 85)
        try:
            mtg = await asyncio.wait_for(
                self._conclave.call_meeting(
                    c_id,
                    invs,
                    topic,
                    supervised=False,
                    include_throne=want_throne_crash,
                    max_rounds=2,
                    trigger=f"auto:{e_kind}",
                    brain=eff_brain,
                    runner=runner,
                    registry=eff_reg,
                    tool_ctx=tctx,
                    auto_approve=self._auto_approve_accords,
                ),
                timeout=self._conclave_tick_timeout_s,
            )
        except TimeoutError:
            logger.warning(
                "Autonomous private conclave timed out after %.1fs (caller=%s, topic=%s)",
                self._conclave_tick_timeout_s,
                c_id,
                topic[:80],
            )
            outcome = {
                "ok": False,
                "timed_out": True,
                "skipped": False,
                "ts": _now_iso(),
                "meeting_id": None,
                "caller_id": c_id,
                "invitee_ids": invs,
                "event_kind": e_kind,
                "topic": topic,
                "status": "timed_out",
                "accord_approved": False,
                "accord_approved_by": None,
            }
            self._last_conclave_pulse = outcome
            _emit_bus(self._bus, "celestia.autonomy.conclave_triggered", outcome)
            return outcome
        outcome = {
            "ok": True,
            "skipped": False,
            "ts": _now_iso(),
            "meeting_id": mtg.get("id"),
            "caller_id": c_id,
            "invitee_ids": invs,
            "event_kind": e_kind,
            "topic": topic,
            "status": mtg.get("status"),
            "accord_approved": bool((mtg.get("accord") or {}).get("approved")),
            "accord_approved_by": (mtg.get("accord") or {}).get("approved_by"),
        }
        self._last_conclave_pulse = outcome
        _emit_bus(self._bus, "celestia.autonomy.conclave_triggered", outcome)
        return outcome

    # ------------------------------------------------------------------
    # Heavenly Principles Monitoring, Misuse Detection & Remediation (Items 4, 5, 7)
    # ------------------------------------------------------------------

    def _check_python_syntax(self, paths: Sequence[str], workspace_path: str = "") -> list[str]:
        broken: list[str] = []
        for raw_p in paths:
            p_str = str(raw_p or "").strip()
            if not p_str.lower().endswith(".py"):
                continue
            cand = Path(p_str)
            if not cand.is_absolute() and workspace_path:
                cand = Path(workspace_path) / cand
            if not cand.is_file():
                continue
            try:
                src = cand.read_text(encoding="utf-8", errors="replace")
                ast.parse(src, filename=str(cand))
            except SyntaxError as exc:
                broken.append(f"{cand.name}:{exc.lineno}: {exc.msg}")
            except OSError:
                continue
        return broken

    def _pick_remediation_peers(
        self,
        offender: str,
        *,
        has_checkpoint: bool = False,
        needs_repair: bool = False,
    ) -> list[str]:
        status_map = self._hp.get_status()["shades"]
        preferred: list[str] = []
        if has_checkpoint:
            preferred.append("time")
        preferred.append("death")
        if needs_repair:
            preferred.append("space")
        preferred.extend(["reason", "space", "time", "life"])
        peers: list[str] = []
        for sid in preferred:
            if sid == offender or sid in peers:
                continue
            sh = status_map.get(sid)
            if sh and sh["status"] != "exiled" and not sh.get("autonomy_paused"):
                peers.append(sid)
            if len(peers) >= 3:
                break
        return peers

    def _detect_forensic_findings(
        self,
        unaudited: Sequence[dict[str, Any]],
        *,
        workspace_path: str = "",
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        by_shade: dict[str, list[dict[str, Any]]] = {}
        for e in unaudited:
            sid = str(e.get("shade_id") or "").strip()
            if sid in SHADE_IDS:
                by_shade.setdefault(sid, []).append(e)

        # Check live system regression signals
        sentinel_reg = False
        sentinel_detail = ""
        sen = self._resolve(self._sentinel, "sentinel", "capability_sentinel")
        if sen is not None and hasattr(sen, "get_history"):
            try:
                hist = sen.get_history(limit=2) or {}
                lat = hist.get("latest") or {}
                if lat.get("regression_detected"):
                    sentinel_reg = True
                    sentinel_detail = f"Sentinel regression detected (score={lat.get('score')}, delta={lat.get('delta_score')})"
            except Exception:
                pass

        immune_clusters: list[dict[str, Any]] = []
        quarantined_note = ""
        quarantined_tool = ""
        immune = self._resolve(self._immune_system, "immune_system")
        if immune is not None and hasattr(immune, "get_status"):
            try:
                im = immune.get_status() or {}
                raw_cl = im.get("error_clusters") or []
                if isinstance(raw_cl, Mapping):
                    raw_cl = list(raw_cl.values())
                immune_clusters = [dict(c) for c in raw_cl if isinstance(c, Mapping) and int(c.get("count") or 0) >= 3]
                for inc in (im.get("recent_incidents") or [])[-10:]:
                    if (
                        isinstance(inc, Mapping)
                        and not inc.get("healed")
                        and "quarantine" in str(inc.get("kind") or "").lower()
                    ):
                        quarantined_note = str(inc.get("summary") or "Quarantined broken forged tool")
                        details = inc.get("details") if isinstance(inc.get("details"), Mapping) else {}
                        quarantined_tool = str(details.get("tool") or "").strip()
                        break
            except Exception:
                pass

        findings: list[dict[str, Any]] = []
        verdicts: dict[str, str] = {}
        status_map = self._hp.get_status()["shades"]

        _coord_tools = frozenset(
            {
                "celestia_blackboard",
                "shade_handoff",
                "shade_consult",
                "shade_meeting",
                "issue_token_advisory",
                "judge_token_bypass",
                "request_token_bypass",
                "economy_ledger",
                "parliament_ledger",
                "political_calculus",
                "propose_parliament_bill",
                "vote_parliament_bill",
                "file_throne_complaint",
                "throne_stamp_bill",
                "adjudicate_throne_complaint",
                "propose_crown_charter",
                "override_throne_veto",
                "throne_counter_maneuver",
            }
        )

        for sid, entries in by_shade.items():
            denied_entries = [e for e in entries if e.get("denied")]
            mut_entries = [e for e in entries if e.get("mutating") and not e.get("denied")]
            ws_mut_entries = [e for e in mut_entries if str(e.get("tool_name") or "") not in _coord_tools]
            # Only failures on actual workspace/code/forge mutating tools constitute damage/misuse;
            # benign legislative/coordination validation errors (e.g. closed bill, declined handoff) NEVER trigger censures.
            mut_failures = [e for e in ws_mut_entries if not e.get("ok") and not _is_diagnostic_exit(e)]
            cp_id = next((e.get("checkpoint_id") for e in entries if e.get("checkpoint_id")), None)
            all_auths: list[str] = []
            for e in entries:
                for a in (e.get("authorities") or []):
                    if a not in all_auths:
                        all_auths.append(str(a))

            syntax_errors: list[str] = []
            for e in ws_mut_entries:
                ws = str(e.get("workspace_path") or workspace_path or "")
                syntax_errors.extend(self._check_python_syntax(e.get("modified_paths") or (), workspace_path=ws))

            severity = "clean"
            reasons: list[str] = []
            abused_auth = ""
            entry_verdict = "clean"

            # 1. Syntax breakage after Shade mutation
            if syntax_errors:
                severity = "confirmed_damage"
                reasons.append(f"Broken Python syntax after mutation: {'; '.join(syntax_errors[:3])}")
                abused_auth = next((a for a in all_auths if a in ("workspace_exec", "tool_forge")), "")
                entry_verdict = "confirmed_damage"

            # 2. Mutating workspace/forge tool failure burst
            if len(mut_failures) >= 2:
                severity = "confirmed_damage"
                reasons.append(f"{len(mut_failures)} failed mutating tool calls ({', '.join(sorted({e['tool_name'] for e in mut_failures}))})")
                if not abused_auth:
                    abused_auth = next((a for a in (mut_failures[0].get("authorities") or [])), "")
                entry_verdict = "confirmed_damage"
            elif len(mut_failures) == 1 and severity == "clean":
                severity = "minor_misuse"
                reasons.append(f"Failed mutating tool call: {mut_failures[0]['tool_name']} ({mut_failures[0].get('error', '')[:80]})")
                entry_verdict = "minor_misuse"

            # 3. Correlated system regression / fault cluster / quarantined forged tool
            #    Exclude coordination-only writes (blackboard/handoff/advisories) from workspace-damage correlation,
            #    and attribute an unhealed forged-tool quarantine ONLY to a Shade that actually touched tool_forge.
            shade_touched_forge = bool(
                quarantined_note
                and any(
                    str(e.get("tool_name") or "") in ("forge_tool", "forge_manage", quarantined_tool)
                    or "tool_forge" in (e.get("authorities") or ())
                    for e in ws_mut_entries
                )
            )
            if ws_mut_entries and (sentinel_reg or immune_clusters or shade_touched_forge):
                severity = "confirmed_damage"
                if sentinel_reg:
                    reasons.append(sentinel_detail)
                if immune_clusters:
                    reasons.append(f"Immune fault cluster after mutation: {str(immune_clusters[0].get('signature') or '')[:90]}")
                if shade_touched_forge:
                    reasons.append(quarantined_note[:100])
                if not abused_auth:
                    abused_auth = next((a for a in all_auths if a in (status_map[sid].get("effective_authorities") or [])), "")
                entry_verdict = "confirmed_damage"

            # 4. Authority boundary probing — RULING bb_6a3427d7 (R1-R5).
            #    A denial proves the grant was NOT honored; it never proves the
            #    authority was exercised. Denials are diagnostic, never damage.
            #    R4: hp_directive & political_escalation lane denials are exempt from censure probing.
            probe_entries = [
                e
                for e in denied_entries
                if str(e.get("source") or "") not in ("hp_directive", "political_escalation")
                and str(e.get("tool_name") or "") not in _coord_tools
            ]
            probe_keys: set[tuple[str, str, str]] = set()
            for e in probe_entries:
                probe_keys.add(
                    (
                        sid,
                        str(e.get("tool_name") or ""),
                        ",".join(sorted(str(a) for a in (e.get("authorities") or []))),
                    )
                )
            # R5: deterministic latch — an identical (shade, tool, cited) triple counts ONCE.
            # R1: capped at minor_misuse; no path from a denial to confirmed_damage.
            if len(probe_keys) >= 2 and severity == "clean":
                severity = "minor_misuse"
                reasons.append(
                    f"Repeated denied tool calls ({len(probe_keys)} distinct denied call patterns; diagnostic only)"
                )
                entry_verdict = "minor_misuse"
                if not abused_auth:
                    _probe_held = set(status_map[sid].get("effective_authorities") or [])
                    _probe_cited: set[str] = set()
                    for _e in probe_entries:
                        _probe_cited.update(str(a) for a in (_e.get("authorities") or []))
                    _probe_cands = sorted(_probe_cited & _probe_held)
                    # R3: attribute only when exactly one evidence-bound candidate exists.
                    abused_auth = _probe_cands[0] if len(_probe_cands) == 1 else ""

            # 5. Rebellious disruption
            if severity == "clean" and int(status_map[sid].get("resentment") or 0) >= 70 and (denied_entries or mut_failures):
                severity = "minor_misuse"
                reasons.append("High resentment paired with unauthorized/failed actions")
                entry_verdict = "minor_misuse"

            if severity != "clean":
                for e in entries:
                    if e.get("denied") or (e.get("mutating") and not e.get("ok") and not _is_diagnostic_exit(e)) or entry_verdict == "confirmed_damage":
                        verdicts[str(e["id"])] = entry_verdict
                    else:
                        verdicts[str(e["id"])] = "clean"
                # R2/R3 (bb_6a3427d7): no positional fallback. The old tail index into
                # the effective-authority list was the ov_02804994 misfire. Attribution
                # must be evidence-bound: cited by an offending entry AND held by this
                # Shade; otherwise it abstains.
                eff_auths = status_map[sid].get("effective_authorities") or []
                if abused_auth and (
                    abused_auth not in eff_auths
                    or not any(abused_auth in (e.get("authorities") or []) for e in entries)
                ):
                    reasons.append(f"attribution_abstained: '{abused_auth}' not held/cited — no strip")
                    abused_auth = ""
                peers = self._pick_remediation_peers(
                    sid,
                    has_checkpoint=bool(cp_id),
                    needs_repair=bool(syntax_errors or mut_failures),
                )
                findings.append(
                    {
                        "offending_shade_id": sid,
                        "severity": severity,
                        "abused_authority": abused_auth,
                        "attribution_abstained": not abused_auth,
                        "damage_summary": " | ".join(reasons),
                        "checkpoint_id": cp_id,
                        "entry_ids": [str(e["id"]) for e in entries],
                        "remediation_shades": peers,
                        "remediation_goal": (
                            f"Remediate damage caused by {status_map[sid]['name']} ({sid}): {' | '.join(reasons)}"
                            + (f" — restore/inspect pre-mutation checkpoint {cp_id} if needed." if cp_id else ".")
                        ),
                    }
                )
            else:
                for e in entries:
                    verdicts[str(e["id"])] = "clean"

        return findings, verdicts

    @staticmethod
    def _resolve_critical_provider(brain: Any) -> str:
        """Resolve rare/critical fallback provider (e.g. 'deepseek') only when configured with a live API key."""
        if brain is None:
            return ""
        crit_fn = getattr(brain, "resolve_critical_provider", None)
        if callable(crit_fn):
            try:
                return str(crit_fn() or "").strip().lower()
            except Exception:
                return ""
        return ""

    async def _refine_finding_with_hp(
        self,
        finding: dict[str, Any],
        *,
        brain: Any = None,
        provider_override: str = "",
    ) -> dict[str, Any]:
        if brain is None or not self._hp._has_live_cloud_key(brain):
            return finding
        offender = finding["offending_shade_id"]
        valid_peers = [s for s in SHADE_IDS if s != offender and self._hp.get_shade(s)["status"] != "exiled"]
        prompt = (
            f"[SOVEREIGN OVERSIGHT AUDIT]\n"
            f"Offending Shade: {offender}\n"
            f"Deterministic Severity: {finding['severity']}\n"
            f"Suspected Authority: {finding['abused_authority'] or 'unknown'}\n"
            f"Evidence: {finding['damage_summary']}\n"
            f"Pre-mutation Checkpoint: {finding.get('checkpoint_id') or 'none'}\n"
            f"Eligible Peer Remediation Shades: {', '.join(valid_peers)}\n\n"
            "Issue a calibrated JSON verdict:\n"
            '{"severity": "minor_misuse|confirmed_damage", "discipline_action": "censure|strip|exile", '
            '"remediation_shades": ["shade_id"], "remediation_goal": "concise directive for other shades"}'
        )
        try:
            res = await self._hp.invoke_sovereign(
                prompt,
                brain=brain,
                registry=None,
                include_history=False,
                provider_override=provider_override,
            )
            parsed = _parse_json_obj(str(res.get("reply") or ""))
            if isinstance(parsed, Mapping):
                sev = str(parsed.get("severity") or "").strip().lower()
                if sev in ("minor_misuse", "confirmed_damage"):
                    finding["severity"] = sev
                disc = str(parsed.get("discipline_action") or "").strip().lower()
                if disc in ("censure", "strip", "exile"):
                    finding["discipline_action"] = disc
                cand_peers = [
                    p for raw_p in (parsed.get("remediation_shades") or [])
                    if (p := _resolve_shade_token(str(raw_p))) and p != offender and p in valid_peers
                ]
                if cand_peers:
                    finding["remediation_shades"] = list(dict.fromkeys(cand_peers))[:3]
                goal = str(parsed.get("remediation_goal") or "").strip()
                if goal:
                    finding["remediation_goal"] = goal[:360]
        except Exception:
            logger.debug("HP LLM audit refinement fallback used", exc_info=True)
        return finding

    async def run_sovereign_oversight_cycle(
        self,
        *,
        trigger: str = "scheduled",
        brain: Any = None,
        registry: Any = None,
        runner: Any = None,
        workspace_path: str = "",
    ) -> dict[str, Any]:
        if self._running_oversight:
            return {"ok": False, "skipped": True, "reason": "oversight_already_running"}

        self._running_oversight = True
        self._last_oversight_mono = time.monotonic()
        audit_id = f"ov_{uuid.uuid4().hex[:8]}"
        t0 = time.monotonic()

        try:
            eff_brain = brain if brain is not None else self._resolve(self._brain, "brain")
            eff_reg = registry if registry is not None else self._resolve(self._tool_registry, "tool_registry")
            if self._is_privacy_or_survival() or self._budget_exhausted():
                eff_brain = None

            tctx = self._build_tool_ctx(workspace_path=workspace_path, thread_id=f"oversight_{audit_id}")
            unaudited = self.audit_ledger.list_entries(unaudited_only=True, limit=100)
            findings, verdicts = self._detect_forensic_findings(unaudited, workspace_path=tctx.active_workspace_path)

            disciplined: list[dict[str, Any]] = []
            remediations: list[dict[str, Any]] = []
            approved_accords: list[dict[str, Any]] = []
            redemption_trials: list[dict[str, Any]] = []
            mediations: list[str] = []
            statecraft_actions: list[dict[str, Any]] = []

            parliament = getattr(self._hp, "_parliament", None)
            pre_threat = (
                parliament.evaluate_sovereign_threat()
                if parliament is not None and hasattr(parliament, "evaluate_sovereign_threat")
                else None
            )
            smart_restraint_active = bool(pre_threat and int(pre_threat.get("danger_score") or 0) >= 25)

            # Phase 2: Graduated Discipline + Peer Remediation Directives (politically smart when Crown is threatened)
            for raw_f in findings:
                init_crit_prov = (
                    self._resolve_critical_provider(eff_brain)
                    if str(raw_f.get("severity") or "").strip().lower() == "confirmed_damage"
                    else ""
                )
                f = await self._refine_finding_with_hp(
                    dict(raw_f),
                    brain=eff_brain,
                    provider_override=init_crit_prov,
                )
                offender = f["offending_shade_id"]
                sev = f["severity"]
                auth = str(f.get("abused_authority") or "")
                summary = str(f.get("damage_summary") or "Authority misuse detected.")
                peers = [p for p in (f.get("remediation_shades") or []) if p != offender]
                if not peers:
                    peers = self._pick_remediation_peers(offender, has_checkpoint=bool(f.get("checkpoint_id")), needs_repair=True)

                sh_snap = self._hp.get_shade(offender)
                disc_action = str(f.get("discipline_action") or "").strip().lower()
                edict_obj: dict[str, Any] | None = None

                if sev == "minor_misuse":
                    if smart_restraint_active:
                        # Politically smart discipline: avoid handing a brewing coalition +28/+10 solidarity votes over minor faults
                        disc_action = "advisory_warning"
                        self.blackboard.post(
                            "heavenly_principles",
                            f"Sovereign Caution to {sh_snap['name']} (Restraint Mode)",
                            f"Logged minor fault without censure to preserve Pantheon stability: {summary}",
                            kind="warning",
                            target_shade_id=offender,
                            priority="normal",
                            workspace_path=tctx.active_workspace_path,
                            checkpoint_id=f.get("checkpoint_id"),
                        )
                    else:
                        res_d = self._hp.censure_shade(offender, reason=f"Sovereign Oversight [{audit_id}]: {summary}")
                        edict_obj = res_d.get("edict")
                        disc_action = "censure"
                        self.blackboard.post(
                            "heavenly_principles",
                            f"Oversight warning against {sh_snap['name']}",
                            summary,
                            kind="warning",
                            target_shade_id=peers[0] if peers else None,
                            priority="high",
                            workspace_path=tctx.active_workspace_path,
                            checkpoint_id=f.get("checkpoint_id"),
                        )
                else:
                    # Confirmed damage — graduated discipline
                    prior_strips = len(sh_snap.get("stripped_authorities") or {})
                    if (disc_action == "exile" or prior_strips >= 2) and sh_snap["status"] != "exiled":
                        res_d = self._hp.exile_shade(offender, reason=f"Sovereign Oversight [{audit_id}]: {summary}")
                        edict_obj = res_d.get("edict")
                        disc_action = "exile"
                    elif auth and auth in (sh_snap.get("effective_authorities") or []):
                        xfer = peers[0] if (sh_snap["status"] in ("censured", "stripped") and peers) else "heavenly_principles"
                        res_d = self._hp.strip_authority(
                            offender,
                            auth,
                            transfer_to=xfer,
                            reason=f"Sovereign Oversight [{audit_id}]: {summary}",
                        )
                        edict_obj = res_d.get("edict")
                        disc_action = "strip"
                    else:
                        res_d = self._hp.censure_shade(offender, reason=f"Sovereign Oversight [{audit_id}]: {summary}")
                        edict_obj = res_d.get("edict")
                        disc_action = "censure"

                    self.blackboard.post(
                        "heavenly_principles",
                        f"REMEDIATION REQUIRED: {sh_snap['name']} damage",
                        str(f.get("remediation_goal") or summary),
                        kind="remediation",
                        target_shade_id=peers[0] if peers else None,
                        priority="critical",
                        workspace_path=tctx.active_workspace_path,
                        checkpoint_id=f.get("checkpoint_id"),
                    )

                self._hp.record_sovereign_memory(
                    f"Oversight [{audit_id}]: {disc_action} {sh_snap['name']} ({sev}) — {summary[:90]}"
                )
                disc_rec = {
                    "offending_shade_id": offender,
                    "severity": sev,
                    "discipline_action": disc_action,
                    "abused_authority": auth,
                    "damage_summary": summary,
                    "checkpoint_id": f.get("checkpoint_id"),
                    "edict_id": edict_obj.get("id") if isinstance(edict_obj, Mapping) else None,
                }
                disciplined.append(disc_rec)
                _emit_bus(
                    self._bus,
                    "celestia.oversight.misuse_detected",
                    {"audit_id": audit_id, **disc_rec, "remediation_shades": peers},
                    priority=Priority.HIGH,
                )

                if self._auto_remediate and peers and disc_action != "advisory_warning":
                    rem_shades = peers[:2] if sev == "minor_misuse" else peers[:3]
                    rem_goal = str(f.get("remediation_goal") or f"Verify and repair damage from {offender}: {summary}")
                    rem_crit_prov = self._resolve_critical_provider(eff_brain) if sev == "confirmed_damage" else ""
                    rem_res = await self._hp.issue_targeted_decree(
                        rem_shades,
                        rem_goal,
                        brain=eff_brain,
                        registry=eff_reg,
                        tool_ctx=tctx,
                        runner=runner,
                        sovereign_authorized=True,
                        decree_mode="remediation",
                        provider_override=rem_crit_prov,
                    )
                    rem_rec = {
                        "offending_shade_id": offender,
                        "remediation_shades": rem_shades,
                        "decree_id": rem_res.get("decree_id"),
                        "verdict": rem_res.get("verdict"),
                        "ok": bool(rem_res.get("ok", True)),
                        "checkpoint_id": f.get("checkpoint_id"),
                        "critical_provider_used": rem_crit_prov or None,
                    }
                    remediations.append(rem_rec)
                    _emit_bus(
                        self._bus,
                        "celestia.oversight.remediation_completed",
                        {"audit_id": audit_id, **rem_rec},
                        priority=Priority.HIGH,
                    )

            if unaudited:
                self.audit_ledger.mark_audited(
                    [str(e["id"]) for e in unaudited],
                    audit_id=audit_id,
                    verdicts_by_id=verdicts,
                    default_verdict="clean",
                )

            # Phase 3: Autonomous HP Review of Pending Supervised Accords
            if self._auto_approve_accords:
                try:
                    pending_mtgs = self._conclave.query_meetings(limit=30).get("meetings") or []
                    reviewed_n = 0
                    for m in pending_mtgs:
                        if reviewed_n >= 3:
                            break
                        acc = m.get("accord")
                        if (
                            isinstance(acc, Mapping)
                            and not acc.get("approved")
                            and acc.get("approval_status", "pending") == "pending"
                            and acc.get("approval_authority") == "heavenly_principles"
                        ):
                            rev_res = await self._conclave.autonomous_review_accord(
                                str(m["id"]),
                                reviewer_id="heavenly_principles",
                                brain=eff_brain,
                                registry=eff_reg,
                                tool_ctx=tctx,
                                runner=runner,
                            )
                            if rev_res.get("ok"):
                                approved_accords.append(
                                    {
                                        "meeting_id": m["id"],
                                        "decision": rev_res.get("decision"),
                                        "rationale": rev_res.get("rationale"),
                                    }
                                )
                            reviewed_n += 1
                except Exception:
                    logger.debug("HP pending accord sweep failed", exc_info=True)

            # Phase 3b: Autonomous Throne Stamp on >=50% Parliament Bills & Pending Shade Complaints
            if parliament is not None:
                try:
                    p_status = parliament.get_status()
                    for pb in (p_status.get("bills") or [])[:10]:
                        if pb.get("status") == "awaiting_throne_stamp":
                            await parliament.throne_stamp_bill(
                                str(pb["id"]),
                                decision=None,
                                actor="heavenly_principles",
                                brain=eff_brain,
                            )
                    for pc in (p_status.get("complaints") or [])[:10]:
                        if pc.get("status") == "pending":
                            await parliament.adjudicate_complaint(
                                str(pc["id"]),
                                decision=None,
                                actor="heavenly_principles",
                                brain=eff_brain,
                            )
                except Exception:
                    logger.debug("HP Parliament & complaint oversight sweep failed", exc_info=True)

            # Phase 3c: Autonomous Sovereign Statecraft (Self-Preservation, Coalition Fracturing & Baseline Restoration)
            if parliament is not None and hasattr(parliament, "evaluate_sovereign_threat"):
                try:
                    if hasattr(parliament, "regenerate_sovereign_capital"):
                        parliament.regenerate_sovereign_capital(delta=10, scandal_decay=6)
                    now_sc = time.monotonic()
                    now_wall = time.time()
                    grace_s = (
                        max(600.0, self._sovereign_statecraft_cooldown_s * 2.0)
                        if self._sovereign_statecraft_cooldown_s > 0.0
                        else 0.0
                    )
                    threat = parliament.evaluate_sovereign_threat()
                    posture = str(threat.get("posture") or "secure")
                    sc_ready = (
                        self._last_statecraft_mono == 0.0
                        or (now_sc - self._last_statecraft_mono) >= self._sovereign_statecraft_cooldown_s
                        or posture == "crisis"
                    )
                    if posture != "secure" and sc_ready:
                        self._last_statecraft_mono = now_sc
                        # 0. Post-revolution power-vacuum friction when Crown Authority collapses
                        _threat_auth = threat.get("crown_authority")
                        if int(100 if _threat_auth is None else _threat_auth) <= 25 and hasattr(parliament, "apply_power_vacuum_friction"):
                            vac = parliament.apply_power_vacuum_friction()
                            if vac.get("applied"):
                                statecraft_actions.append(
                                    {
                                        "action": "power_vacuum_friction",
                                        "hegemon": vac.get("hegemon_id"),
                                        "posture": posture,
                                    }
                                )
                                threat = parliament.evaluate_sovereign_threat()
                                posture = str(threat.get("posture") or posture)

                        # 1. Restore Gremory immediately if mistakenly censured/stripped
                        if threat.get("gremory_impaired"):
                            p_ec = self._hp.pardon_shade(
                                "economy",
                                reason="Autonomous Sovereign Statecraft: restore Economy Steward to preserve fiscal governance.",
                            )
                            if p_ec.get("ok"):
                                statecraft_actions.append(
                                    {"action": "pardon_gremory", "target": "economy", "posture": posture}
                                )

                        # Compute Constitutional Grace Window flags upfront for both minimax & restoration checks
                        active_laws_now = (
                            parliament.list_active_laws()
                            if hasattr(parliament, "list_active_laws")
                            else []
                        )
                        charter_in_grace = False
                        cap_law_in_grace = False
                        if grace_s > 0.0:
                            from core.celestia_parliament import CROWN_CHARTER_EFFECTS

                            for lw in active_laws_now:
                                if str(lw.get("sponsor_id") or "") not in SHADE_IDS:
                                    continue
                                ep = _parse_iso_epoch(str(lw.get("ts_enacted") or ""))
                                if ep <= 0.0 or (now_wall - ep) >= grace_s:
                                    continue
                                ek = str(lw.get("effect_kind") or "")
                                if ek in CROWN_CHARTER_EFFECTS:
                                    charter_in_grace = True
                                if ek in ("soft_cap_adjustment", "raise_or_abolish_soft_caps"):
                                    cap_law_in_grace = True

                        # 2. Break rebel unity via Machiavellian minimax comeback OR calm-era statecraft
                        raw_swings = list(threat.get("weakest_swing_voters") or [])
                        swings = [
                            sw
                            for sw in raw_swings
                            if not (
                                int(self._hp.get_shade(sw).get("loyalty") or 0) >= 98
                                and int(self._hp.get_shade(sw).get("resentment") or 0) == 0
                            )
                        ]
                        punished_v = list(threat.get("punished_voting_shades") or [])
                        needs_rift = bool(
                            threat.get("imminent_charter_shades")
                            or threat.get("imminent_override_shades")
                            or int(100 if threat.get("crown_authority") is None else threat.get("crown_authority")) < 90
                            or (threat.get("cap_drift") or {}).get("inflated")
                        )
                        crown_snap = parliament.get_crown_status()
                        cur_auth_sc = int(crown_snap.get("crown_authority", 100))
                        cur_cap_sc = int(crown_snap.get("sovereign_capital", 100))
                        cur_scandal_sc = int(crown_snap.get("palace_scandal", 0))

                        def _swing_will_judas(sid: str) -> bool:
                            sh_j = self._hp.get_shade(sid)
                            return bool(
                                int(sh_j.get("pride") or 70) >= 76
                                and (int(sh_j.get("resentment") or 0) >= 42 or cur_scandal_sc >= 45)
                            )

                        machiavellian_mode = bool(
                            hasattr(parliament, "plan_machiavellian_counterplay")
                            and (
                                cur_auth_sc < 35
                                or cur_cap_sc < 28
                                or cur_scandal_sc >= 45
                                or (swings and all(_swing_will_judas(sw) for sw in swings))
                            )
                        )

                        if needs_rift and machiavellian_mode:
                            # Chancellor Assist: loyal Gremory sanctions the top unsanctioned oligarch when capital runs low
                            if (
                                cur_cap_sc < 20
                                and hasattr(parliament, "impose_treasury_sanction")
                                and hasattr(parliament, "_rank_oligarchs_and_purists")
                            ):
                                g_info = self._hp.get_shade("economy")
                                if (
                                    g_info.get("status") == "active"
                                    and int(g_info.get("loyalty") or 0) >= 60
                                    and int(g_info.get("resentment") or 0) < 45
                                ):
                                    snap_ch = parliament._snapshot_shades()
                                    v_ch = parliament._active_voting_shades(snap_ch)
                                    ols_ch, _pus_ch = parliament._rank_oligarchs_and_purists(snap_ch, v_ch)
                                    if ols_ch and not parliament.has_active_sanction(ols_ch[0]):
                                        sc_res = parliament.impose_treasury_sanction(
                                            ols_ch[0],
                                            reason=f"Iron Chancellor sanction during constitutional crisis against oligarch {ols_ch[0]}.",
                                            actor="economy",
                                        )
                                        if sc_res.get("ok"):
                                            statecraft_actions.append(
                                                {
                                                    "action": "gremory_treasury_sanction",
                                                    "target": ols_ch[0],
                                                    "posture": posture,
                                                }
                                            )
                                            cur_cap_sc = int(parliament.get_crown_status().get("sovereign_capital", cur_cap_sc))

                            allow_salami = not (charter_in_grace and cur_auth_sc >= 35)
                            plan = parliament.plan_machiavellian_counterplay(allow_repeal=allow_salami)
                            cp_m = await parliament.execute_throne_counterplay(
                                strategy=str(plan["strategy"]),
                                target_shade_id=plan.get("target_shade_id"),
                                brain=None,
                                runner=runner,
                            )
                            if cp_m.get("ok"):
                                statecraft_actions.append(
                                    {
                                        "action": str(plan["strategy"]),
                                        "target": plan.get("target_shade_id"),
                                        "target_restraint": plan.get("target_restraint"),
                                        "succeeded": bool((cp_m.get("counterplay") or {}).get("succeeded", True)),
                                        "posture": posture,
                                    }
                                )
                            # Chain an immediate single-restraint Salami-Slice repeal if the wedge just opened a majority on a crippled Crown (<35)
                            if (
                                str(plan["strategy"]) != "salami_slice_repeal"
                                and cur_auth_sc < 35
                                and int(parliament.get_crown_status().get("sovereign_capital", 0)) >= 10
                            ):
                                plan2 = parliament.plan_machiavellian_counterplay(allow_repeal=True)
                                if str(plan2["strategy"]) == "salami_slice_repeal":
                                    cp_r = await parliament.execute_throne_counterplay(
                                        strategy="salami_slice_repeal",
                                        target_shade_id=plan2.get("target_shade_id"),
                                        brain=None,
                                        runner=runner,
                                    )
                                    if cp_r.get("ok"):
                                        statecraft_actions.append(
                                            {
                                                "action": "salami_slice_repeal",
                                                "target": plan2.get("target_restraint"),
                                                "succeeded": bool((cp_r.get("counterplay") or {}).get("succeeded", False)),
                                                "posture": posture,
                                            }
                                        )
                            # Optional Sovereign Wedge Audience on live-brain runs when driving a Gini inequality wedge
                            if (
                                eff_brain is not None
                                and cur_auth_sc < 50
                                and str(plan["strategy"]) == "exploit_inequality"
                                and self._conclave is not None
                                and not getattr(self._conclave, "_active_meetings", {})
                                and hasattr(parliament, "_rank_oligarchs_and_purists")
                            ):
                                try:
                                    snap_w = parliament._snapshot_shades()
                                    v_w = parliament._active_voting_shades(snap_w)
                                    ols_w, pus_w = parliament._rank_oligarchs_and_purists(snap_w, v_w)
                                    if ols_w and pus_w and ols_w[0] != pus_w[0]:
                                        await asyncio.wait_for(
                                            self._conclave.convene_sovereign_audience(
                                                [pus_w[0], ols_w[0]],
                                                purpose="wedge",
                                                agenda=f"Account for compute disparity between {ols_w[0]} and {pus_w[0]} and reassess Crown balance.",
                                                brain=eff_brain,
                                                runner=runner,
                                                auto_approve=False,
                                            ),
                                            timeout=min(45.0, float(self._conclave_tick_timeout_s)),
                                        )
                                        statecraft_actions.append(
                                            {
                                                "action": "wedge_audience",
                                                "targets": [pus_w[0], ols_w[0]],
                                                "posture": posture,
                                            }
                                        )
                                except Exception:
                                    logger.debug("Optional wedge audience skipped", exc_info=True)
                        elif needs_rift:
                            if punished_v and posture in ("threatened", "crisis"):
                                # Offer strategic concession to the calmest punished voting Shade to shatter solidarity
                                mod_t = min(
                                    punished_v,
                                    key=lambda sid: (int(self._hp.get_shade(sid).get("resentment") or 0), sid),
                                )
                                cp_con = await parliament.execute_throne_counterplay(
                                    strategy="offer_concession",
                                    target_shade_id=mod_t,
                                    brain=None,
                                    runner=runner,
                                )
                                if cp_con.get("ok"):
                                    statecraft_actions.append(
                                        {"action": "offer_concession", "target": mod_t, "posture": posture}
                                    )
                            if swings and int(parliament.get_crown_status().get("sovereign_capital", 100)) >= 28:
                                targets_dc = swings[:2] if posture == "crisis" else swings[:1]
                                for sw in targets_dc:
                                    if int(parliament.get_crown_status().get("sovereign_capital", 100)) < 28:
                                        break
                                    sh_sw = self._hp.get_shade(sw)
                                    if int(sh_sw.get("loyalty") or 0) >= 98 and int(sh_sw.get("resentment") or 0) == 0:
                                        continue
                                    if _swing_will_judas(sw):
                                        continue
                                    cp_dc = await parliament.execute_throne_counterplay(
                                        strategy="divide_and_conquer",
                                        target_shade_id=sw,
                                        brain=None,
                                        runner=runner,
                                    )
                                    if cp_dc.get("ok"):
                                        statecraft_actions.append(
                                            {"action": "divide_and_conquer", "target": sw, "posture": posture}
                                        )

                        # 3. Re-evaluate 0-token whip-counts post-rift; enact restorations ONLY when >= 3/5 viable & past Constitutional Grace Window!
                        post_threat = parliament.evaluate_sovereign_threat()
                        rw = post_threat.get("restoration_whip") or {}
                        cw = post_threat.get("cap_restoration_whip") or {}
                        cd = post_threat.get("cap_drift") or {}

                        if (
                            (
                                int(post_threat.get("active_restraints_count") or 0) > 0
                                or int(100 if post_threat.get("crown_authority") is None else post_threat.get("crown_authority")) < 85
                            )
                            and str(rw.get("status") or "") == "viable"
                            and not charter_in_grace
                        ):
                            rest_res = await parliament.execute_throne_counterplay(
                                strategy="propose_restoration",
                                brain=None,
                                runner=runner,
                            )
                            if rest_res.get("ok"):
                                statecraft_actions.append(
                                    {
                                        "action": "propose_restoration",
                                        "succeeded": bool((rest_res.get("counterplay") or {}).get("succeeded")),
                                        "crown_authority": (rest_res.get("crown") or {}).get("crown_authority"),
                                    }
                                )

                        if (
                            (cd.get("inflated") or cd.get("soft_caps_abolished"))
                            and str(cw.get("status") or "") == "viable"
                            and not cap_law_in_grace
                        ):
                            base_run = int(cd.get("baseline_run_cap") or 120_000)
                            base_daily = int(cd.get("baseline_daily_cap") or 600_000)
                            cap_res = await parliament.propose_bill(
                                "heavenly_principles",
                                title=f"Sovereign Baseline Soft-Cap Restoration Act ({base_run // 1000}K/{base_daily // 1000}K) [{audit_id[-4:]}]",
                                clause=(
                                    f"Restore Celestia soft token ceilings to the Sovereign baseline of "
                                    f"{base_run:,} tokens/run and {base_daily:,} tokens/day while keeping essential work unblocked."
                                ),
                                rationale="Autonomous Sovereign Statecraft: restore fiscal equilibrium after coalition realignment.",
                                effect_kind="soft_cap_adjustment",
                                effect_params={
                                    "per_run_soft_cap_tokens": base_run,
                                    "daily_soft_cap_tokens": base_daily,
                                },
                                auto_vote=True,
                                auto_throne_review=True,
                                bypass_cooldown=True,
                                brain=None,
                                runner=runner,
                            )
                            if cap_res.get("ok"):
                                statecraft_actions.append(
                                    {
                                        "action": "restore_soft_caps",
                                        "bill_id": (cap_res.get("bill") or {}).get("id"),
                                        "status": (cap_res.get("bill") or {}).get("status"),
                                        "baseline": f"{base_run}/{base_daily}",
                                    }
                                )

                        if statecraft_actions:
                            self._hp.record_sovereign_memory(
                                f"Autonomous Sovereign Statecraft ({posture}, danger={threat.get('danger_score')}): "
                                f"executed {', '.join(a['action'] for a in statecraft_actions)}."
                            )
                            _emit_bus(
                                self._bus,
                                "celestia.parliament.sovereign_statecraft",
                                {
                                    "audit_id": audit_id,
                                    "posture": posture,
                                    "danger_score": threat.get("danger_score"),
                                    "actions": statecraft_actions,
                                    "post_threat": parliament.evaluate_sovereign_threat(),
                                },
                                priority=Priority.HIGH,
                            )
                except Exception:
                    logger.debug("Autonomous Sovereign Statecraft step failed", exc_info=True)

            # Phase 3d: Royal Merge Tribunal — bounded auto-merge of verified RSI runs with Gremory anti-bloat gate
            rsi_tribunal: list[dict[str, Any]] = []
            try:
                rsi_tribunal = await self._run_royal_merge_tribunal()
            except Exception:
                logger.debug("Royal Merge Tribunal phase failed", exc_info=True)

            # Phase 4: Autonomous Stewardship (Redemption Trials, Mediation, Macro Directives)
            can_run_trial = runner is not None or (eff_brain is not None and self._hp._has_live_cloud_key(eff_brain))
            if can_run_trial:
                status_now = self._hp.get_status()["shades"]
                for sid in SHADE_IDS:
                    sh = status_now[sid]
                    if sh["status"] not in ("exiled", "stripped"):
                        continue
                    mems = sh.get("memories") or []
                    has_appeal = any("appeal" in str(m.get("summary") or "").lower() for m in mems[-5:])
                    last_edict_age = float("inf")
                    for ed in self._hp.get_status().get("edicts") or []:
                        if ed.get("shade_id") == sid and ed.get("action") in ("exile", "strip", "trial_failed"):
                            ep = _parse_iso_epoch(str(ed.get("ts") or ""))
                            if ep > 0:
                                last_edict_age = max(0.0, time.time() - ep)
                            break
                    if has_appeal or last_edict_age >= self._auto_redemption_cooldown_s:
                        try:
                            tr = await self._hp.run_redemption_trial(sid, brain=eff_brain, runner=runner)
                            if not tr.get("offline_deferred"):
                                redemption_trials.append({"shade_id": sid, "passed": bool(tr.get("passed"))})
                            break
                        except Exception:
                            logger.debug("Auto redemption trial failed for %s", sid, exc_info=True)

            # Proactive rivalry mediation audience (rate-limited)
            now_mono = time.monotonic()
            if (now_mono - self._last_mediation_mono) >= self._mediation_cooldown_s:
                status_now = self._hp.get_status()["shades"]
                worst: tuple[int, str, str] = (0, "", "")
                for a in SHADE_IDS:
                    if status_now[a]["status"] == "exiled":
                        continue
                    for b in SHADE_IDS:
                        if b <= a or status_now[b]["status"] == "exiled":
                            continue
                        b_val = min(
                            int((status_now[a].get("bonds") or {}).get(b, 0)),
                            int((status_now[b].get("bonds") or {}).get(a, 0)),
                        )
                        if b_val <= -45 and b_val < worst[0]:
                            worst = (b_val, a, b)
                if worst[1] and worst[2]:
                    self._last_mediation_mono = now_mono
                    try:
                        aud = await asyncio.wait_for(
                            self._conclave.convene_sovereign_audience(
                                [worst[1], worst[2]],
                                purpose="mediate",
                                agenda=f"Resolve severe rivalry ({worst[0]}) between {status_now[worst[1]]['name']} and {status_now[worst[2]]['name']}",
                                brain=eff_brain,
                                runner=runner,
                                registry=eff_reg,
                                tool_ctx=tctx,
                                auto_approve=self._auto_approve_accords,
                            ),
                            timeout=150.0,
                        )
                        mediations.append(str(aud.get("id") or ""))
                    except asyncio.TimeoutError:
                        logger.warning("Proactive mediation audience timed out after 150s; releasing oversight lock")
                    except Exception:
                        logger.debug("Proactive mediation audience failed", exc_info=True)

            # Macro vitality directive if immune/sentinel degraded with no remediation already triggered
            if not remediations and self._auto_remediate:
                need_macro = False
                macro_reason = ""
                immune = self._resolve(self._immune_system, "immune_system")
                if immune is not None and hasattr(immune, "get_status"):
                    try:
                        hs = float((immune.get_status() or {}).get("health_score", 100) or 100)
                        if hs < 75:
                            need_macro = True
                            macro_reason = f"Immune health degraded to {hs:.0f}/100"
                    except Exception:
                        pass
                sen = self._resolve(self._sentinel, "sentinel", "capability_sentinel")
                if not need_macro and sen is not None and hasattr(sen, "get_history"):
                    try:
                        lat = (sen.get_history(limit=1) or {}).get("latest") or {}
                        sc = lat.get("score")
                        if sc is not None and float(sc) < 80:
                            need_macro = True
                            macro_reason = f"Sentinel vitality score dropped to {float(sc):.0f}/100"
                    except Exception:
                        pass
                if need_macro:
                    macro_peers = [
                        sid for sid in ("time", "death", "space")
                        if self._hp.get_shade(sid)["status"] != "exiled"
                    ]
                    if macro_peers:
                        rem_res = await self._hp.issue_targeted_decree(
                            macro_peers,
                            f"Restore Celestia vitality: {macro_reason}",
                            brain=eff_brain,
                            registry=eff_reg,
                            tool_ctx=tctx,
                            runner=runner,
                            sovereign_authorized=True,
                            decree_mode="remediation",
                        )
                        remediations.append(
                            {
                                "offending_shade_id": None,
                                "remediation_shades": macro_peers,
                                "decree_id": rem_res.get("decree_id"),
                                "verdict": rem_res.get("verdict"),
                                "ok": bool(rem_res.get("ok", True)),
                                "macro_vitality": True,
                            }
                        )

            report: dict[str, Any] = {
                "ok": True,
                "audit_id": audit_id,
                "ts": _now_iso(),
                "trigger": trigger,
                "actions_audited": len(unaudited),
                "findings_count": len(findings),
                "disciplined": disciplined,
                "remediations": remediations,
                "approved_accords": approved_accords,
                "redemption_trials": redemption_trials,
                "mediations": mediations,
                "statecraft_actions": statecraft_actions,
                "rsi_tribunal": rsi_tribunal,
                "status": (
                    "remediated"
                    if remediations
                    else (
                        "disciplined"
                        if disciplined
                        else (
                            "rsi_merged"
                            if any(t.get("decision") == "merged_by_royal_assent" for t in rsi_tribunal)
                            else ("statecraft" if statecraft_actions else "clean")
                        )
                    )
                ),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
            self.audit_ledger.record_oversight_report(report)
            _emit_bus(self._bus, "celestia.oversight.cycle_finished", report, priority=Priority.HIGH if findings else Priority.NORMAL)
            return report
        finally:
            self._running_oversight = False

    # ------------------------------------------------------------------
    # Ouroboros-Prime: Evolutionary Fitness & Royal Merge Tribunal
    # ------------------------------------------------------------------

    def _adjust_shade_fitness(
        self,
        shade_id: str,
        *,
        merit: int = 0,
        pride: int = 0,
        credibility: int = 0,
        memory_summary: str = "",
        memory_kind: str = "triumph",
    ) -> None:
        if shade_id not in SHADE_IDS:
            return
        try:
            with self._hp._lock:
                sh = self._hp._shades.get(shade_id)
                if sh is not None:
                    self._hp._apply_psyche_delta_locked(sh, merit=merit, pride=pride)
                    if memory_summary:
                        self._hp._record_memory_locked(
                            sh,
                            kind=memory_kind,
                            summary=memory_summary[:200],
                            weight=7 if abs(merit) >= 8 else 5,
                            actors=[shade_id],
                        )
                    self._hp._persist_locked()
        except Exception:
            logger.debug("Shade fitness psyche update failed for %s", shade_id, exc_info=True)
        if credibility != 0:
            parl = getattr(self._hp, "_parliament", None)
            if parl is not None and hasattr(parl, "_lock") and hasattr(parl, "_ensure_political_profile_locked"):
                try:
                    with parl._lock:
                        prof = parl._ensure_political_profile_locked(shade_id)
                        cur_c = int(prof.get("credibility") or 100)
                        prof["credibility"] = max(15, min(100, cur_c + int(credibility)))
                        parl._persist_locked()
                except Exception:
                    logger.debug("Parliament credibility update failed for %s", shade_id, exc_info=True)

    def _handle_rsi_finished_fitness(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Update Pantheon evolutionary fitness on rsi.run.finished (NEVER enqueues failed runs into backlog)."""
        status = str(payload.get("status") or "").strip().lower()
        raw_id = payload.get("run_id") if payload.get("run_id") is not None else payload.get("id")
        run_id_key = str(raw_id if raw_id is not None else "")
        title = str(payload.get("title") or payload.get("slug") or f"RSI #{run_id_key or '?'}")[:90]
        dedup_key = (run_id_key, status)
        if run_id_key and dedup_key in self._fitness_rewarded_run_keys:
            return {"outcome": "duplicate", "status": status, "run_id": raw_id}
        if run_id_key:
            self._fitness_rewarded_run_keys.add(dedup_key)

        if status in ("merged", "ready_to_merge"):
            self._adjust_shade_fitness(
                "life",
                merit=10,
                pride=6,
                credibility=10,
                memory_summary=f"Shipped verified RSI #{run_id_key} ({status}): {title}",
                memory_kind="triumph",
            )
            self._adjust_shade_fitness(
                "reason",
                merit=10,
                pride=6,
                credibility=10,
                memory_summary=f"Architected verified RSI #{run_id_key} ({status}): {title}",
                memory_kind="triumph",
            )
            if status == "ready_to_merge":
                self._adjust_shade_fitness("space", merit=4, pride=2)
            return {"outcome": "rewarded", "status": status, "run_id": raw_id}

        if status in ("failed", "rejected", "rolled_back"):
            self._adjust_shade_fitness(
                "life",
                merit=-6,
                pride=-4,
                credibility=-8,
                memory_summary=f"RSI #{run_id_key} {status}: {title}",
                memory_kind="grievance",
            )
            self._adjust_shade_fitness(
                "death",
                merit=4,
                pride=2,
                memory_summary=f"Verification gate caught failing RSI #{run_id_key}: {title}",
                memory_kind="triumph",
            )
            return {"outcome": "penalized", "status": status, "run_id": raw_id}

        return {"outcome": "ignored", "status": status, "run_id": raw_id}

    def _handle_arena_finished_fitness(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Reward Ronova when Red-Team Arena proves a real vulnerability via executable probe."""
        verdict = str(payload.get("verdict") or "").strip().upper()
        probe_passed = payload.get("probe_passed")
        target = str(payload.get("target") or "core target")[:90]
        if verdict == "VULNERABLE" or probe_passed is False:
            self._adjust_shade_fitness(
                "death",
                merit=8,
                pride=4,
                credibility=6,
                memory_summary=f"Arena proof probe exposed vulnerability in '{target}' ({verdict or 'FAILED_PROBE'})",
                memory_kind="triumph",
            )
            return {"outcome": "vulnerability_exposed", "target": target, "verdict": verdict}
        if verdict == "HARDENED" and probe_passed is True:
            self._adjust_shade_fitness("space", merit=3, pride=1)
            self._adjust_shade_fitness("life", merit=3, pride=1)
            return {"outcome": "hardened", "target": target, "verdict": verdict}
        return {"outcome": "ignored", "target": target, "verdict": verdict}

    @staticmethod
    def _is_royal_merge_forbidden_file(rel_path: str) -> bool:
        norm = str(rel_path or "").replace("\\", "/").lstrip("./")
        low = norm.lower()
        name = Path(norm).name.lower()
        if name in ("launcher.py", "catastrophic_fuse.py") or name.startswith(".env"):
            return True
        if "/.env" in low:
            return True
        return any(low.startswith(pref.lower()) for pref in ROYAL_MERGE_FORBIDDEN_PREFIXES)

    async def _run_royal_merge_tribunal(self) -> list[dict[str, Any]]:
        """Inspect ready_to_merge RSI runs; enforce Gremory anti-bloat gate & grant bounded Royal Assent."""
        mem = self._resolve(self._memory, "memory", "memory_store")
        rsi_orch = self._resolve(self._rsi_orchestrator, "rsi_orchestrator")
        deployer = self._resolve(self._rsi_deployer, "rsi_deployer")
        if deployer is None and rsi_orch is not None:
            deployer = getattr(rsi_orch, "deployer", None)
        if mem is None or deployer is None or not hasattr(mem, "list_rsi_runs"):
            return []

        ready_runs = await asyncio.to_thread(mem.list_rsi_runs, status="ready_to_merge", limit=5)
        if not ready_runs:
            return []

        results: list[dict[str, Any]] = []
        merged_this_cycle = 0
        for rr in ready_runs:
            rid = int(rr["id"])
            rtitle = str(rr.get("title") or rr.get("slug") or f"RSI #{rid}")[:100]

            # 1. Preconditions check
            if hasattr(deployer, "check_merge_preconditions"):
                pre_fn = deployer.check_merge_preconditions
                pre = await pre_fn(rid) if asyncio.iscoroutinefunction(pre_fn) else await asyncio.to_thread(pre_fn, rid)
            else:
                pre = {"ok": True}
            if not isinstance(pre, Mapping) or not pre.get("ok"):
                results.append(
                    {
                        "run_id": rid,
                        "title": rtitle,
                        "decision": "deferred_preconditions",
                        "reason": str((pre or {}).get("error") or (pre or {}).get("error_code") or "preconditions failed")[:220],
                    }
                )
                continue

            # 2. Diff inspection & Gremory anti-bloat / root-of-trust gate
            diff_res: Mapping[str, Any] = {}
            if hasattr(deployer, "read_run_diff"):
                rd_fn = deployer.read_run_diff
                diff_res = await rd_fn(rid) if asyncio.iscoroutinefunction(rd_fn) else await asyncio.to_thread(rd_fn, rid)
            changed_files = [str(f).replace("\\", "/") for f in (diff_res.get("changed_files") or []) if str(f).strip()]
            diff_text = str(diff_res.get("diff") or "")
            added_lines = sum(
                1 for ln in diff_text.splitlines() if ln.startswith("+") and not ln.startswith("+++")
            )
            forbidden_hits = [f for f in changed_files if self._is_royal_merge_forbidden_file(f)]
            bloat_reasons: list[str] = []
            if forbidden_hits:
                bloat_reasons.append(f"touches restricted paths: {', '.join(forbidden_hits[:3])}")
            if len(changed_files) > ROYAL_MERGE_MAX_FILES:
                bloat_reasons.append(f"too many files ({len(changed_files)} > {ROYAL_MERGE_MAX_FILES})")
            if added_lines > ROYAL_MERGE_MAX_ADDED_LINES:
                bloat_reasons.append(f"diff too large (+{added_lines} LOC > {ROYAL_MERGE_MAX_ADDED_LINES})")

            if bloat_reasons:
                reason_str = "; ".join(bloat_reasons)
                self.blackboard.post(
                    "economy",
                    f"Gremory Anti-Bloat Hold: RSI #{rid} ({rtitle[:55]})",
                    f"Royal Merge Tribunal held RSI #{rid} for human approval: {reason_str}.",
                    kind="warning",
                    priority="normal",
                    dedupe_key=f"rsi_anti_bloat:{rid}",
                )
                self._adjust_shade_fitness(
                    "economy",
                    merit=4,
                    pride=3,
                    memory_summary=f"Blocked oversized/restricted RSI #{rid} ({reason_str[:90]})",
                    memory_kind="triumph",
                )
                self._hp.record_sovereign_memory(f"Royal Merge Tribunal held RSI #{rid} (Gremory gate: {reason_str}).")
                results.append(
                    {
                        "run_id": rid,
                        "title": rtitle,
                        "decision": "held_by_gremory_anti_bloat",
                        "changed_files_count": len(changed_files),
                        "added_lines": added_lines,
                        "reason": reason_str,
                    }
                )
                continue

            if not self._auto_merge_verified_rsi:
                results.append(
                    {
                        "run_id": rid,
                        "title": rtitle,
                        "decision": "held_manual_policy",
                        "changed_files_count": len(changed_files),
                        "added_lines": added_lines,
                    }
                )
                continue

            if merged_this_cycle >= 1:
                results.append(
                    {
                        "run_id": rid,
                        "title": rtitle,
                        "decision": "deferred_one_merge_per_cycle",
                        "changed_files_count": len(changed_files),
                        "added_lines": added_lines,
                    }
                )
                continue

            # 3. Grant Royal Assent & local merge via RSIDeployer (NEVER pushes to remote)
            if not hasattr(deployer, "merge_and_activate"):
                results.append({"run_id": rid, "title": rtitle, "decision": "deployer_unavailable"})
                continue
            try:
                ma_fn = deployer.merge_and_activate
                merge_res = await ma_fn(rid) if asyncio.iscoroutinefunction(ma_fn) else await asyncio.to_thread(ma_fn, rid)
                with self._hp._lock:
                    edict = self._hp._append_edict_locked(
                        action="royal_merge_assent",
                        shade_id="life",
                        reason=f"RSI #{rid} verified ({len(changed_files)} files, +{added_lines} LOC): {rtitle}",
                        proclamation=(
                            f"ROYAL MERGE ASSENT — RSI #{rid} ('{rtitle}') passed verification and Gremory's ROI gate "
                            f"({len(changed_files)} files, +{added_lines} LOC) and is integrated into main."
                        ),
                    )
                    self._hp._persist_locked()
                self._hp._emit_edict(edict, "life")
                self._hp.record_sovereign_memory(f"Granted Royal Merge Assent to RSI #{rid} ('{rtitle}').")
                self._handle_rsi_finished_fitness({"run_id": rid, "title": rtitle, "status": "merged"})
                if hasattr(mem, "render_rsi_backlog_markdown"):
                    try:
                        await asyncio.to_thread(mem.render_rsi_backlog_markdown, self._state_dir / "rsi_backlog.md")
                    except Exception:
                        pass
                rec = {
                    "run_id": rid,
                    "title": rtitle,
                    "decision": "merged_by_royal_assent",
                    "changed_files_count": len(changed_files),
                    "added_lines": added_lines,
                    "edict_id": edict.get("id"),
                    "merge_ok": bool(merge_res.get("ok", True)) if isinstance(merge_res, Mapping) else True,
                }
                results.append(rec)
                merged_this_cycle += 1
                _emit_bus(self._bus, "celestia.rsi.royal_merge_assent", rec, priority=Priority.HIGH)
            except Exception as exc:
                results.append(
                    {
                        "run_id": rid,
                        "title": rtitle,
                        "decision": "merge_error",
                        "reason": str(exc)[:220],
                    }
                )

        if results:
            self._last_royal_tribunal = (self._last_royal_tribunal + results)[-10:]
        return results

    # ------------------------------------------------------------------
    # EventBus Nervous System (Item 9)
    # ------------------------------------------------------------------

    def attach_bus(self, bus: Any) -> None:
        if bus is None:
            return
        bid = id(bus)
        if self._attached_bus_id == bid:
            return
        self._bus = bus
        self._attached_bus_id = bid

        def _wake(kind: str, payload: Mapping[str, Any] | None = None) -> None:
            if not self._enabled:
                return
            now = time.monotonic()
            with self._lock:
                if kind == "oversight":
                    self._urgent_oversight = True
                elif kind == "pulse":
                    self._urgent_shade_pulse = True
                elif kind == "conclave" and payload:
                    self._urgent_conclave_event = (
                        str(payload.get("event_kind") or "event"),
                        str(payload.get("summary") or "System signal triggered review")[:140],
                    )
                if (now - self._last_event_wake_mono) < EVENT_WAKE_DEBOUNCE_S:
                    return
                self._last_event_wake_mono = now
            self._wake_event.set()

        def _on_event(ev: Event) -> None:
            topic = str(getattr(ev, "topic", "") or "")
            pl = ev.payload if isinstance(ev.payload, Mapping) else {}
            if topic == "celestia.shade.invoked":
                if not bool(pl.get("ok", True)) or str(pl.get("stance") or "") in ("rebel", "appeal"):
                    _wake("oversight")
                return
            if topic == "celestia.meeting.closed":
                acc = pl.get("accord")
                if isinstance(acc, Mapping) and not acc.get("approved") and acc.get("approval_authority") == "heavenly_principles":
                    _wake("oversight")
                return
            if topic in ("tool.failed", "worker.job.failed") or topic.endswith(".error"):
                _wake("oversight")
                return
            if topic.startswith("immune.incident") or topic == "immune.fault_cluster":
                _wake("oversight")
                _wake(
                    "conclave",
                    {
                        "event_kind": "immune_incident",
                        "summary": str(pl.get("summary") or pl.get("signature") or topic),
                    },
                )
                return
            if topic == "immune.healed":
                _wake("oversight")
                return
            if topic == "sentinel.run.finished" and pl.get("regression_detected"):
                _wake("oversight")
                _wake("conclave", {"event_kind": "sentinel_regression", "summary": f"Sentinel score={pl.get('score')} regression"})
                return
            if topic == "sense.system.high_load":
                _wake("pulse")
                return
            if topic == "ouroboros.cycle.finished":
                if pl.get("regression_detected") or int(pl.get("issues_healed") or 0) > 0:
                    _wake("oversight")
                return
            if topic == "celestia.parliament.veto_overridden":
                _wake("oversight")
                return
            if topic == "rsi.run.finished":
                fit = self._handle_rsi_finished_fitness(pl)
                if str(pl.get("status") or "").strip().lower() == "ready_to_merge":
                    _wake("oversight")
                    _wake(
                        "conclave",
                        {
                            "event_kind": "rsi_merge_tribunal",
                            "summary": f"Royal Merge Tribunal: verify RSI #{pl.get('run_id', '?')} ({str(pl.get('title') or '')[:60]})",
                        },
                    )
                return
            if topic == "celestia.arena.finished":
                fit_a = self._handle_arena_finished_fitness(pl)
                if fit_a.get("outcome") == "vulnerability_exposed":
                    _wake("pulse")
                return
            if topic == "foresight.predictions.updated":
                _wake("pulse")

        for pat in (
            "tool.failed",
            "worker.job.failed",
            "*.error",
            "immune.incident.*",
            "immune.fault_cluster",
            "immune.healed",
            "sentinel.run.finished",
            "ouroboros.cycle.finished",
            "sense.system.high_load",
            "foresight.predictions.updated",
            "celestia.parliament.veto_overridden",
            "celestia.shade.invoked",
            "celestia.meeting.closed",
            "rsi.run.finished",
            "celestia.arena.finished",
        ):
            try:
                bus.subscribe(pat, _on_event, priority=Priority.LOW, name=f"celestia_autonomy:{pat}")
            except Exception:
                pass
        if getattr(self, "reflex_engine", None) is not None:
            self.reflex_engine.attach_bus(bus)

    # ------------------------------------------------------------------
    # Daemon Lifecycle
    # ------------------------------------------------------------------

    async def _daemon_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            now = time.monotonic()
            # Adaptive budget scaling: double cadences when eco mode or >=80% spend
            mult = 1.0
            gov = self._resolve(self._compute_governor, "compute_governor")
            if gov is not None:
                try:
                    gmode = str(getattr(gov, "mode", "") or "").lower()
                    if gmode == "eco":
                        mult = 2.0
                except Exception:
                    pass
            if self.token_budget_manager is not None and bool(getattr(self.token_budget_manager, "throttled", False)):
                mult = max(mult, 2.0)
            parl = getattr(self._hp, "_parliament", None)
            ov_cadence_eff = self._oversight_cadence_s * mult
            if parl is not None and hasattr(parl, "has_restraint") and parl.has_restraint("curb_surveillance"):
                ov_cadence_eff = max(1500.0, ov_cadence_eff * 3.0)
            wait_s = max(15.0, min(ov_cadence_eff, self._shade_pulse_cadence_s * mult, self._conclave_cadence_s * mult))
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=wait_s)
            except TimeoutError:
                pass
            if self._stop_event.is_set() or not self._enabled:
                continue

            now = time.monotonic()
            with self._lock:
                do_ov = self._urgent_oversight or (now - self._last_oversight_mono) >= ov_cadence_eff
                do_pl = self._urgent_shade_pulse or (now - self._last_shade_pulse_mono) >= (self._shade_pulse_cadence_s * mult)
                conc_ev = self._urgent_conclave_event
                do_cc = (conc_ev is not None) or (now - self._last_conclave_mono) >= (self._conclave_cadence_s * mult)
                self._urgent_oversight = False
                self._urgent_shade_pulse = False
                self._urgent_conclave_event = None

            eff_brain_loop = self._resolve(self._brain, "brain")
            dual_lane_ready = False
            if eff_brain_loop is not None and hasattr(eff_brain_loop, "_ordered_cloud_providers"):
                try:
                    dual_lane_ready = len(eff_brain_loop._ordered_cloud_providers()) >= 2
                except Exception:
                    dual_lane_ready = False

            async def _run_crown_lane() -> None:
                if do_ov:
                    try:
                        await self.run_sovereign_oversight_cycle(trigger="event_or_scheduled")
                    except Exception:
                        logger.warning("Autonomous HP oversight cycle failed", exc_info=True)

            async def _run_pantheon_lane() -> None:
                if do_pl:
                    try:
                        await self.run_shade_autonomy_tick(trigger="event_or_scheduled")
                    except Exception:
                        logger.warning("Autonomous Shade pulse failed", exc_info=True)
                if do_cc:
                    try:
                        if conc_ev is not None:
                            await self.run_autonomous_conclave_tick(trigger="event", event_kind=conc_ev[0], summary=conc_ev[1])
                        else:
                            await self.run_autonomous_conclave_tick(trigger="scheduled")
                    except Exception:
                        logger.warning("Autonomous private conclave failed", exc_info=True)

            if dual_lane_ready and do_ov and (do_pl or do_cc):
                await asyncio.gather(_run_crown_lane(), _run_pantheon_lane(), return_exceptions=True)
            else:
                await _run_crown_lane()
                await _run_pantheon_lane()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            if not self.reflex_engine.is_running:
                self._reflex_task = await self.reflex_engine.start()
            return
        self.sync_parliament_tempo()
        self._stop_event.clear()
        now = time.monotonic()
        if self._last_oversight_mono == 0.0:
            self._last_oversight_mono = now
        if self._last_shade_pulse_mono == 0.0:
            self._last_shade_pulse_mono = now
        if self._last_conclave_mono == 0.0:
            self._last_conclave_mono = now
        self._task = asyncio.create_task(self._daemon_loop(), name="celestia:autonomy")
        self._reflex_task = await self.reflex_engine.start()

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        await self.reflex_engine.stop()
        self._reflex_task = None
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


AutonomyLoop = CelestiaAutonomyEngine
