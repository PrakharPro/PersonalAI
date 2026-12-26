"""Event-driven synapse fusing win32_window fullscreen senses into ComputerUseAgent execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import os
import threading
from typing import Any

from core.bus import Event, Priority
from core.computer_use import ComputerUseAgent, get_computer_use_agent
from plugins.senses.win32_window import (
    FullscreenDecision,
    FullscreenSnapshot,
    capture_live_snapshot,
    evaluate_fullscreen_state,
)


def _positive_hwnd(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _finite_coord(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


@dataclass(frozen=True, slots=True)
class FullscreenActionGuardResult:
    """Grounded fullscreen safety evaluation produced before a desktop action."""

    allowed: bool
    action: str
    policy: str
    is_fullscreen: bool
    decision_reason: str
    foreground_hwnd: int
    target_hwnd: int | None
    foreground_process: str
    foreground_title: str
    monitor_is_primary: bool
    target_matches_foreground: bool
    coords_in_foreground_window: bool | None
    rescue_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "policy": self.policy,
            "is_fullscreen": self.is_fullscreen,
            "decision_reason": self.decision_reason,
            "foreground_hwnd": self.foreground_hwnd,
            "target_hwnd": self.target_hwnd,
            "foreground_process": self.foreground_process,
            "foreground_title": self.foreground_title,
            "monitor_is_primary": self.monitor_is_primary,
            "target_matches_foreground": self.target_matches_foreground,
            "coords_in_foreground_window": self.coords_in_foreground_window,
            "rescue_hint": self.rescue_hint,
        }


class Win32WindowComputerUseSynapse:
    """Evaluates win32_window FullscreenSnapshot before ComputerUseAgent dispatches desktop actions."""

    def __init__(
        self,
        *,
        snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
        primary_monitor_only: bool = False,
        bounds_tolerance_px: int = 2,
        allow_same_window_fullscreen: bool = False,
    ) -> None:
        self._snapshot_provider = snapshot_provider or capture_live_snapshot
        self._primary_monitor_only = bool(primary_monitor_only)
        self._bounds_tolerance_px = max(0, int(bounds_tolerance_px))
        self._allow_same_window_fullscreen = bool(allow_same_window_fullscreen)
        self._lock = threading.RLock()
        self._stats: dict[str, int] = {
            "total_evaluations": 0,
            "total_allowed": 0,
            "total_blocked": 0,
            "total_fullscreen_detected": 0,
            "total_snapshot_errors": 0,
        }

    def evaluate_fullscreen_before_action(
        self,
        plan: Mapping[str, Any] | None = None,
        obs: Mapping[str, Any] | None = None,
        *,
        target_hwnd: int | None = None,
        snapshot: FullscreenSnapshot | None = None,
        own_pid: int | None = None,
        bus: Any = None,
    ) -> FullscreenActionGuardResult:
        """Evaluate foreground fullscreen state and return an allow/block decision with rescue guidance."""
        plan_map = plan if isinstance(plan, Mapping) else {}
        obs_map = obs if isinstance(obs, Mapping) else {}
        action = str(plan_map.get("action") or "").strip().lower()
        eff_target_hwnd = (
            _positive_hwnd(target_hwnd)
            or _positive_hwnd(obs_map.get("hwnd"))
            or _positive_hwnd(plan_map.get("hwnd"))
        )

        if snapshot is not None:
            snap = snapshot
        else:
            pid = int(own_pid) if own_pid is not None else os.getpid()
            try:
                snap = self._snapshot_provider(pid)
            except Exception:
                with self._lock:
                    self._stats["total_evaluations"] += 1
                    self._stats["total_allowed"] += 1
                    self._stats["total_snapshot_errors"] += 1
                return FullscreenActionGuardResult(
                    allowed=True,
                    action=action,
                    policy="snapshot_unavailable",
                    is_fullscreen=False,
                    decision_reason="snapshot_unavailable",
                    foreground_hwnd=0,
                    target_hwnd=eff_target_hwnd,
                    foreground_process="",
                    foreground_title="",
                    monitor_is_primary=True,
                    target_matches_foreground=False,
                    coords_in_foreground_window=None,
                    rescue_hint="",
                )

        decision: FullscreenDecision = evaluate_fullscreen_state(
            snap,
            primary_monitor_only=self._primary_monitor_only,
            bounds_tolerance_px=self._bounds_tolerance_px,
        )
        fg_hwnd = int(snap.hwnd or 0)
        fg_label = str(snap.process or snap.title or f"hwnd={fg_hwnd}")
        target_matches_fg = bool(eff_target_hwnd and fg_hwnd and eff_target_hwnd == fg_hwnd)

        x_coord = _finite_coord(plan_map.get("x"))
        y_coord = _finite_coord(plan_map.get("y"))
        coords_in_fg: bool | None = None
        if x_coord is not None and y_coord is not None and snap.window_rect is not None:
            rect = snap.window_rect
            coords_in_fg = (
                rect.left <= x_coord <= rect.right
                and rect.top <= y_coord <= rect.bottom
            )

        if action in ("", "wait", "done"):
            allowed = True
            policy = "passthrough"
            rescue_hint = ""
        elif action.startswith("browser_"):
            allowed = True
            policy = "browser_rpc"
            rescue_hint = (
                f"Fullscreen active ({decision.reason}: {fg_label}); routing via browser RPC."
                if decision.is_fullscreen
                else ""
            )
        elif not decision.is_fullscreen:
            allowed = True
            policy = "allow"
            rescue_hint = (
                f"Coordinates ({int(x_coord)}, {int(y_coord)}) fall outside foreground window "
                f"{fg_label} rect; verify target before clicking."
                if (coords_in_fg is False and target_matches_fg and x_coord is not None and y_coord is not None)
                else ""
            )
        elif bool(plan_map.get("allow_fullscreen", False)):
            allowed = True
            policy = "allow_override"
            rescue_hint = ""
        elif (
            self._allow_same_window_fullscreen
            and target_matches_fg
            and decision.reason == "bounds"
        ):
            allowed = True
            policy = "allow_same_window_borderless"
            rescue_hint = ""
        else:
            allowed = False
            policy = "block_fullscreen"
            if eff_target_hwnd and not target_matches_fg:
                mismatch = (
                    f"target_hwnd={eff_target_hwnd} differs from foreground hwnd={fg_hwnd}; "
                    "refocus the target window or wait for fullscreen exit"
                )
            else:
                mismatch = "wait for fullscreen exit or switch to a browser/non-intrusive route"
            rescue_hint = (
                f"Blocked '{action}' while fullscreen is active ({decision.reason}) on "
                f"'{fg_label}' (hwnd={fg_hwnd}). To rescue: {mismatch}."
            )

        result = FullscreenActionGuardResult(
            allowed=allowed,
            action=action,
            policy=policy,
            is_fullscreen=bool(decision.is_fullscreen),
            decision_reason=str(decision.reason),
            foreground_hwnd=fg_hwnd,
            target_hwnd=eff_target_hwnd,
            foreground_process=str(snap.process or ""),
            foreground_title=str(snap.title or ""),
            monitor_is_primary=bool(snap.monitor_is_primary),
            target_matches_foreground=target_matches_fg,
            coords_in_foreground_window=coords_in_fg,
            rescue_hint=rescue_hint,
        )

        with self._lock:
            self._stats["total_evaluations"] += 1
            self._stats["total_allowed" if allowed else "total_blocked"] += 1
            if decision.is_fullscreen:
                self._stats["total_fullscreen_detected"] += 1

        if bus is not None and hasattr(bus, "emit_nowait") and (not allowed or decision.is_fullscreen):
            try:
                bus.emit_nowait(
                    Event(
                        topic="synapse.win32_window_computer_use.fullscreen_guard",
                        payload=result.to_dict(),
                        source="win32_window_computer_use_synapse",
                        priority=Priority.HIGH if not allowed else Priority.NORMAL,
                    )
                )
            except Exception:
                pass

        return result

    def stats(self) -> dict[str, int]:
        """Return a thread-safe snapshot of guard evaluation counters."""
        with self._lock:
            return dict(self._stats)

    def attach_to_agent(self, agent: ComputerUseAgent | None = None) -> ComputerUseAgent:
        """Bind this synapse to a ComputerUseAgent instance (defaulting to the global agent)."""
        target = agent if agent is not None else get_computer_use_agent()
        setattr(target, "_fullscreen_synapse", self)
        return target


_DEFAULT_SYNAPSE = Win32WindowComputerUseSynapse()


def get_win32_window_computer_use_synapse() -> Win32WindowComputerUseSynapse:
    """Return the process-wide default Win32WindowComputerUseSynapse."""
    return _DEFAULT_SYNAPSE
