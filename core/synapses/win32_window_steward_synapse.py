"""Event-driven synapse bridging win32_window/vision_som targets into Steward Ring-1 rescue actions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import os
import re
import sys
import threading
import time
from typing import Any

from core.vision_som import UIAElement, enumerate_uia_elements, get_last_som_element, set_last_som_elements
from plugins.senses.win32_window import (
    FullscreenDecision,
    FullscreenSnapshot,
    capture_live_snapshot,
    evaluate_fullscreen_state,
)

_DESTRUCTIVE_TOKENS: tuple[str, ...] = (
    "format disk", "format drive", "factory reset", "reset pc", "delete all",
    "erase", "wipe", "uninstall", "shutdown", "restart now", "permanently delete",
)
_RESCUE_VERB_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("try again", 0.55), ("retry", 0.52), ("reconnect", 0.48), ("reload", 0.45),
    ("repair", 0.44), ("fix", 0.40), ("continue", 0.36), ("resume", 0.35),
    ("restart", 0.34), ("dismiss", 0.34), ("close", 0.32), ("ok", 0.30),
    ("allow", 0.28), ("ignore", 0.26), ("cancel", 0.24), ("details", 0.22),
    ("copy", 0.20), ("wait", 0.18),
)
_CONTROL_WEIGHTS: dict[str, float] = {
    "Button": 0.35, "Hyperlink": 0.25, "MenuItem": 0.20,
    "TabItem": 0.12, "CheckBox": 0.10, "Edit": 0.08,
}
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True, slots=True)
class SomRescueTarget:
    """Grounded Set-of-Mark UIA element scored for 1-click Ring-1 desktop rescue."""

    som_id: int
    name: str
    control_type: str
    automation_id: str
    hwnd: int
    x: int
    y: int
    width: int
    height: int
    center_x: int
    center_y: int
    score: float
    action_kind: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "som_id": self.som_id,
            "name": self.name,
            "control_type": self.control_type,
            "automation_id": self.automation_id,
            "hwnd": self.hwnd,
            "rect": [self.x, self.y, self.width, self.height],
            "center": [self.center_x, self.center_y],
            "score": round(self.score, 3),
            "action_kind": self.action_kind,
            "reason": self.reason,
        }


def _is_destructive_label(label: str) -> bool:
    low = str(label or "").strip().lower()
    return bool(low) and any(tok in low for tok in _DESTRUCTIVE_TOKENS)


def _tokenize(*parts: str) -> set[str]:
    return {m for p in parts for m in _TOKEN_RE.findall(str(p or "").lower())}


def _default_click_executor(x: int, y: int, action: str = "click") -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "windows_only"
    from core.tools.gui_tools import _send_mouse_input, _to_abs_virtual_coords, check_gui_abort

    abort = check_gui_abort()
    if abort:
        return False, str(abort)
    ax, ay = _to_abs_virtual_coords(int(x), int(y))
    _send_mouse_input(0x0001 | 0x8000 | 0x4000, ax, ay)
    time.sleep(0.015)
    for _ in range(2 if action == "double_click" else 1):
        _send_mouse_input(0x0002)
        _send_mouse_input(0x0004)
        if action == "double_click":
            time.sleep(0.04)
    return True, f"clicked:{x},{y}"


def select_som_rescue_targets(
    elements: Sequence[UIAElement],
    *,
    snapshot: FullscreenSnapshot | None = None,
    diagnosis: str = "",
    window_title: str = "",
    max_targets: int = 5,
) -> list[SomRescueTarget]:
    """Filter, safety-screen, and deterministically rank UIA elements for desktop rescue."""
    cap = max(1, min(12, int(max_targets)))
    ctx_tokens = _tokenize(diagnosis, window_title)
    win_rect = snapshot.window_rect if snapshot is not None else None
    out: list[SomRescueTarget] = []

    for el in elements:
        if el.width <= 0 or el.height <= 0:
            continue
        label = str(el.name or el.automation_id or "").strip()
        if (not label and el.control_type != "Button") or _is_destructive_label(el.name) or _is_destructive_label(el.automation_id):
            continue

        reasons = [el.control_type or "Control"]
        score = _CONTROL_WEIGHTS.get(el.control_type, 0.04)
        low = f"{el.name} {el.automation_id}".lower()
        for verb, weight in _RESCUE_VERB_WEIGHTS:
            if re.search(rf"\b{re.escape(verb)}\b", low):
                score += weight
                reasons.append(f"verb:{verb}")
                break

        if ctx_tokens:
            overlap = len(ctx_tokens & _tokenize(el.name, el.automation_id, el.value))
            if overlap:
                score += min(0.30, overlap * 0.12)
                reasons.append(f"overlap:{overlap}")
        if el.focused:
            score += 0.12
            reasons.append("focused")

        cx, cy = el.center_x, el.center_y
        if win_rect is not None:
            inside = win_rect.left <= cx <= win_rect.right and win_rect.top <= cy <= win_rect.bottom
            score += 0.15 if inside else -0.25
            reasons.append("in_window" if inside else "out_of_window")
        if score <= 0.0:
            continue
        out.append(SomRescueTarget(
            som_id=int(el.som_id), name=label[:120], control_type=str(el.control_type or ""),
            automation_id=str(el.automation_id or "")[:80], hwnd=int(el.hwnd or 0),
            x=int(el.x), y=int(el.y), width=int(el.width), height=int(el.height),
            center_x=int(cx), center_y=int(cy), score=float(score),
            action_kind="click", reason=",".join(reasons[:4]),
        ))

    out.sort(key=lambda t: (-t.score, t.som_id))
    return out[:cap]


class Win32WindowStewardSynapse:
    """Converts win32_window fullscreen guards and SoM UIA targets into Steward rescue proposals."""

    def __init__(
        self,
        *,
        snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
        uia_enumerator: Callable[..., Awaitable[list[UIAElement]]] | None = None,
        click_executor: Callable[[int, int, str], tuple[bool, str]] | None = None,
        drama_tier_resolver: Callable[..., str] | None = None,
        undo_dialog_formatter: Callable[..., str] | None = None,
        primary_monitor_only: bool = False,
        bounds_tolerance_px: int = 2,
    ) -> None:
        self._snapshot_provider = snapshot_provider or capture_live_snapshot
        self._uia_enumerator = uia_enumerator or enumerate_uia_elements
        self._click_executor = click_executor or _default_click_executor
        self._drama_tier_resolver = drama_tier_resolver
        self._undo_dialog_formatter = undo_dialog_formatter
        self._primary_monitor_only = bool(primary_monitor_only)
        self._bounds_tolerance_px = max(0, int(bounds_tolerance_px))
        self._lock = threading.RLock()
        self._stats = {
            "total_probes": 0, "total_grounded": 0, "total_fullscreen_suppressed": 0,
            "total_clicks_executed": 0, "total_clicks_failed": 0,
        }

    def evaluate_window_guard(
        self, snapshot: FullscreenSnapshot | None = None, *, hwnd: int | None = None, own_pid: int | None = None
    ) -> tuple[FullscreenSnapshot, FullscreenDecision]:
        snap = snapshot if snapshot is not None else self._snapshot_provider(
            int(own_pid) if own_pid is not None else os.getpid(), hwnd=hwnd
        )
        decision = evaluate_fullscreen_state(
            snap, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px
        )
        return snap, decision

    def _resolve_ronova(
        self, *, target_count: int, target_label: str, vagus_regime: str = "baseline",
        error_streak: int = 0, drama_override: str = "",
    ) -> tuple[str, str]:
        tier_fn, undo_fn = self._drama_tier_resolver, self._undo_dialog_formatter
        if tier_fn is None or undo_fn is None:
            from core.steward import format_ronova_undo_dialog, resolve_ronova_drama_tier

            tier_fn = tier_fn or resolve_ronova_drama_tier
            undo_fn = undo_fn or format_ronova_undo_dialog
        tier = str(tier_fn(
            "som_desktop_rescue", ring=1, count=max(1, int(target_count)),
            vagus_regime=vagus_regime, error_streak=error_streak, drama_override=drama_override,
        ))
        undo = str(undo_fn("som_desktop_rescue", restored_count=max(0, int(target_count)), target_label=target_label, drama_tier=tier))
        return tier, undo

    async def collect_som_rescue_context(
        self,
        *,
        target_hwnd: int | None = None,
        window_title: str = "",
        process_name: str = "",
        diagnosis: str = "",
        snapshot: FullscreenSnapshot | None = None,
        elements: Sequence[UIAElement] | None = None,
        max_elements: int = 40,
        max_targets: int = 5,
        vagus_regime: str = "baseline",
        error_streak: int = 0,
        drama_override: str = "",
    ) -> dict[str, Any]:
        """Ground UIA Set-of-Mark targets for Steward rescue, respecting fullscreen guard."""
        snap, decision = self.evaluate_window_guard(snapshot, hwnd=target_hwnd)
        eff_title = window_title or snap.title
        eff_proc = process_name or snap.process
        eff_hwnd = int(target_hwnd) if isinstance(target_hwnd, int) and target_hwnd > 0 else int(snap.hwnd or 0)
        win_meta = {"hwnd": eff_hwnd, "pid": int(snap.pid or 0), "title": eff_title, "process": eff_proc}
        fs_meta = {"is_fullscreen": bool(decision.is_fullscreen), "reason": str(decision.reason)}

        with self._lock:
            self._stats["total_probes"] += 1
        if decision.is_fullscreen:
            with self._lock:
                self._stats["total_fullscreen_suppressed"] += 1
            tier, undo = self._resolve_ronova(
                target_count=0, target_label=eff_proc or eff_title or "fullscreen",
                vagus_regime=vagus_regime, error_streak=error_streak, drama_override=drama_override,
            )
            return {
                "ok": True, "grounded": False, "suppressed": True,
                "reason": f"fullscreen_guard:{decision.reason}", "fullscreen_decision": fs_meta,
                "window": win_meta, "targets": [], "primary_target": None,
                "one_click_action": None, "drama_tier": tier, "undo_dialog": undo,
            }

        if elements is not None:
            raw_elements = list(elements)
            set_last_som_elements(raw_elements)
        else:
            raw_elements = await self._uia_enumerator(target_hwnd=eff_hwnd or None, max_elements=max(1, int(max_elements)))

        targets = select_som_rescue_targets(raw_elements, snapshot=snap, diagnosis=diagnosis, window_title=eff_title, max_targets=max_targets)
        primary = targets[0].to_dict() if targets else None
        one_click = ({
            "action": "click", "som_id": targets[0].som_id, "x": targets[0].center_x, "y": targets[0].center_y,
            "hwnd": targets[0].hwnd or eff_hwnd, "label": targets[0].name,
            "control_type": targets[0].control_type, "score": round(targets[0].score, 3),
        } if targets else None)
        if targets:
            with self._lock:
                self._stats["total_grounded"] += 1
        tier, undo = self._resolve_ronova(
            target_count=len(targets), target_label=targets[0].name if targets else eff_proc or eff_title or "desktop",
            vagus_regime=vagus_regime, error_streak=error_streak, drama_override=drama_override,
        )
        return {
            "ok": True, "grounded": bool(targets), "suppressed": False,
            "reason": "grounded" if targets else "no_safe_som_targets", "fullscreen_decision": fs_meta,
            "window": win_meta, "targets": [t.to_dict() for t in targets], "primary_target": primary,
            "one_click_action": one_click, "drama_tier": tier, "undo_dialog": undo,
        }

    async def execute_rescue_target(
        self, som_rescue: Mapping[str, Any], *, snapshot: FullscreenSnapshot | None = None
    ) -> dict[str, Any]:
        """Execute a grounded 1-click SoM desktop rescue action after re-checking safety guards."""
        action_cfg = som_rescue.get("one_click_action")
        if not isinstance(action_cfg, Mapping):
            action_cfg = som_rescue.get("primary_target") if isinstance(som_rescue.get("primary_target"), Mapping) else None
        if not isinstance(action_cfg, Mapping):
            return {"ok": False, "clicked": False, "error": "missing_one_click_action"}

        hwnd = int(action_cfg.get("hwnd") or (som_rescue.get("window") or {}).get("hwnd") or 0)
        _snap, decision = self.evaluate_window_guard(snapshot, hwnd=hwnd or None)
        fs_meta = {"is_fullscreen": bool(decision.is_fullscreen), "reason": str(decision.reason)}
        if decision.is_fullscreen:
            with self._lock:
                self._stats["total_fullscreen_suppressed"] += 1
            return {"ok": False, "clicked": False, "error": f"fullscreen_guard:{decision.reason}", "fullscreen_decision": fs_meta}

        som_id = int(action_cfg.get("som_id") or 0)
        label = str(action_cfg.get("label") or action_cfg.get("name") or "").strip()
        if _is_destructive_label(label):
            return {"ok": False, "clicked": False, "error": "blocked_destructive_target", "target_name": label}

        cached = get_last_som_element(som_id) if som_id > 0 else None
        if cached is not None and (not hwnd or not cached.hwnd or cached.hwnd == hwnd):
            x, y, label = cached.center_x, cached.center_y, label or cached.name
        elif isinstance(action_cfg.get("center"), Sequence) and len(action_cfg["center"]) >= 2:
            x, y = int(action_cfg["center"][0]), int(action_cfg["center"][1])
        else:
            x, y = int(action_cfg.get("x") or 0), int(action_cfg.get("y") or 0)
        if x <= 0 and y <= 0:
            return {"ok": False, "clicked": False, "error": "invalid_target_coordinates"}

        ok, detail = await asyncio.to_thread(self._click_executor, x, y, str(action_cfg.get("action") or "click"))
        with self._lock:
            self._stats["total_clicks_executed" if ok else "total_clicks_failed"] += 1
        tier, undo = self._resolve_ronova(target_count=1 if ok else 0, target_label=label or f"som#{som_id}")
        return {
            "ok": bool(ok), "clicked": bool(ok), "som_id": som_id, "target_name": label,
            "x": x, "y": y, "hwnd": hwnd, "detail": str(detail),
            "drama_tier": tier, "undo_dialog": undo, "fullscreen_decision": fs_meta,
        }

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)


def attach_som_rescue_hooks(
    steward: Any,
    *,
    snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
    uia_enumerator: Callable[..., Awaitable[list[UIAElement]]] | None = None,
    click_executor: Callable[[int, int, str], tuple[bool, str]] | None = None,
    drama_tier_resolver: Callable[..., str] | None = None,
    undo_dialog_formatter: Callable[..., str] | None = None,
) -> Win32WindowStewardSynapse:
    """Attach (or reuse) a Win32WindowStewardSynapse on a StewardEngine instance."""
    has_overrides = any(fn is not None for fn in (snapshot_provider, uia_enumerator, click_executor, drama_tier_resolver, undo_dialog_formatter))
    existing = getattr(steward, "_som_rescue_synapse", None)
    if isinstance(existing, Win32WindowStewardSynapse) and not has_overrides:
        return existing
    synapse = Win32WindowStewardSynapse(
        snapshot_provider=snapshot_provider, uia_enumerator=uia_enumerator, click_executor=click_executor,
        drama_tier_resolver=drama_tier_resolver, undo_dialog_formatter=undo_dialog_formatter,
    )
    setattr(steward, "_som_rescue_synapse", synapse)
    return synapse
