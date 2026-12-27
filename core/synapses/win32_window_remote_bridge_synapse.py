"""Event-driven synapse fusing Win32 window grounding with RemoteBridgeEngine pairing QR."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import logging
import os
import threading
import time
from typing import Any
import urllib.parse
import weakref

from core.bus import Event, Priority
from plugins.senses.win32_uia_semantic_sense import collect_uia_semantic_tree
from plugins.senses.win32_window import (
    FullscreenDecision,
    FullscreenSnapshot,
    capture_live_snapshot,
    evaluate_fullscreen_state,
    register_snapshot_hook,
)

logger = logging.getLogger(__name__)
PAIRING_QR_TOPIC = "remote.bridge.pairing_qr"
GROUNDING_REQUEST_TOPIC = "remote.grounding.request"


@dataclass(frozen=True, slots=True)
class RemotePairingGroundingPacket:
    """Fused window/fullscreen grounding decision and remote bridge pairing QR payload."""

    hwnd: int
    pid: int
    process: str
    title: str
    is_fullscreen: bool
    fullscreen_reason: str
    grounding_mode: str
    coverage_ratio: float
    monitor_is_primary: bool
    lan_ip: str
    port: int
    mobile_url: str
    qr_svg: str
    enabled: bool
    transition: str
    uia_summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd, "pid": self.pid, "process": self.process, "title": self.title,
            "grounding_mode": self.grounding_mode, "transition": self.transition,
            "lan_ip": self.lan_ip, "port": self.port, "mobile_url": self.mobile_url,
            "qr_svg": self.qr_svg, "enabled": self.enabled,
            "fullscreen_decision": {"is_fullscreen": self.is_fullscreen, "reason": self.fullscreen_reason},
            "window": {
                "hwnd": self.hwnd, "pid": self.pid, "process": self.process, "title": self.title,
                "coverage_ratio": self.coverage_ratio, "monitor_is_primary": self.monitor_is_primary,
            },
            "pairing": {
                "lan_ip": self.lan_ip, "port": self.port, "mobile_url": self.mobile_url,
                "qr_svg": self.qr_svg, "enabled": self.enabled,
            },
            "uia_summary": dict(self.uia_summary),
        }


def compute_window_coverage_ratio(snapshot: FullscreenSnapshot) -> float:
    """Compute clamped [0.0, 1.0] intersection area ratio of window_rect over monitor_rect."""
    w, m = snapshot.window_rect, snapshot.monitor_rect
    if w is None or m is None:
        return 0.0
    mon_area = max(0, int(m.right) - int(m.left)) * max(0, int(m.bottom) - int(m.top))
    if mon_area <= 0:
        return 0.0
    inter_w = max(0, min(int(w.right), int(m.right)) - max(int(w.left), int(m.left)))
    inter_h = max(0, min(int(w.bottom), int(m.bottom)) - max(int(w.top), int(m.top)))
    return round(max(0.0, min(1.0, (inter_w * inter_h) / mon_area)), 4)


def classify_grounding_mode(
    snapshot: FullscreenSnapshot,
    decision: FullscreenDecision,
    *,
    is_blocking_dialog: bool = False,
) -> str:
    """Classify the remote desktop grounding mode for a snapshot and decision."""
    if decision.is_fullscreen:
        return "fullscreen_companion"
    if snapshot.hwnd == 0 or snapshot.is_shell_or_desktop:
        return "idle_desktop"
    return "blocking_dialog" if is_blocking_dialog else "desktop_grounded"


def build_pairing_grounding_packet(
    snapshot: FullscreenSnapshot,
    remote_engine: Any,
    *,
    port: int = 8768,
    decision: FullscreenDecision | None = None,
    primary_monitor_only: bool = False,
    bounds_tolerance_px: int = 2,
    transition: str = "window_changed",
    uia_elements: Sequence[Any] = (),
    lan_ip_override: str | None = None,
    remote_info: Mapping[str, Any] | None = None,
) -> RemotePairingGroundingPacket:
    """Build a RemotePairingGroundingPacket by fusing window/UIA grounding with pairing QR info."""
    eff_decision = decision if decision is not None else evaluate_fullscreen_state(
        snapshot, primary_monitor_only=primary_monitor_only, bounds_tolerance_px=bounds_tolerance_px
    )
    elements = tuple(uia_elements) if uia_elements else ()
    uia_tree = collect_uia_semantic_tree(
        snapshot, elements=elements, decision=eff_decision, cache_som=bool(elements)
    )
    uia_summary: dict[str, Any] = {
        "is_blocking_dialog": bool(uia_tree.is_blocking_dialog),
        "dialog_kind": str(uia_tree.dialog_kind),
        "dialog_reasons": list(uia_tree.dialog_reasons),
        "node_count": len(uia_tree.nodes),
        "redaction_count": int(uia_tree.redaction_count),
        "primary_som_target": uia_tree.primary_som_target,
    }
    mode = classify_grounding_mode(
        snapshot, eff_decision, is_blocking_dialog=bool(uia_tree.is_blocking_dialog)
    )
    info = dict(remote_info) if remote_info is not None else dict(remote_engine.get_remote_info(port=port))
    eff_port = int(info.get("port") or port)
    token = str(info.get("pairing_token") or "")
    lan_ip = str(lan_ip_override or info.get("lan_ip") or "127.0.0.1").strip() or "127.0.0.1"
    mobile_url = str(info.get("mobile_url") or "")
    qr_svg = str(info.get("qr_svg") or "")
    if lan_ip_override is not None and lan_ip_override.strip() != str(info.get("lan_ip") or "").strip():
        from core.remote_bridge import generate_pairing_qr_svg

        mobile_url = f"http://{lan_ip}:{eff_port}/mobile?{urllib.parse.urlencode({'token': token})}"
        qr_svg = generate_pairing_qr_svg(mobile_url)

    return RemotePairingGroundingPacket(
        hwnd=int(snapshot.hwnd or 0), pid=int(snapshot.pid or 0),
        process=str(snapshot.process or ""), title=str(uia_tree.title or snapshot.title or ""),
        is_fullscreen=bool(eff_decision.is_fullscreen), fullscreen_reason=str(eff_decision.reason or ""),
        grounding_mode=mode, coverage_ratio=compute_window_coverage_ratio(snapshot),
        monitor_is_primary=bool(snapshot.monitor_is_primary), lan_ip=lan_ip, port=eff_port,
        mobile_url=mobile_url, qr_svg=qr_svg, enabled=bool(info.get("enabled", True)),
        transition=str(transition or "window_changed"), uia_summary=uia_summary,
    )


class Win32WindowRemoteBridgeSynapse:
    """Event-driven bridge emitting remote pairing QR packets on Win32 window snapshots."""

    def __init__(
        self,
        remote_engine: Any,
        *,
        bus: Any = None,
        port: int = 8768,
        primary_monitor_only: bool = False,
        bounds_tolerance_px: int = 2,
        snapshot_provider: Callable[..., FullscreenSnapshot] | None = None,
        uia_elements_provider: Callable[[int], Sequence[Any]] | None = None,
        lan_ip_provider: Callable[[], str] | None = None,
        cooldown_s: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._remote_engine = remote_engine
        self._bus: Any = bus
        self._port = int(port)
        self._primary_monitor_only = bool(primary_monitor_only)
        self._bounds_tolerance_px = max(0, int(bounds_tolerance_px))
        self._snapshot_provider = snapshot_provider or capture_live_snapshot
        self._uia_elements_provider = uia_elements_provider
        self._lan_ip_provider = lan_ip_provider
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._lock = threading.RLock()
        self._last_fingerprint: tuple[Any, ...] | None = None
        self._last_is_fullscreen: bool | None = None
        self._last_lan_ip: str | None = None
        self._last_emit_ts: float = -1.0
        self._unregister_hook: Callable[[], None] | None = None
        self._bus_subscribed: bool = False
        self._stats: dict[str, int] = {
            "snapshots_seen": 0, "packets_emitted": 0, "deduped": 0,
            "cooldown_skipped": 0, "fullscreen_transitions": 0, "remote_requests": 0,
        }

    def bind_bus(self, bus: Any) -> None:
        """Bind an EventBus and idempotently subscribe to remote.grounding.request."""
        with self._lock:
            self._bus = bus
            should_sub = bus is not None and not self._bus_subscribed and hasattr(bus, "subscribe")
            if should_sub:
                self._bus_subscribed = True
        if should_sub:
            try:
                bus.subscribe(GROUNDING_REQUEST_TOPIC, self.handle_remote_grounding_event)
            except Exception:
                with self._lock:
                    self._bus_subscribed = False
                logger.debug("Failed subscribing to %s", GROUNDING_REQUEST_TOPIC, exc_info=True)

    def process_snapshot(
        self,
        snapshot: FullscreenSnapshot,
        *,
        transition_override: str | None = None,
        uia_elements: Sequence[Any] | None = None,
        port_override: int | None = None,
        force: bool = False,
    ) -> RemotePairingGroundingPacket | None:
        """Evaluate a snapshot, deduplicate unchanged state, and emit remote.bridge.pairing_qr."""
        eff_port = int(port_override) if port_override is not None else self._port
        decision = evaluate_fullscreen_state(
            snapshot, primary_monitor_only=self._primary_monitor_only,
            bounds_tolerance_px=self._bounds_tolerance_px,
        )
        remote_info = self._remote_engine.get_remote_info(port=eff_port)
        raw_ip = str(self._lan_ip_provider() or "").strip() if self._lan_ip_provider is not None else ""
        lan_override = raw_ip or None
        lan_ip = lan_override or str(remote_info.get("lan_ip") or "127.0.0.1").strip() or "127.0.0.1"
        token_digest = hashlib.sha256(str(remote_info.get("pairing_token") or "").encode("utf-8")).hexdigest()[:12]
        fp = (
            int(snapshot.hwnd or 0), str(snapshot.process or ""), str(snapshot.title or ""),
            bool(decision.is_fullscreen), str(decision.reason or ""), lan_ip, eff_port, token_digest,
        )
        now_ts = self._clock()
        with self._lock:
            self._stats["snapshots_seen"] += 1
            prev_fs, prev_ip = self._last_is_fullscreen, self._last_lan_ip
            fs_changed = prev_fs is not None and prev_fs != decision.is_fullscreen
            if transition_override is not None:
                transition = str(transition_override)
            elif prev_fs is None:
                transition = "initial"
            elif fs_changed:
                transition = "fullscreen_entered" if decision.is_fullscreen else "fullscreen_exited"
            elif prev_ip is not None and prev_ip != lan_ip:
                transition = "lan_changed"
            else:
                transition = "window_changed"

            if not force and not fs_changed and fp == self._last_fingerprint:
                self._stats["deduped"] += 1
                return None
            if (
                not force and not fs_changed and transition_override is None
                and self._cooldown_s > 0.0 and self._last_emit_ts >= 0.0
                and (now_ts - self._last_emit_ts) < self._cooldown_s
            ):
                self._stats["cooldown_skipped"] += 1
                return None

        resolved_elements: Sequence[Any] = ()
        if uia_elements is not None:
            resolved_elements = uia_elements
        elif (
            self._uia_elements_provider is not None and not decision.is_fullscreen
            and snapshot.hwnd and not snapshot.is_shell_or_desktop and snapshot.pid != snapshot.own_pid
        ):
            try:
                resolved_elements = self._uia_elements_provider(int(snapshot.hwnd)) or ()
            except Exception:
                logger.debug("UIA elements provider failed", exc_info=True)

        packet = build_pairing_grounding_packet(
            snapshot, self._remote_engine, port=eff_port, decision=decision,
            primary_monitor_only=self._primary_monitor_only, bounds_tolerance_px=self._bounds_tolerance_px,
            transition=transition, uia_elements=resolved_elements,
            lan_ip_override=lan_override, remote_info=remote_info,
        )
        with self._lock:
            self._last_fingerprint, self._last_is_fullscreen, self._last_lan_ip = fp, bool(decision.is_fullscreen), lan_ip
            self._last_emit_ts = now_ts
            self._stats["packets_emitted"] += 1
            if transition in ("fullscreen_entered", "fullscreen_exited"):
                self._stats["fullscreen_transitions"] += 1
            bus = self._bus

        priority = Priority.HIGH if transition in ("fullscreen_entered", "fullscreen_exited") else Priority.NORMAL
        if bus is not None and hasattr(bus, "emit_nowait"):
            try:
                bus.emit_nowait(Event(topic=PAIRING_QR_TOPIC, payload=packet.to_dict(), source="win32_window_remote_bridge_synapse", priority=priority))
            except Exception:
                logger.debug("Failed emitting %s", PAIRING_QR_TOPIC, exc_info=True)
        return packet

    def on_snapshot_captured(self, snapshot: FullscreenSnapshot) -> RemotePairingGroundingPacket | None:
        """Synchronous hook registered with plugins.senses.win32_window.register_snapshot_hook."""
        return self.process_snapshot(snapshot)

    def handle_remote_grounding_event(self, event: Event | Mapping[str, Any]) -> RemotePairingGroundingPacket | None:
        """Handle incoming remote.grounding.request events to trigger live grounding."""
        data = (event.payload if isinstance(event, Event) else event) or {}
        if not isinstance(data, Mapping):
            data = {}
        with self._lock:
            self._stats["remote_requests"] += 1
        raw_snap = data.get("snapshot")
        if isinstance(raw_snap, FullscreenSnapshot):
            snap = raw_snap
        else:
            raw_hwnd = data.get("hwnd")
            hwnd = int(raw_hwnd) if isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool) and raw_hwnd > 0 else None
            snap = self._snapshot_provider(os.getpid(), hwnd=hwnd)
        raw_port = data.get("port")
        port_override = int(raw_port) if isinstance(raw_port, int) and not isinstance(raw_port, bool) else None
        raw_el = data.get("uia_elements")
        elements = raw_el if isinstance(raw_el, Sequence) and not isinstance(raw_el, (str, bytes)) else None
        return self.process_snapshot(snap, transition_override="remote_request", uia_elements=elements, port_override=port_override, force=True)

    def detach(self) -> None:
        """Unregister snapshot hook and release hook reference."""
        with self._lock:
            unreg, self._unregister_hook = self._unregister_hook, None
        if unreg is not None:
            try:
                unreg()
            except Exception:
                pass

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)


def attach_win32_window_remote_bridge_synapse(
    engine: Any, *, bus: Any = None, port: int = 8768, replay_last: bool = False, **kwargs: Any,
) -> Win32WindowRemoteBridgeSynapse:
    """Attach (or reuse) a Win32WindowRemoteBridgeSynapse on a RemoteBridgeEngine."""
    existing = getattr(engine, "_window_synapse", None)
    eff_bus = bus if bus is not None else getattr(engine, "_bus", None)
    if isinstance(existing, Win32WindowRemoteBridgeSynapse) and not kwargs:
        if eff_bus is not None:
            existing.bind_bus(eff_bus)
        return existing
    synapse = Win32WindowRemoteBridgeSynapse(engine, bus=eff_bus, port=port, **kwargs)
    if eff_bus is not None:
        synapse.bind_bus(eff_bus)
    ref = weakref.ref(synapse)
    unreg_holder: list[Callable[[], None]] = []

    def _weak_hook(snapshot: FullscreenSnapshot) -> Any:
        inst = ref()
        if inst is None:
            if unreg_holder:
                unreg_holder[0]()
            return None
        return inst.on_snapshot_captured(snapshot)

    unreg = register_snapshot_hook(_weak_hook, replay_last=replay_last)
    unreg_holder.append(unreg)
    synapse._unregister_hook = unreg
    setattr(engine, "_window_synapse", synapse)
    return synapse
