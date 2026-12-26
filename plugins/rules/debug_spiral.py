from __future__ import annotations

import fnmatch
import time
from collections.abc import Callable, Iterable

from core.bus import Event, Priority
from core.computer_use import get_computer_use_agent
from core.gate import ReactionIntent
from core.loader import PluginContext, rule
from core.state import CompanionState, WindowTransition

DEFAULT_DEV_PROCESSES: tuple[str, ...] = (
    "code.exe",
    "windowsterminal.exe",
    "wt.exe",
    "devenv.exe",
    "godot*.exe",
    "blender.exe",
    "antigravity*.exe",
    "pycharm64.exe",
    "cursor.exe",
)
DEFAULT_BROWSER_PROCESSES: tuple[str, ...] = (
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "arc.exe",
)


def _matches_any(process: str, patterns: Iterable[str]) -> bool:
    proc_l = str(process or "").strip().lower()
    if not proc_l:
        return False
    for pat in patterns:
        p = str(pat).strip().lower()
        if p and fnmatch.fnmatchcase(proc_l, p):
            return True
    return False


def count_dev_browser_alternations(
    history: Iterable[WindowTransition],
    *,
    now: float,
    window_s: float = 120.0,
    dev_processes: Iterable[str] = DEFAULT_DEV_PROCESSES,
    browser_processes: Iterable[str] = DEFAULT_BROWSER_PROCESSES,
) -> int:
    """Count consecutive dev <-> browser alternations within the trailing window_s seconds."""
    cutoff = float(now) - max(1.0, float(window_s))
    alternations = 0
    prev_bucket: str | None = None

    for entry in history:
        if entry.ts < cutoff:
            continue
        if _matches_any(entry.process, dev_processes):
            bucket = "dev"
        elif _matches_any(entry.process, browser_processes):
            bucket = "browser"
        else:
            prev_bucket = None
            continue

        if prev_bucket is not None and bucket != prev_bucket:
            alternations += 1
        prev_bucket = bucket

    return alternations


@rule(
    "debug_spiral",
    subscribes=(
        "sense.window.changed",
        "sense.fullscreen.entered",
        "computer_use.diagnostic_capture",
        "synapse.debug_spiral_computer_use.recovery_ready",
    ),
    priority=Priority.NORMAL,
    description="High-threshold proactive copilot detector offering 1-click diff/test/tab assistance",
)
class DebugSpiralRule:
    """High-signal IDE <-> browser thrashing detector (non-intrusive by default)."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        computer_use_agent: object | None = None,
        observe_fn: object | None = None,
        recovery_synapse: object | None = None,
    ) -> None:
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._window_s: float = 120.0
        self._min_alternations: int = 14
        self._cooldown_s: float = 3600.0
        self._proactive_bubbles: bool = False
        self._dev_processes: tuple[str, ...] = DEFAULT_DEV_PROCESSES
        self._browser_processes: tuple[str, ...] = DEFAULT_BROWSER_PROCESSES
        self._diagnostic_capture_enabled: bool = True
        self._diagnostic_timeout_s: float = 0.8
        self._computer_use_agent = computer_use_agent
        self._observe_fn = observe_fn
        self._recovery_synapse = recovery_synapse

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config
        self._window_s = max(5.0, float(cfg.get("window_s", 120.0)))
        self._min_alternations = max(4, int(cfg.get("min_alternations", 14)))
        self._cooldown_s = max(0.0, float(cfg.get("cooldown_s", 3600.0)))
        self._proactive_bubbles = bool(cfg.get("proactive_bubbles", False))
        self._diagnostic_capture_enabled = bool(cfg.get("diagnostic_capture_enabled", True))
        self._diagnostic_timeout_s = max(0.1, float(cfg.get("diagnostic_timeout_s", 0.8)))
        raw_dev = cfg.get("dev_processes", DEFAULT_DEV_PROCESSES)
        self._dev_processes = tuple(str(p).strip().lower() for p in raw_dev if str(p).strip())
        raw_br = cfg.get("browser_processes", DEFAULT_BROWSER_PROCESSES)
        self._browser_processes = tuple(str(p).strip().lower() for p in raw_br if str(p).strip())

    async def stop(self) -> None:
        self._ctx = None

    def _state(self) -> CompanionState | None:
        if self._ctx is None:
            return None
        state = self._ctx.state
        return state if isinstance(state, CompanionState) else None

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        state = self._state()
        if event.topic == "computer_use.diagnostic_capture":
            if state is not None and isinstance(event.payload, dict):
                state.set_fact("copilot.last_diagnostic_capture", dict(event.payload), ttl_s=600.0)
            return
        if event.topic == "synapse.debug_spiral_computer_use.recovery_ready":
            if state is not None and isinstance(event.payload, dict):
                payload = dict(event.payload)
                state.set_fact("copilot.recovery_preview_ready", payload, ttl_s=600.0)
                self._ctx.bus.emit_nowait(Event(topic="copilot.recovery_plan.surfaced", payload=payload, source="debug_spiral", priority=Priority.LOW))
            return
        if event.topic != "sense.window.changed":
            return
        if state is None or state.fullscreen_active or getattr(state, "dnd_mode", False):
            return
        if state.has_fact("debug_spiral.cooldown"):
            return

        now = self._clock()
        alternations = count_dev_browser_alternations(
            state.window_history,
            now=now,
            window_s=self._window_s,
            dev_processes=self._dev_processes,
            browser_processes=self._browser_processes,
        )
        if alternations < self._min_alternations:
            return

        if self._cooldown_s > 0.0:
            state.set_fact("debug_spiral.cooldown", True, ttl_s=self._cooldown_s)

        actions: list[dict[str, str]] = [
            {"id": "inspect_diff", "label": "Inspect Diff", "prompt": "Check my git status and diff and help diagnose what's stuck."},
            {"id": "run_tests", "label": "Run Tests", "prompt": "Run the project test suite and summarize any failures."},
            {"id": "read_tab", "label": "Read Active Tab", "prompt": "Read my active browser tab and correlate it with my workspace."},
        ]

        recovery_result: dict[str, object] | None = None
        if self._diagnostic_capture_enabled or self._recovery_synapse is not None:
            raw_hwnd = event.payload.get("hwnd") if isinstance(event.payload, dict) else None
            target_hwnd = raw_hwnd if (isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool) and raw_hwnd > 0) else None
            syn_kw = dict(
                now=now, window_s=self._window_s, min_alternations=self._min_alternations,
                dev_processes=self._dev_processes, browser_processes=self._browser_processes,
                target_hwnd=target_hwnd, observe_fn=self._observe_fn,
                bus=self._ctx.bus, observe_timeout_s=self._diagnostic_timeout_s,
            )
            try:
                if self._recovery_synapse is not None and hasattr(self._recovery_synapse, "handle_debug_spiral"):
                    candidate = await self._recovery_synapse.handle_debug_spiral(state.window_history, agent=self._computer_use_agent, **syn_kw)
                else:
                    cu_agent = self._computer_use_agent or get_computer_use_agent()
                    candidate = await cu_agent.trigger_debug_spiral_recovery(state.window_history, **syn_kw)
                if isinstance(candidate, dict) and candidate.get("triggered"):
                    recovery_result = candidate
                    state.set_fact("copilot.debug_spiral_recovery", recovery_result, ttl_s=600.0)
                    plan = recovery_result.get("recovery_plan")
                    if isinstance(plan, dict):
                        actions.append({"id": "preview_recovery", "label": "Preview Recovery Plan", "prompt": str(plan.get("summary") or "")})
            except Exception:
                recovery_result = None

        state.set_fact("copilot.suggested_actions", actions, ttl_s=600.0)
        ctx = self._ctx
        if ctx is None:
            return

        event_payload: dict[str, object] = {
            "alternations": alternations,
            "window_s": self._window_s,
            "actions": actions,
        }
        if recovery_result is not None:
            event_payload["recovery_plan"] = recovery_result.get("recovery_plan")
            diag_cap = recovery_result.get("diagnostic_capture")
            event_payload["diagnostic_capture_status"] = diag_cap.get("status", "") if isinstance(diag_cap, dict) else ""

        ctx.bus.emit_nowait(
            Event(
                topic="sense.work.debug_spiral",
                payload=event_payload,
                source="debug_spiral",
                priority=Priority.NORMAL,
            )
        )

        if not self._proactive_bubbles:
            return

        pose = "grounded" if state.snark_locked else "copilot"
        intent_ctx: dict[str, object] = {"alternations": alternations}
        if recovery_result is not None and isinstance(recovery_result.get("recovery_plan"), dict):
            plan = recovery_result["recovery_plan"]
            intent_ctx["recovery_plan_summary"] = str(plan.get("summary") or "")
            intent_ctx["recovery_steps"] = list(plan.get("steps") or [])
        intent = ReactionIntent(
            rule_id="debug_spiral",
            category="debug_spiral_help",
            pose=pose,
            mood=pose,
            priority=Priority.LOW,
            context=intent_ctx,
            require_breakpoint=True,
            allow_silent_glance=False,
            actions=tuple(actions),
        )
        ctx.bus.emit_nowait(
            Event(
                topic="reaction.intent",
                payload=intent.to_payload(),
                source="debug_spiral",
                priority=Priority.LOW,
            )
        )
