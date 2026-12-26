"""Event-driven synapse emitting secret-redacted UIA control trees and SoM rescue automations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import logging
import os
import re
import threading
import time
from typing import Any

from core.automations import cron_matches, upsert_proactive_automation_record, upsert_skill_shortcut_record, validate_cron_expr
from core.bus import Event, Priority
from core.security.arena_secret_redactor import PLACEHOLDER_PASSWORD, PLACEHOLDER_SECRET, redact_text
from core.vision_som import UIAElement, enumerate_uia_elements, set_last_som_elements
from plugins.senses.win32_window import FullscreenDecision, FullscreenSnapshot, capture_live_snapshot, evaluate_fullscreen_state, register_snapshot_hook, unregister_snapshot_hook

logger = logging.getLogger(__name__)

_MODAL_CLASSES = ("#32770", "taskdialog", "nuidialog", "credential dialog", "operationstatuswindow", "toastwindow")
_TOAST_KW, _CRASH_KW = ("toast", "notification"), ("crash", "exception", "stopped working", "not responding", "fatal")
_PERM_KW, _ERR_KW = ("access denied", "permission", "credential", "uac", "elevat"), ("error", "failed", "warning", "alert", "connection lost", "retry", "unable to", "cannot")
_DESTRUCTIVE = ("format disk", "format drive", "factory reset", "reset pc", "delete all", "erase", "wipe", "uninstall", "shutdown", "restart now", "permanently delete")
_RESCUE_VERBS = (("try again", 0.55), ("retry", 0.52), ("reconnect", 0.48), ("reload", 0.45), ("repair", 0.44), ("continue", 0.36), ("dismiss", 0.34), ("close", 0.32), ("ok", 0.30), ("allow", 0.28), ("cancel", 0.24), ("details", 0.20))
_CTRL_W = {"Button": 0.35, "Hyperlink": 0.25, "MenuItem": 0.20, "TabItem": 0.12, "CheckBox": 0.10, "Edit": 0.06}
_PW_FIELD_RE = re.compile(r"\b(?:password|passwd|pwd|passphrase)\b", re.IGNORECASE)
_SECRET_FIELD_RE = re.compile(r"\b(?:secret|token|api[_-]?key|apikey|credential|auth)\b", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True, slots=True)
class RedactedUIANode:
    """Single secret-redacted UIA semantic control tree node with rescue scoring."""
    som_id: int; name: str; control_type: str; automation_id: str; value: str
    x: int; y: int; width: int; height: int; center_x: int; center_y: int
    hwnd: int; focused: bool; redacted_fields: tuple[str, ...]; rescue_score: float; is_destructive: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "som_id": self.som_id, "name": self.name, "control_type": self.control_type,
            "automation_id": self.automation_id, "value": self.value,
            "rect": [self.x, self.y, self.width, self.height], "center": [self.center_x, self.center_y],
            "hwnd": self.hwnd, "focused": self.focused, "redacted_fields": list(self.redacted_fields),
            "rescue_score": round(self.rescue_score, 3), "is_destructive": self.is_destructive,
        }


@dataclass(frozen=True, slots=True)
class UIASemanticControlTree:
    """Secret-redacted semantic UIA control tree attached to a Win32 window snapshot."""
    hwnd: int; pid: int; process: str; title: str; class_name: str
    is_blocking_dialog: bool; dialog_kind: str; dialog_reasons: tuple[str, ...]
    is_fullscreen: bool; fullscreen_reason: str; redaction_count: int
    redaction_categories: dict[str, int]; nodes: tuple[RedactedUIANode, ...]
    primary_som_target: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd, "pid": self.pid, "process": self.process, "title": self.title,
            "class_name": self.class_name, "is_blocking_dialog": self.is_blocking_dialog,
            "dialog_kind": self.dialog_kind, "dialog_reasons": list(self.dialog_reasons),
            "is_fullscreen": self.is_fullscreen, "fullscreen_reason": self.fullscreen_reason,
            "redaction_count": self.redaction_count, "redaction_categories": dict(self.redaction_categories),
            "nodes": [n.to_dict() for n in self.nodes], "primary_som_target": self.primary_som_target,
        }


def _rect_area(rect: Any) -> int:
    return 0 if rect is None else max(0, int(rect.right) - int(rect.left)) * max(0, int(rect.bottom) - int(rect.top))


def classify_blocking_dialog(snapshot: FullscreenSnapshot, decision: FullscreenDecision) -> tuple[bool, str, tuple[str, ...]]:
    """Classify whether a window snapshot represents a blocking dialog or error toast."""
    if decision.is_fullscreen:
        return False, "fullscreen_suppressed", (decision.reason,)
    if snapshot.hwnd == 0 or snapshot.is_shell_or_desktop or snapshot.pid == snapshot.own_pid:
        return False, "ignored_window", ("non_target",)

    cls_low = str(snapshot.class_name or "").strip().lower()
    title_low = str(snapshot.title or "").strip().lower()
    is_modal = any(t in cls_low for t in _MODAL_CLASSES)
    is_core = "windows.ui.core.corewindow" in cls_low
    has_toast = any(t in title_low or t in cls_low for t in _TOAST_KW)
    has_crash = any(t in title_low for t in _CRASH_KW)
    has_perm = any(t in title_low for t in _PERM_KW)
    has_err = any(t in title_low for t in _ERR_KW)
    w_area, m_area = _rect_area(snapshot.window_rect), _rect_area(snapshot.monitor_rect)
    is_compact = bool(not snapshot.is_maximized_with_chrome and w_area > 0 and m_area > 0 and w_area < m_area * 0.45)

    reasons = [f"class:{cls_low}"] if is_modal else []
    for flag, label in ((has_toast, "keyword:toast"), (has_crash, "keyword:crash"), (has_perm, "keyword:permission"), (has_err, "keyword:error"), (is_compact, "compact_geometry")):
        if flag:
            reasons.append(label)

    if is_modal or (is_core and (has_toast or has_err or has_crash)) or (is_compact and (has_toast or has_err or has_crash or has_perm)):
        kind = "error_toast" if has_toast else ("crash_dialog" if has_crash else ("permission_dialog" if has_perm else "blocking_dialog"))
        return True, kind, tuple(reasons)
    return False, "normal", ()


def _is_destructive(label: str) -> bool:
    low = str(label or "").strip().lower()
    return bool(low) and any(tok in low for tok in _DESTRUCTIVE)


def _score_node(el: UIAElement, name: str, auto_id: str, destructive: bool) -> float:
    if destructive:
        return -1.0
    score = _CTRL_W.get(el.control_type, 0.04)
    low = f"{name} {auto_id}".lower()
    for verb, weight in _RESCUE_VERBS:
        if re.search(rf"\b{re.escape(verb)}\b", low):
            score += weight
            break
    return round(score + (0.12 if el.focused else 0.0), 3)


def redact_uia_element(el: UIAElement) -> tuple[RedactedUIANode, dict[str, int]]:
    """Redact API keys, Bearer/JWT tokens, .env assignments, and passwords from a UIAElement."""
    stats: dict[str, int] = {}
    redacted_fields: list[str] = []
    raw_name, raw_aid, raw_val = str(el.name or ""), str(el.automation_id or ""), str(el.value or "")
    clean_name = redact_text(raw_name, stats=stats)
    clean_aid = redact_text(raw_aid, stats=stats)
    clean_val = redact_text(raw_val, stats=stats)
    if el.control_type in ("Edit", "Document") and clean_val and not clean_val.startswith("[REDACTED:"):
        hint = f"{raw_name} {raw_aid}"
        if _PW_FIELD_RE.search(hint):
            clean_val = PLACEHOLDER_PASSWORD
            stats["password"] = stats.get("password", 0) + 1
        elif _SECRET_FIELD_RE.search(hint):
            clean_val = PLACEHOLDER_SECRET
            stats["secret"] = stats.get("secret", 0) + 1
    for field_name, before, after in (("name", raw_name, clean_name), ("automation_id", raw_aid, clean_aid), ("value", raw_val, clean_val)):
        if after != before:
            redacted_fields.append(field_name)

    destructive = _is_destructive(clean_name) or _is_destructive(clean_aid)
    node = RedactedUIANode(
        som_id=int(el.som_id), name=clean_name[:120], control_type=str(el.control_type or ""),
        automation_id=clean_aid[:80], value=clean_val[:120], x=int(el.x), y=int(el.y),
        width=int(el.width), height=int(el.height), center_x=int(el.center_x), center_y=int(el.center_y),
        hwnd=int(el.hwnd or 0), focused=bool(el.focused), redacted_fields=tuple(redacted_fields),
        rescue_score=_score_node(el, clean_name, clean_aid, destructive), is_destructive=destructive,
    )
    return node, stats


def build_redacted_uia_control_tree(snapshot: FullscreenSnapshot, elements: Sequence[UIAElement], *, decision: FullscreenDecision | None = None, max_nodes: int = 40) -> UIASemanticControlTree:
    """Build a secret-redacted semantic control tree and cache redacted SoM elements."""
    eff_decision = decision if decision is not None else evaluate_fullscreen_state(snapshot)
    is_blocking, dialog_kind, dialog_reasons = classify_blocking_dialog(snapshot, eff_decision)
    total_stats: dict[str, int] = {}
    clean_title = redact_text(str(snapshot.title or ""), stats=total_stats)
    cap = max(1, min(100, int(max_nodes)))
    nodes: list[RedactedUIANode] = []
    cached_safe: list[UIAElement] = []
    for el in elements:
        if len(nodes) >= cap or el.width <= 0 or el.height <= 0:
            continue
        node, node_stats = redact_uia_element(el)
        for k, v in node_stats.items():
            total_stats[k] = total_stats.get(k, 0) + v
        nodes.append(node)
        cached_safe.append(UIAElement(som_id=node.som_id, name=node.name, control_type=node.control_type, automation_id=node.automation_id, x=node.x, y=node.y, width=node.width, height=node.height, value=node.value, hwnd=node.hwnd, focused=node.focused))
    set_last_som_elements(cached_safe)
    safe = sorted((n for n in nodes if not n.is_destructive and n.rescue_score > 0.0), key=lambda n: (-n.rescue_score, n.som_id))
    return UIASemanticControlTree(
        hwnd=int(snapshot.hwnd or 0), pid=int(snapshot.pid or 0), process=str(snapshot.process or ""),
        title=clean_title[:180], class_name=str(snapshot.class_name or ""), is_blocking_dialog=is_blocking,
        dialog_kind=dialog_kind, dialog_reasons=dialog_reasons, is_fullscreen=bool(eff_decision.is_fullscreen),
        fullscreen_reason=str(eff_decision.reason), redaction_count=sum(total_stats.values()),
        redaction_categories=total_stats, nodes=tuple(nodes),
        primary_som_target=safe[0].to_dict() if safe else None,
    )


class Win32WindowAutomationsSynapse:
    """Event-driven bridge scheduling vision_som rescue automations on blocking desktop dialogs."""

    def __init__(
        self, *, memory: Any = None, bus: Any = None, automation_engine: Any = None,
        snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
        uia_enumerator: Callable[..., Awaitable[list[UIAElement]]] | None = None,
        cron_guard_expr: str = "* * * * *", cooldown_s: float = 30.0, auto_dispatch: bool = True,
        primary_monitor_only: bool = False, bounds_tolerance_px: int = 2, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        ok, err = validate_cron_expr(cron_guard_expr)
        if not ok:
            raise ValueError(err)
        self._memory, self._bus, self._automation_engine = memory, bus, automation_engine
        self._snapshot_provider = snapshot_provider or capture_live_snapshot
        self._uia_enumerator = uia_enumerator or enumerate_uia_elements
        self._cron_guard_expr = cron_guard_expr.strip()
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._auto_dispatch = bool(auto_dispatch)
        self._primary_monitor_only = bool(primary_monitor_only)
        self._bounds_tolerance_px = max(0, int(bounds_tolerance_px))
        self._clock = clock
        self._lock = threading.RLock()
        self._cooldown_until: dict[str, float] = {}
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._stats = {"trees_emitted": 0, "blocking_detected": 0, "rescues_scheduled": 0, "fullscreen_suppressed": 0, "cron_skipped": 0, "cooldown_skipped": 0, "redactions_total": 0}

    async def _emit_event(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="win32_window_automations_synapse", priority=priority)
        try:
            if hasattr(self._bus, "publish"):
                await self._bus.publish(ev)
            elif hasattr(self._bus, "emit_nowait"):
                self._bus.emit_nowait(ev)
        except Exception:
            logger.debug("Failed emitting %s", topic, exc_info=True)

    def _allow_cooldown(self, key: str) -> bool:
        now_m = self._clock()
        with self._lock:
            if now_m < self._cooldown_until.get(key, 0.0):
                return False
            if self._cooldown_s > 0.0:
                self._cooldown_until[key] = now_m + self._cooldown_s
            return True

    async def aprocess_snapshot(self, snapshot: FullscreenSnapshot | None = None, *, hwnd: int | None = None, elements: Sequence[UIAElement] | None = None, now: datetime | None = None) -> dict[str, Any]:
        """Analyze a window snapshot, emit redacted UIA tree, and schedule SoM rescue if blocking."""
        snap = snapshot if snapshot is not None else self._snapshot_provider(os.getpid(), hwnd=hwnd)
        decision = evaluate_fullscreen_state(snap, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px)
        if not cron_matches(self._cron_guard_expr, now or datetime.now()):
            with self._lock:
                self._stats["cron_skipped"] += 1
            return {"ok": True, "rescue_scheduled": False, "reason": "outside_cron_window", "tree": None}

        if decision.is_fullscreen:
            tree = build_redacted_uia_control_tree(snap, (), decision=decision)
            with self._lock:
                self._stats["fullscreen_suppressed"] += 1
                self._stats["trees_emitted"] += 1
            await self._emit_event("win32.uia.som.control_tree", tree.to_dict())
            return {"ok": True, "rescue_scheduled": False, "reason": f"fullscreen_suppressed:{decision.reason}", "tree": tree.to_dict()}

        is_blocking, _kind, _reasons = classify_blocking_dialog(snap, decision)
        if elements is not None:
            raw_elements = list(elements)
        elif is_blocking:
            try:
                raw_elements = await self._uia_enumerator(target_hwnd=snap.hwnd or None, max_elements=40)
            except Exception:
                raw_elements = []
        else:
            raw_elements = []

        tree = build_redacted_uia_control_tree(snap, raw_elements, decision=decision)
        with self._lock:
            self._stats["trees_emitted"] += 1
            self._stats["redactions_total"] += tree.redaction_count
            if tree.is_blocking_dialog:
                self._stats["blocking_detected"] += 1
        await self._emit_event("win32.uia.som.control_tree", tree.to_dict())
        if not tree.is_blocking_dialog:
            return {"ok": True, "rescue_scheduled": False, "reason": tree.dialog_kind, "tree": tree.to_dict()}

        slug_base = _SLUG_RE.sub("-", f"{tree.process}-{tree.dialog_kind}".lower()).strip("-")[:40] or "dialog"
        dedupe_sig = f"win32_uia_som:{slug_base}:{tree.hwnd}"
        if not self._allow_cooldown(dedupe_sig):
            with self._lock:
                self._stats["cooldown_skipped"] += 1
            return {"ok": True, "rescue_scheduled": False, "reason": "cooldown_active", "tree": tree.to_dict()}
        if self._memory is None or not (hasattr(self._memory, "list_automations") and hasattr(self._memory, "create_automation")):
            return {"ok": True, "rescue_scheduled": False, "reason": "memory_unavailable", "tree": tree.to_dict()}

        target = tree.primary_som_target
        hint = f"Click Set-of-Mark #{target['som_id']} '{target['name']}' at {target['center']}" if target else "Inspect the redacted UIA control tree and dismiss or retry safely."
        action_prompt = f"Use vision_som Set-of-Mark desktop rescue on {tree.dialog_kind} ({tree.process or 'window'} hwnd={tree.hwnd}, title={tree.title!r}). {hint}"
        auto_rec, created = await asyncio.to_thread(
            upsert_proactive_automation_record, self._memory, name=f"SoM Rescue: {tree.process or tree.dialog_kind}"[:120],
            trigger_type="app_event", trigger_config={"pattern": (tree.process or tree.title or tree.dialog_kind)[:80], "hwnd": tree.hwnd, "dialog_kind": tree.dialog_kind, "som_target": target, "redaction_count": tree.redaction_count},
            action_prompt=action_prompt, dedupe_signature=dedupe_sig, source="win32_uia_som_rescue", enabled=True,
        )
        shortcut_rec, _ = await asyncio.to_thread(
            upsert_skill_shortcut_record, self._memory, f"som-rescue-{slug_base}", name=f"Rescue {tree.process or 'Dialog'}"[:120],
            action_prompt=action_prompt, description=f"1-click vision_som rescue for {tree.dialog_kind}",
            triggers=(tree.dialog_kind, tree.process), params=("hwnd", "som_id"), shortcut_label=f"Rescue {tree.process or 'Dialog'}"[:80], playbook_signature=dedupe_sig,
        )
        with self._lock:
            self._stats["rescues_scheduled"] += 1

        dispatch_res = None
        if self._auto_dispatch and self._automation_engine is not None and hasattr(self._automation_engine, "run_now"):
            aid = auto_rec.get("id")
            if isinstance(aid, int) and aid > 0:
                dispatch_res = await self._automation_engine.run_now(aid, trigger_context={"trigger": "win32_uia_som_rescue", "hwnd": tree.hwnd, "som_target": target})

        await self._emit_event("synapse.win32_uia_som.rescue_scheduled", {"automation_id": auto_rec.get("id"), "created": created, "hwnd": tree.hwnd, "dialog_kind": tree.dialog_kind, "primary_som_target": target, "redaction_count": tree.redaction_count}, priority=Priority.HIGH)
        return {"ok": True, "rescue_scheduled": True, "reason": "scheduled", "created": created, "tree": tree.to_dict(), "automation": auto_rec, "shortcut": shortcut_rec, "dispatch": dispatch_res}

    async def handle_window_event(self, event: Event) -> dict[str, Any]:
        """Handle sense.window.changed or non-passive system alert events inside AutomationEngine dispatch."""
        raw_hwnd = (event.payload if isinstance(event.payload, Mapping) else {}).get("hwnd")
        hwnd = raw_hwnd if (isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool) and raw_hwnd > 0) else None
        if hwnd is None and not (event.topic.startswith("sense.system.") or event.topic.startswith("sense.power.")):
            return {"ok": True, "rescue_scheduled": False, "reason": "missing_hwnd", "tree": None}
        return await self.aprocess_snapshot(hwnd=hwnd)

    def on_snapshot_captured(self, snapshot: FullscreenSnapshot) -> dict[str, Any] | None:
        """Fast-path hook invoked after capture_live_snapshot(); zero I/O for non-blocking windows."""
        is_blocking, kind, _ = classify_blocking_dialog(snapshot, evaluate_fullscreen_state(snapshot, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px))
        if not is_blocking:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return {"queued": False, "hwnd": snapshot.hwnd, "dialog_kind": kind}
        task = loop.create_task(self.aprocess_snapshot(snapshot), name="synapse:win32_uia_som_rescue")
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return {"queued": True, "hwnd": snapshot.hwnd, "dialog_kind": kind}

    def detach(self) -> None:
        unregister_snapshot_hook(self.on_snapshot_captured)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)


def register_ui_a_som_rescue_hook(
    engine: Any = None, *, memory: Any = None, bus: Any = None,
    snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
    uia_enumerator: Callable[..., Awaitable[list[UIAElement]]] | None = None,
    cron_guard_expr: str = "* * * * *", cooldown_s: float = 30.0, auto_dispatch: bool = True,
) -> Win32WindowAutomationsSynapse:
    """Register (or reuse) the event-driven Win32 UIA SoM rescue hook on an AutomationEngine."""
    has_overrides = any(v is not None for v in (memory, bus, snapshot_provider, uia_enumerator)) or cron_guard_expr != "* * * * *" or auto_dispatch is not True
    existing = getattr(engine, "_uia_som_rescue_hook", None) if engine is not None else None
    if isinstance(existing, Win32WindowAutomationsSynapse) and not has_overrides:
        register_snapshot_hook(existing.on_snapshot_captured)
        return existing
    synapse = Win32WindowAutomationsSynapse(
        memory=memory if memory is not None else getattr(engine, "_memory", None),
        bus=bus if bus is not None else getattr(engine, "_bus", None),
        automation_engine=engine, snapshot_provider=snapshot_provider, uia_enumerator=uia_enumerator,
        cron_guard_expr=cron_guard_expr, cooldown_s=cooldown_s, auto_dispatch=auto_dispatch,
    )
    if engine is not None:
        setattr(engine, "_uia_som_rescue_hook", synapse)
    register_snapshot_hook(synapse.on_snapshot_captured)
    return synapse
