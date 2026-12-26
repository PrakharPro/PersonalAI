from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Final
import uuid

from core.bus import Event, Priority

logger = logging.getLogger("desktop_friend.celestia_autonomy.blackboard")

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_STATE_DIR = PROJECT_ROOT / "data"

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
_SOFT_CAP_ADVISORY_PREFIX: Final[str] = "Token Soft-Cap Advisory ->"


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
