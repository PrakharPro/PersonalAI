"""Event-driven synapse bridging debug spiral detection to read-only Computer-Use recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import re
import threading
import time
from typing import Any

from core.bus import Event, Priority
from core.computer_use import (
    ComputerUseAgent,
    ObserveFn,
    extract_diagnostic_error_signals,
    get_computer_use_agent,
)
from core.state import WindowTransition
from plugins.rules.debug_spiral import (
    DEFAULT_BROWSER_PROCESSES,
    DEFAULT_DEV_PROCESSES,
    _matches_any,
    count_dev_browser_alternations,
)

_DESTRUCTIVE_CONTROL_TOKENS: tuple[str, ...] = (
    "format", "delete", "erase", "wipe", "uninstall", "shutdown", "factory reset", "reset pc",
)
_DIAGNOSTIC_CONTROL_WEIGHTS: tuple[tuple[str, int], ...] = (
    ("problems", 10), ("stack", 9), ("error", 9), ("details", 8), ("debug", 8),
    ("console", 7), ("output", 7), ("terminal", 7), ("test", 6), ("retry", 6),
    ("reload", 5), ("copy", 5), ("run", 4),
)
_STOP_WORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "into", "over", "then",
    "when", "your", "have", "what", "http", "https", "www", "com", "org", "exe",
    "chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc", "code",
    "windowsterminal", "visual", "studio", "microsoft", "edge", "google", "tab",
})
_FILE_RE = re.compile(r"\b[\w.-]+\.(?:py|tsx?|jsx?|json|ya?ml|toml|rs|go|cs|cpp|h)\b", re.IGNORECASE)
_ERR_CLASS_RE = re.compile(r"\b(?:[A-Z][A-Za-z0-9]*(?:Error|Exception)|ERR_[A-Z0-9_]+|FAILED)\b")
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{2,}")


@dataclass(frozen=True, slots=True)
class RecoveryStepPreview:
    """Single read-only or confirmation-gated recovery step preview."""

    step_index: int
    title: str
    kind: str
    rationale: str
    preview_target: str
    read_only: bool = True
    requires_confirmation: bool = False
    estimated_risk: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index, "title": self.title, "kind": self.kind,
            "rationale": self.rationale, "preview_target": self.preview_target,
            "read_only": self.read_only, "requires_confirmation": self.requires_confirmation,
            "estimated_risk": self.estimated_risk,
        }


def _extract_recent_contexts(
    history: Sequence[WindowTransition],
    *,
    now: float,
    window_s: float,
    dev_processes: Iterable[str],
    browser_processes: Iterable[str],
    limit: int = 4,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int | None]:
    cutoff = float(now) - max(1.0, float(window_s))
    dev_ctx: list[dict[str, Any]] = []
    browser_ctx: list[dict[str, Any]] = []
    seen_dev: set[tuple[str, str]] = set()
    seen_br: set[tuple[str, str]] = set()
    primary_dev_hwnd: int | None = None

    for entry in reversed(history):
        if entry.ts < cutoff:
            continue
        proc, title = str(entry.process or "").strip(), str(entry.title or "").strip()
        key = (proc.lower(), title)
        if _matches_any(proc, dev_processes):
            if primary_dev_hwnd is None and isinstance(entry.hwnd, int) and entry.hwnd > 0:
                primary_dev_hwnd = entry.hwnd
            if key not in seen_dev and len(dev_ctx) < limit:
                seen_dev.add(key)
                dev_ctx.append({"process": proc, "title": title, "hwnd": entry.hwnd, "ts": entry.ts})
        elif _matches_any(proc, browser_processes) and key not in seen_br and len(browser_ctx) < limit:
            seen_br.add(key)
            browser_ctx.append({"process": proc, "title": title, "hwnd": entry.hwnd, "ts": entry.ts})
    return dev_ctx, browser_ctx, primary_dev_hwnd


def _extract_focus_keywords(
    dev_contexts: Sequence[Mapping[str, Any]],
    browser_contexts: Sequence[Mapping[str, Any]],
    error_signals: Sequence[str],
    *,
    max_keywords: int = 8,
) -> list[str]:
    corpus = [str(c.get("title") or "") for c in (*dev_contexts, *browser_contexts)]
    corpus.extend(str(s) for s in error_signals)
    found: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        clean = tok.strip(".,:;()[]{}\"'")
        low = clean.lower()
        if clean and low not in seen and low not in _STOP_WORDS:
            seen.add(low)
            found.append(clean)

    for text in corpus:
        for m in (*_FILE_RE.findall(text), *_ERR_CLASS_RE.findall(text)):
            _add(m)
    for text in corpus:
        for m in _WORD_RE.findall(text):
            if len(found) >= max_keywords:
                return found[:max_keywords]
            _add(m)
    return found[:max_keywords]


def _select_diagnostic_ui_controls(
    interactive_elements: Sequence[Mapping[str, Any]], *, max_controls: int = 3
) -> list[dict[str, Any]]:
    ranked: list[tuple[int, int, dict[str, Any]]] = []
    for idx, el in enumerate(interactive_elements):
        if not isinstance(el, Mapping):
            continue
        name = str(el.get("name") or "").strip()
        low = name.lower()
        if not name or any(tok in low for tok in _DESTRUCTIVE_CONTROL_TOKENS):
            continue
        score = sum(weight for tok, weight in _DIAGNOSTIC_CONTROL_WEIGHTS if tok in low)
        if score > 0:
            ranked.append((score, -idx, dict(el)))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in ranked[:max_controls]]


def build_step_previewed_recovery_plan(
    *,
    alternations: int,
    window_s: float,
    severity: str,
    dev_contexts: Sequence[Mapping[str, Any]],
    browser_contexts: Sequence[Mapping[str, Any]],
    error_signals: Sequence[str],
    interactive_elements: Sequence[Mapping[str, Any]],
    focus_keywords: Sequence[str],
    capture_status: str,
) -> dict[str, Any]:
    """Build a deterministic, input-grounded, step-previewed recovery plan."""
    steps: list[RecoveryStepPreview] = []
    safe_controls = _select_diagnostic_ui_controls(interactive_elements)

    def _add(title: str, kind: str, rationale: str, target: str, *, confirm: bool = False, risk: str = "none") -> None:
        steps.append(RecoveryStepPreview(
            step_index=len(steps) + 1, title=title, kind=kind, rationale=rationale,
            preview_target=target[:120], read_only=True, requires_confirmation=confirm, estimated_risk=risk,
        ))

    if error_signals:
        top_err = str(error_signals[0])
        _add("Inspect captured error signal", "diagnose_ocr_error", f"Read-only screen capture surfaced {len(error_signals)} error signal(s); start with: {top_err}", top_err)
    if safe_controls:
        ctrl = safe_controls[0]
        c_name, c_type, som_id = str(ctrl.get("name") or "control"), str(ctrl.get("control_type") or "Control"), ctrl.get("som_id")
        target = f"{c_type}:{c_name}" + (f" (som#{som_id})" if som_id is not None else "")
        _add("Preview diagnostic UI control", "preview_ui_control", f"Safe diagnostic control '{c_name}' ({c_type}) is available; preview before interacting.", target, confirm=True, risk="low")
    if dev_contexts:
        top_dev = dev_contexts[0]
        dev_label = f"{top_dev.get('process', 'dev')}: {top_dev.get('title', '')}".strip(": ")
        _add("Isolate recent diff and failing check", "inspect_dev_context", f"{alternations} dev/browser alternations in {int(window_s)}s centered on '{dev_label}'.", dev_label)
    if browser_contexts:
        titles = ", ".join(str(b.get("title") or b.get("process") or "tab") for b in browser_contexts[:2])
        _add("Correlate browser reference with workspace", "correlate_browser_tab", f"Map active browser lookups ({titles[:120]}) back to the active error or edited symbol.", titles)
    if len(steps) < 2:
        kw_label = ", ".join(focus_keywords[:4]) if focus_keywords else "recent edits"
        _add("Capture focused diagnostic snapshot", "capture_baseline", f"Capture status '{capture_status}' lacked full context; review {kw_label} manually.", kw_label)
    if len(steps) < 2:
        _add("Run minimal reproduction check", "minimal_repro", f"Severity is {severity}; run the single smallest test or command to narrow root cause.", "targeted test / check", confirm=True, risk="low")

    return {
        "severity": severity,
        "summary": f"Prepared {len(steps)} read-only recovery preview step(s) for {severity} debug spiral ({alternations} alternations in {int(window_s)}s; capture={capture_status}).",
        "read_only": True,
        "requires_confirmation": any(s.requires_confirmation for s in steps),
        "step_count": len(steps),
        "steps": [s.to_dict() for s in steps],
        "safe_controls": safe_controls,
    }


class DebugSpiralComputerUseSynapse:
    """Bridges DebugSpiralRule alternations to read-only ComputerUseAgent diagnostic capture."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stats = {"total_triggers": 0, "total_captures_ok": 0, "total_captures_degraded": 0, "total_plans_generated": 0}

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    async def handle_debug_spiral(
        self,
        history: Iterable[WindowTransition],
        *,
        now: float,
        window_s: float = 120.0,
        min_alternations: int = 14,
        dev_processes: Iterable[str] = DEFAULT_DEV_PROCESSES,
        browser_processes: Iterable[str] = DEFAULT_BROWSER_PROCESSES,
        target_hwnd: int | None = None,
        agent: ComputerUseAgent | None = None,
        observe_fn: ObserveFn | None = None,
        bus: Any = None,
        observe_timeout_s: float = 2.0,
    ) -> dict[str, Any]:
        """Detect spiral threshold, run read-only diagnostic capture, and build recovery preview plan."""
        t0 = time.monotonic()
        entries = list(history)
        alternations = count_dev_browser_alternations(
            entries, now=now, window_s=window_s, dev_processes=dev_processes, browser_processes=browser_processes
        )
        if alternations < int(min_alternations):
            return {
                "ok": True, "triggered": False, "read_only": True, "mutating": False,
                "actions_executed": 0, "alternations": alternations,
                "min_alternations": int(min_alternations), "recovery_plan": None,
            }

        dev_ctx, br_ctx, primary_dev_hwnd = _extract_recent_contexts(
            entries, now=now, window_s=window_s, dev_processes=dev_processes, browser_processes=browser_processes
        )
        eff_hwnd = target_hwnd if (isinstance(target_hwnd, int) and not isinstance(target_hwnd, bool) and target_hwnd > 0) else primary_dev_hwnd
        severity = "high" if alternations >= max(int(min_alternations) + 6, int(int(min_alternations) * 1.5)) else "elevated"
        goal = f"Read-only diagnostic capture for debug spiral ({alternations} alternations in {int(window_s)}s)"
        cu_agent = agent if agent is not None else get_computer_use_agent()
        timeout_s = max(0.1, float(observe_timeout_s))

        try:
            capture = await asyncio.wait_for(
                cu_agent.capture_diagnostic_preview(goal, target_hwnd=eff_hwnd, observe_fn=observe_fn, bus=bus),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            capture = {"ok": False, "status": "capture_timeout", "read_only": True, "mutating": False, "actions_executed": 0, "error": f"Diagnostic capture timed out after {timeout_s:.1f}s", "window": {}, "state_hash": "", "ocr_excerpt": "", "error_signals": [], "interactive_elements": [], "thumb_b64": ""}
        except Exception as exc:
            capture = {"ok": False, "status": "capture_unavailable", "read_only": True, "mutating": False, "actions_executed": 0, "error": f"{type(exc).__name__}: {exc}", "window": {}, "state_hash": "", "ocr_excerpt": "", "error_signals": [], "interactive_elements": [], "thumb_b64": ""}

        error_signals = list(capture.get("error_signals") or []) or extract_diagnostic_error_signals(str(capture.get("ocr_excerpt") or ""))
        elements = list(capture.get("interactive_elements") or [])
        focus_keywords = _extract_focus_keywords(dev_ctx, br_ctx, error_signals)
        recovery_plan = build_step_previewed_recovery_plan(
            alternations=alternations, window_s=window_s, severity=severity,
            dev_contexts=dev_ctx, browser_contexts=br_ctx, error_signals=error_signals,
            interactive_elements=elements, focus_keywords=focus_keywords,
            capture_status=str(capture.get("status") or "unknown"),
        )
        with self._lock:
            self._stats["total_triggers"] += 1
            self._stats["total_captures_ok" if capture.get("ok") else "total_captures_degraded"] += 1
            self._stats["total_plans_generated"] += 1

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(
                    topic="synapse.debug_spiral_computer_use.recovery_ready",
                    payload={
                        "alternations": alternations, "window_s": window_s, "severity": severity,
                        "target_hwnd": eff_hwnd, "capture_status": capture.get("status"),
                        "error_signal_count": len(error_signals), "step_count": recovery_plan["step_count"],
                        "summary": recovery_plan["summary"],
                        "steps_preview": [{"title": s["title"], "kind": s["kind"], "preview_target": s["preview_target"], "read_only": s["read_only"]} for s in recovery_plan["steps"]],
                        "read_only": True, "elapsed_ms": elapsed_ms,
                    },
                    source="debug_spiral_computer_use_synapse", priority=Priority.NORMAL,
                ))
            except Exception:
                pass
        return {
            "ok": True, "triggered": True, "read_only": True, "mutating": False, "actions_executed": 0,
            "alternations": alternations, "window_s": window_s, "severity": severity, "target_hwnd": eff_hwnd,
            "dev_contexts": dev_ctx, "browser_contexts": br_ctx, "focus_keywords": focus_keywords,
            "diagnostic_capture": capture, "error_signals": error_signals, "recovery_plan": recovery_plan, "elapsed_ms": elapsed_ms,
        }


_DEFAULT_SYNAPSE = DebugSpiralComputerUseSynapse()


async def trigger_debug_spiral_recovery(
    history: Iterable[WindowTransition],
    *,
    now: float,
    window_s: float = 120.0,
    min_alternations: int = 14,
    dev_processes: Iterable[str] = DEFAULT_DEV_PROCESSES,
    browser_processes: Iterable[str] = DEFAULT_BROWSER_PROCESSES,
    target_hwnd: int | None = None,
    agent: ComputerUseAgent | None = None,
    observe_fn: ObserveFn | None = None,
    bus: Any = None,
    observe_timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Bridge hook invoking the default read-only debug-spiral -> computer-use recovery synapse."""
    return await _DEFAULT_SYNAPSE.handle_debug_spiral(
        history, now=now, window_s=window_s, min_alternations=min_alternations,
        dev_processes=dev_processes, browser_processes=browser_processes,
        target_hwnd=target_hwnd, agent=agent, observe_fn=observe_fn, bus=bus,
        observe_timeout_s=observe_timeout_s,
    )
