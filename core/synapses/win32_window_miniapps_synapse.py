"""Event-driven synapse bridging win32_window snapshots into AppStudioEngine overlays and actions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json, logging, re, threading, time, weakref
from typing import Any

from core.bus import Event, Priority
from plugins.senses.win32_window import (
    FullscreenDecision,
    FullscreenSnapshot,
    evaluate_fullscreen_state,
    register_snapshot_hook as _win32_register_snapshot_hook,
    unregister_snapshot_hook as _win32_unregister_snapshot_hook,
)

logger = logging.getLogger(__name__)
_SHIM_ATTR = 'data-kiri-window-context-shim="1"'
_SHIM_BLOCK_RE = re.compile(r'<script\s+data-kiri-window-context-shim="1"[^>]*>.*?</script>\s*', re.DOTALL | re.IGNORECASE)
_ACTION_NAME_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
_VALID_TRIGGER_EVENTS = ("fullscreen_enter", "fullscreen_exit", "window_focus")
_MAX_PAYLOAD_BYTES = 4096
_DESKTOP_COMMAND_STATE_KEY = "_desktop_command"


def _safe_script_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False).replace("</", r"<\/")


def _compute_coverage_ratio(snapshot: FullscreenSnapshot) -> float:
    w, m = snapshot.window_rect, snapshot.monitor_rect
    if w is None or m is None:
        return 0.0
    m_area = max(0, int(m.right) - int(m.left)) * max(0, int(m.bottom) - int(m.top))
    if m_area <= 0:
        return 0.0
    iw = max(0, min(int(w.right), int(m.right)) - max(int(w.left), int(m.left)))
    ih = max(0, min(int(w.bottom), int(m.bottom)) - max(int(w.top), int(m.top)))
    return round(min(1.0, (iw * ih) / float(m_area)), 4)


def _classify_desktop_mode(decision: FullscreenDecision, transition: str, snapshot: FullscreenSnapshot) -> str:
    if decision.is_fullscreen:
        if decision.reason == "quns_d3d":
            return "fullscreen_game"
        return "presentation" if decision.reason == "quns_presentation" else "fullscreen_media"
    return "idle" if (snapshot.hwnd == 0 or snapshot.is_shell_or_desktop or transition == "fullscreen_exit") else "desktop_focus"


def _compute_layout_adaptation(context: Mapping[str, Any]) -> dict[str, Any]:
    is_fs = bool(context.get("is_fullscreen"))
    mode = str(context.get("desktop_mode") or "idle")
    coverage = float(context.get("coverage_ratio") or 0.0)
    if is_fs:
        return {
            "compact_mode": True, "pause_background_timers": mode in ("fullscreen_game", "presentation"),
            "dim_chrome": True, "overlay_priority": "defer" if mode == "fullscreen_game" else "minimal",
            "recommended_fps": 0 if mode == "fullscreen_game" else 1, "desktop_mode": mode,
        }
    return {
        "compact_mode": coverage >= 0.75, "pause_background_timers": False, "dim_chrome": False,
        "overlay_priority": "normal", "recommended_fps": 30 if coverage < 0.9 else 10, "desktop_mode": mode,
    }


def _validate_payload(payload: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    obj = dict(payload) if isinstance(payload, Mapping) else {}
    try:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return None, f"Payload must be JSON-serializable: {exc}"
    if len(raw) > _MAX_PAYLOAD_BYTES:
        return None, f"Payload exceeds max size of {_MAX_PAYLOAD_BYTES} bytes."
    return obj, ""


def _build_window_context_shim(slug: str, context: Mapping[str, Any] | None = None, command: Mapping[str, Any] | None = None) -> str:
    safe_slug = _safe_script_json(str(slug or ""))
    safe_ctx = _safe_script_json(dict(context) if isinstance(context, Mapping) else {})
    safe_cmd = _safe_script_json(dict(command) if isinstance(command, Mapping) else None)
    return (
        f"<script {_SHIM_ATTR}>\n(function(){{\n"
        f"  const SLUG = {safe_slug}; let _ctx = {safe_ctx}; let _cmd = {safe_cmd};\n"
        "  const _listeners = (window.kiriWindowContext && Array.isArray(window.kiriWindowContext._listeners)) ? window.kiriWindowContext._listeners : [];\n"
        "  const _cmdListeners = (window.kiriWindowContext && Array.isArray(window.kiriWindowContext._cmdListeners)) ? window.kiriWindowContext._cmdListeners : [];\n"
        "  function _emit(next){ _ctx = (next && typeof next === 'object') ? next : {}; for (const cb of _listeners.slice()) { try { cb(_ctx); } catch (_) {} } try { window.dispatchEvent(new CustomEvent('kiri:window-context', { detail: _ctx })); } catch (_) {} }\n"
        "  function _emitCmd(next){ _cmd = (next && typeof next === 'object') ? next : null; for (const cb of _cmdListeners.slice()) { try { cb(_cmd); } catch (_) {} } try { window.dispatchEvent(new CustomEvent('kiri:desktop-command', { detail: _cmd })); } catch (_) {} }\n"
        "  window.kiriWindowContext = {\n"
        "    slug: SLUG, _listeners: _listeners, _cmdListeners: _cmdListeners,\n"
        "    current() { return Object.assign({}, _ctx); }, lastCommand() { return _cmd ? Object.assign({}, _cmd) : null; },\n"
        "    isFullscreen() { return Boolean(_ctx && _ctx.is_fullscreen); },\n"
        "    onChange(cb) { if (typeof cb === 'function' && !_listeners.includes(cb)) _listeners.push(cb); return () => { const i = _listeners.indexOf(cb); if (i >= 0) _listeners.splice(i, 1); }; },\n"
        "    onCommand(cb) { if (typeof cb === 'function' && !_cmdListeners.includes(cb)) _cmdListeners.push(cb); return () => { const i = _cmdListeners.indexOf(cb); if (i >= 0) _cmdListeners.splice(i, 1); }; },\n"
        "    dispatch(nextCtx) { _emit(nextCtx); return this.current(); }, dispatchCommand(nextCmd) { _emitCmd(nextCmd); return this.lastCommand(); }\n"
        "  };\n"
        "  if (window.kiriAppState && typeof window.kiriAppState === 'object') window.kiriAppState.windowContext = window.kiriWindowContext;\n"
        "})();\n</script>\n"
    )


def inject_window_context_shim(slug: str, html_code: str, context: Mapping[str, Any] | None = None, *, command: Mapping[str, Any] | None = None) -> str:
    """Idempotently overlay window.kiriWindowContext into served mini-app HTML in memory."""
    src, shim = str(html_code or ""), _build_window_context_shim(slug, context, command)
    if _SHIM_BLOCK_RE.search(src):
        return _SHIM_BLOCK_RE.sub(lambda _m: shim, src, count=1)
    low = src.lower()
    if (idx := low.find("</head>")) != -1 or (idx := low.find("<body")) != -1:
        return src[:idx] + shim + src[idx:]
    return shim + src


class Win32WindowMiniappsSynapse:
    """Zero-polling event bridge syncing Win32 window state into in-memory Mini-App overlays and actions."""

    def __init__(
        self, *, engine: Any = None, bus: Any = None, primary_monitor_only: bool = False,
        bounds_tolerance_px: int = 2, focus_cooldown_s: float = 0.0, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._engine_ref: weakref.ReferenceType[Any] | None = weakref.ref(engine) if engine is not None else None
        self._bus, self._primary_monitor_only = bus, bool(primary_monitor_only)
        self._bounds_tolerance_px, self._focus_cooldown_s = max(0, int(bounds_tolerance_px)), max(0.0, float(focus_cooldown_s))
        self._clock, self._lock = clock, threading.RLock()
        self._last_is_fullscreen: bool | None = None
        self._last_key: tuple[int, str, str] = (0, "", "")
        self._fs_entered_ts = self._last_focus_sync_ts = 0.0
        self._current_context: dict[str, Any] = {}
        self._callbacks: dict[str, list[Callable[[dict[str, Any]], Any]]] = {}
        self._triggers: dict[str, dict[str, Any]] = {}

    def _get_engine(self) -> Any:
        return self._engine_ref() if self._engine_ref is not None else None

    def bind_bus(self, bus: Any) -> None:
        with self._lock:
            self._bus = bus

    def current_context(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._current_context)

    def register_callback(self, callback: Callable[[dict[str, Any]], Any], *, slug: str = "*") -> Callable[[], None]:
        """Register a desktop context callback for a mini-app slug or '*' for all apps."""
        key = str(slug or "*").strip().lower() or "*"
        with self._lock:
            bucket = self._callbacks.setdefault(key, [])
            if callback not in bucket:
                bucket.append(callback)
        return lambda: self.unregister_callback(callback, slug=key)

    def unregister_callback(self, callback: Callable[[dict[str, Any]], Any], *, slug: str = "*") -> bool:
        key = str(slug or "*").strip().lower() or "*"
        with self._lock:
            bucket = self._callbacks.get(key)
            if not bucket:
                return False
            try:
                bucket.remove(callback)
            except ValueError:
                return False
            if not bucket:
                self._callbacks.pop(key, None)
            return True

    def bind_desktop_trigger(
        self, *, slug: str, event_kind: str, action_name: str, payload: Mapping[str, Any] | None = None,
        process_pattern: str = "", title_pattern: str = "", trigger_id: str = "",
    ) -> dict[str, Any]:
        """Bind a bounded reactive command triggered on matching window/fullscreen transitions."""
        clean_slug, ev_kind, act = str(slug or "").strip().lower(), str(event_kind or "").strip().lower(), str(action_name or "").strip().lower()
        if not clean_slug:
            return {"ok": False, "error": "slug is required."}
        if ev_kind not in _VALID_TRIGGER_EVENTS:
            return {"ok": False, "error": f"Invalid event_kind {ev_kind!r}; expected one of {_VALID_TRIGGER_EVENTS}."}
        if not _ACTION_NAME_RE.match(act):
            return {"ok": False, "error": f"Invalid action_name {action_name!r}."}
        clean_payload, err = _validate_payload(payload)
        if clean_payload is None:
            return {"ok": False, "error": err}
        tid = str(trigger_id or f"{clean_slug}:{ev_kind}:{act}").strip()
        rule = {
            "trigger_id": tid, "slug": clean_slug, "event_kind": ev_kind, "action_name": act, "payload": clean_payload,
            "process_pattern": str(process_pattern or "").strip().lower(), "title_pattern": str(title_pattern or "").strip().lower(),
        }
        with self._lock:
            self._triggers[tid] = rule
        return {"ok": True, "trigger": dict(rule)}

    def clear_desktop_trigger(self, *, trigger_id: str = "", slug: str = "") -> dict[str, Any]:
        """Remove reactive desktop trigger rule(s) by trigger_id or mini-app slug."""
        tid, clean_slug, removed = str(trigger_id or "").strip(), str(slug or "").strip().lower(), 0
        with self._lock:
            if tid:
                removed = 1 if self._triggers.pop(tid, None) is not None else 0
            elif clean_slug:
                for key in [k for k, v in self._triggers.items() if v.get("slug") == clean_slug]:
                    self._triggers.pop(key, None)
                    removed += 1
        return {"ok": True, "removed": removed}

    def dispatch_desktop_action(
        self, *, slug: str, command: str, action_name: str = "",
        payload: Mapping[str, Any] | None = None, persist: bool = False, confirm: bool = False,
    ) -> dict[str, Any]:
        """Dispatch a bounded layout adaptation or command to a target mini-app overlay."""
        clean_slug, cmd = str(slug or "").strip().lower(), str(command or "").strip().lower()
        if not clean_slug:
            return {"ok": False, "error": "slug is required."}
        if persist and not confirm:
            return {"ok": False, "error": "Confirmation required (confirm=true) to persist desktop action into mini-app state."}
        engine = self._get_engine()
        if engine is not None and hasattr(engine, "get_app") and engine.get_app(clean_slug) is None:
            return {"ok": False, "error": f"Mini-app not found: {clean_slug!r}"}
        ctx = self.current_context()
        if cmd == "adapt_layout":
            envelope = {"command": "adapt_layout", "action_name": "adapt_layout", "directives": _compute_layout_adaptation(ctx), "dispatched_at": round(time.time(), 3)}
        elif cmd == "dispatch_command":
            act = str(action_name or "").strip().lower()
            if not _ACTION_NAME_RE.match(act):
                return {"ok": False, "error": f"Invalid action_name {action_name!r}."}
            clean_payload, err = _validate_payload(payload)
            if clean_payload is None:
                return {"ok": False, "error": err}
            envelope = {"command": "dispatch_command", "action_name": act, "payload": clean_payload, "dispatched_at": round(time.time(), 3)}
        else:
            return {"ok": False, "error": f"Unknown desktop command: {command!r}"}
        if engine is not None and hasattr(engine, "update_window_context_overlay"):
            engine.update_window_context_overlay(clean_slug, ctx, command=envelope)
        persisted = False
        if persist and confirm and engine is not None and hasattr(engine, "set_state"):
            existing = engine.get_state(clean_slug) if hasattr(engine, "get_state") else {}
            merged = dict(existing) if isinstance(existing, Mapping) else {}
            merged[_DESKTOP_COMMAND_STATE_KEY] = dict(envelope)
            res = engine.set_state(clean_slug, merged)
            persisted = bool(isinstance(res, Mapping) and res.get("ok"))
        self._invoke_callbacks({**ctx, "command": envelope}, [clean_slug])
        self._emit_event("synapse.win32_window_miniapps.action_dispatched", {"slug": clean_slug, "persisted": persisted, **envelope}, Priority.NORMAL)
        return {"ok": True, "slug": clean_slug, "persisted": persisted, "envelope": envelope}

    def _classify_transition(self, snapshot: FullscreenSnapshot, decision: FullscreenDecision) -> tuple[str, float]:
        cur_fs, cur_key = bool(decision.is_fullscreen), (int(snapshot.hwnd or 0), str(snapshot.process or ""), str(snapshot.title or ""))
        now_m, duration_s = float(self._clock()), 0.0
        with self._lock:
            prev_fs, prev_key = self._last_is_fullscreen, self._last_key
            self._last_is_fullscreen, self._last_key = cur_fs, cur_key
            if cur_fs and prev_fs is not True:
                self._fs_entered_ts = now_m
                return "fullscreen_enter", 0.0
            if not cur_fs and prev_fs is True:
                duration_s = round(max(0.0, now_m - self._fs_entered_ts), 3) if self._fs_entered_ts > 0.0 else 0.0
                self._fs_entered_ts = 0.0
                return "fullscreen_exit", duration_s
        return ("fullscreen_active", 0.0) if cur_fs else (("window_focus", 0.0) if (cur_key[0] and cur_key != prev_key) else ("steady", 0.0))

    def _build_context(self, snapshot: FullscreenSnapshot, decision: FullscreenDecision, transition: str, duration_s: float) -> dict[str, Any]:
        return {
            "transition": transition, "is_fullscreen": bool(decision.is_fullscreen), "fullscreen_reason": str(decision.reason),
            "desktop_mode": _classify_desktop_mode(decision, transition, snapshot), "hwnd": int(snapshot.hwnd or 0),
            "pid": int(snapshot.pid or 0), "process": str(snapshot.process or ""), "title": str(snapshot.title or ""),
            "class_name": str(snapshot.class_name or ""), "monitor_is_primary": bool(snapshot.monitor_is_primary),
            "coverage_ratio": _compute_coverage_ratio(snapshot), "fullscreen_duration_s": duration_s, "updated_at": round(time.time(), 3),
        }

    def _sync_overlays(self, engine: Any, context: dict[str, Any]) -> list[str]:
        if engine is None or not hasattr(engine, "list_apps") or not hasattr(engine, "update_window_context_overlay"):
            return []
        return [slug for meta in engine.list_apps() if isinstance(meta, Mapping) and (slug := str(meta.get("slug") or "").strip()) and engine.update_window_context_overlay(slug, context)]

    def _invoke_callbacks(self, context: dict[str, Any], synced_slugs: list[str]) -> int:
        with self._lock:
            targets = list(self._callbacks.get("*", ()))
            for slug in synced_slugs:
                targets.extend(self._callbacks.get(slug.lower(), ()))
        invoked = 0
        for cb in targets:
            try:
                cb(dict(context))
                invoked += 1
            except Exception:
                logger.debug("Mini-app window context callback failed", exc_info=True)
        return invoked

    def _fire_triggers(self, context: dict[str, Any], transition: str) -> int:
        proc_low, title_low = str(context.get("process") or "").lower(), str(context.get("title") or "").lower()
        with self._lock:
            rules = [dict(r) for r in self._triggers.values()]
        fired = 0
        for r in rules:
            if r["event_kind"] != transition or (r["process_pattern"] and r["process_pattern"] not in proc_low) or (r["title_pattern"] and r["title_pattern"] not in title_low):
                continue
            if self.dispatch_desktop_action(slug=r["slug"], command="dispatch_command", action_name=r["action_name"], payload=r["payload"]).get("ok"):
                fired += 1
        return fired

    def _emit_event(self, topic: str, payload: dict[str, Any], priority: Priority) -> None:
        bus = self._bus or getattr(self._get_engine(), "_bus", None)
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(topic=topic, payload=payload, source="win32_window_miniapps_synapse", priority=priority))
            except Exception:
                logger.debug("Failed emitting %s", topic, exc_info=True)

    def on_snapshot_captured(self, snapshot: FullscreenSnapshot) -> dict[str, Any] | None:
        """Process a captured Win32 snapshot and update in-memory mini-app overlays without disk HTML edits."""
        decision = evaluate_fullscreen_state(snapshot, primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px)
        transition, duration_s = self._classify_transition(snapshot, decision)
        ignored = snapshot.hwnd == 0 or snapshot.is_shell_or_desktop or (snapshot.own_pid > 0 and snapshot.pid == snapshot.own_pid)
        if (ignored and transition != "fullscreen_exit") or transition not in _VALID_TRIGGER_EVENTS:
            return None
        now_m = float(self._clock())
        with self._lock:
            if transition == "window_focus" and self._focus_cooldown_s > 0.0 and (now_m - self._last_focus_sync_ts) < self._focus_cooldown_s:
                return None
            if transition == "window_focus":
                self._last_focus_sync_ts = now_m
        context = self._build_context(snapshot, decision, transition, duration_s)
        with self._lock:
            self._current_context = dict(context)
        synced_slugs = self._sync_overlays(self._get_engine(), context)
        invoked, fired = self._invoke_callbacks(context, synced_slugs), self._fire_triggers(context, transition)
        self._emit_event("synapse.win32_window_miniapps.context_updated", {**context, "synced_slugs": list(synced_slugs)}, Priority.HIGH if transition in ("fullscreen_enter", "fullscreen_exit") else Priority.NORMAL)
        return {"transition": transition, "is_fullscreen": bool(decision.is_fullscreen), "desktop_mode": context["desktop_mode"], "synced_slugs": synced_slugs, "callbacks_invoked": invoked, "triggers_fired": fired}

    def detach(self) -> None:
        _win32_unregister_snapshot_hook(self.on_snapshot_captured)


def register_window_miniapps_synapse(
    engine: Any = None, *, bus: Any = None, primary_monitor_only: bool = False,
    bounds_tolerance_px: int = 2, focus_cooldown_s: float = 0.0, clock: Callable[[], float] = time.monotonic,
) -> Win32WindowMiniappsSynapse:
    """Idempotently attach Win32WindowMiniappsSynapse to an AppStudioEngine and win32_window hooks."""
    has_ov = bus is not None or primary_monitor_only or bounds_tolerance_px != 2 or focus_cooldown_s != 0.0 or clock is not time.monotonic
    existing = getattr(engine, "_win32_window_synapse", None) if engine is not None else None
    if isinstance(existing, Win32WindowMiniappsSynapse) and not has_ov:
        _win32_register_snapshot_hook(existing.on_snapshot_captured)
        return existing
    if isinstance(existing, Win32WindowMiniappsSynapse):
        existing.detach()
    synapse = Win32WindowMiniappsSynapse(
        engine=engine, bus=bus if bus is not None else (getattr(engine, "_bus", None) if engine is not None else None),
        primary_monitor_only=primary_monitor_only, bounds_tolerance_px=bounds_tolerance_px, focus_cooldown_s=focus_cooldown_s, clock=clock,
    )
    if engine is not None:
        setattr(engine, "_win32_window_synapse", synapse)
        weakref.finalize(engine, _win32_unregister_snapshot_hook, synapse.on_snapshot_captured)
    _win32_register_snapshot_hook(synapse.on_snapshot_captured)
    return synapse
