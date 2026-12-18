from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
from pathlib import Path
import time
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Callable

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from core.bus import Event, Priority
from core.loader import PluginContext, reaction
from ui.protocol import (
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    VALID_SPATIAL_MODES,
    decode_message,
    encode_message,
    is_valid_activity_kind,
    is_valid_personality,
    is_valid_pose,
    is_valid_prop,
    is_valid_spatial_mode,
    is_valid_touch_gesture,
    is_valid_touch_zone,
    msg_activity_status,
    msg_approval_request,
    msg_approval_resolved,
    msg_chat_artifact,
    msg_chat_cleared,
    msg_chat_history,
    msg_chat_message,
    msg_chat_status,
    msg_chat_stream_delta,
    msg_chat_stream_end,
    msg_chat_stream_start,
    msg_clear_bubble,
    msg_get_perf_stats,
    msg_perf_stats,
    msg_project_progress,
    msg_set_ambient_env,
    msg_set_dnd_mode,
    msg_set_gui_ghost,
    msg_set_inner_state,
    msg_set_outfit,
    msg_set_overlay_compact,
    msg_set_persona_settings,
    msg_set_personality,
    msg_set_pose,
    msg_set_props,
    msg_set_spatial_mode,
    msg_set_trust_mode,
    msg_set_visibility,
    msg_show_bubble,
    msg_shutdown,
    msg_subagent_update,
    msg_sync,
    msg_tool_trace,
    msg_voice_state,
    msg_window_geometry,
    normalize_props,
    sanitize_outfit_id,
)

logger = logging.getLogger(__name__)

_OUTFIT_CANONICAL_ORDER: tuple[str, ...] = (
    "casual",
    "office",
    "maid",
    "school",
    "home",
    "furry",
)
_DEFAULT_ASSETS_DIR = Path(__file__).resolve().parent.parent.parent / "ui" / "assets"


def _discover_outfits(assets_dir: Path | None = None) -> list[dict[str, Any]]:
    """Discover installed outfit packs under ui/assets/outfits/*/outfit.json plus legacy bust."""
    base = assets_dir or _DEFAULT_ASSETS_DIR
    outfits_root = base / "outfits"
    found: dict[str, dict[str, Any]] = {}
    if outfits_root.is_dir():
        for entry in outfits_root.iterdir():
            if not entry.is_dir():
                continue
            manifest_path = entry / "outfit.json"
            if not manifest_path.is_file():
                continue
            oid = sanitize_outfit_id(entry.name)
            label = oid.replace("_", " ").replace("-", " ").title()
            framing = "full_body"
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    label = str(raw.get("label", label) or label).strip()
                    framing = str(raw.get("framing", framing) or framing).strip()
            except Exception:
                pass
            found[oid] = {"id": oid, "label": label, "framing": framing}

    ordered: list[dict[str, Any]] = []
    for key in _OUTFIT_CANONICAL_ORDER:
        if key in found:
            ordered.append(found.pop(key))
    for key in sorted(found):
        ordered.append(found[key])
    if (base / "chill.png").is_file():
        ordered.append({"id": "casual_bust", "label": "Casual (Bust)", "framing": "bust"})
    return ordered


@reaction("avatar_ws", description="Loopback WebSocket bridge for the detached PySide6 overlay")
class AvatarWsReaction:
    """Authoritative overlay state broadcaster over ws://127.0.0.1:8765."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._server: Server | None = None
        self._clients: set[ServerConnection] = set()
        self._chat_clients: set[ServerConnection] = set()
        self._overlay_clients: set[ServerConnection] = set()
        self._diag_clients: set[ServerConnection] = set()
        self._chat_history: deque[dict[str, Any]] = deque(maxlen=200)
        self._chat_order_lock: asyncio.Lock | None = None
        self._unsubscribers: list[Callable[[], None]] = []

        self._pose: str = "chill"
        self._props: set[str] = set()
        self._fullscreen_hidden: bool = False
        self._manual_hidden: bool = False
        self._bubble_active: bool = False
        self._transition_ms: int = 220
        self._default_bubble_duration_ms: int = 5500
        self._suppress_shutdown_broadcast: bool = False

        # v2 cached protocol state
        self._spatial_mode: str = "taskbar_dock"
        self._ambient_env: dict[str, Any] = {
            "tint_name": "daylight_neutral",
            "tint_hex": "#000000",
            "tint_alpha": 0.0,
            "lamp_mode": "off",
            "posture_hint": "normal",
            "cadence_bpm": 0,
            "tinkering_active": False,
        }
        self._activity_status: dict[str, str] = {
            "kind": "idle",
            "label": "Idle",
            "detail": "",
        }
        self._familiarity: dict[str, Any] = {
            "tier": "new",
            "v2_tier": "new",
            "qualified_days": 0,
            "days_active": 0,
            "unlocked_props": ["coffee", "notebook", "zzz"],
        }
        self._pending_perf_requests: dict[str, asyncio.Future[tuple[int, int, int]]] = {}
        self._perf_tasks: set[asyncio.Task[None]] = set()
        self._perf_seq: int = 0
        self._last_inner_state_key: tuple[tuple[tuple[str, float], ...], tuple[tuple[str, Any], ...]] | None = None
        self._pending_approval_card: dict[str, Any] | None = None
        self._pending_approval_expires_at: float = 0.0
        self._active_project_run: dict[str, Any] | None = None

    def suppress_shutdown_broadcast(self, suppress: bool = True) -> None:
        """Skip broadcasting msg_shutdown() during zero-blink upgrade restarts."""
        self._suppress_shutdown_broadcast = bool(suppress)

    @property
    def visible(self) -> bool:
        return not (self._fullscreen_hidden or self._manual_hidden)

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return 0
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        app_cfg = ctx.global_config.get("app", {})
        overlay_cfg = ctx.global_config.get("overlay", {})
        ws_cfg = ctx.global_config.get("ws", {})

        default_pose = str(app_cfg.get("default_pose", "chill"))
        self._pose = default_pose if is_valid_pose(default_pose) else "chill"
        state = ctx.state
        self._props = set(normalize_props(getattr(state, "active_props", ()))) if state is not None else set()
        self._transition_ms = int(overlay_cfg.get("transition_ms", 220))
        self._default_bubble_duration_ms = int(overlay_cfg.get("bubble_duration_ms", 5500))

        cfg_spatial_mode = str(overlay_cfg.get("spatial_mode", "taskbar_dock") or "taskbar_dock").strip()
        if state is not None and hasattr(state, "get_fact"):
            fact_mode = state.get_fact("avatar.spatial_mode")
            if isinstance(fact_mode, str) and is_valid_spatial_mode(fact_mode):
                cfg_spatial_mode = fact_mode
        self._spatial_mode = cfg_spatial_mode if is_valid_spatial_mode(cfg_spatial_mode) else "taskbar_dock"

        mem_cfg = ctx.global_config.get("memory", {})
        max_chat_rows = max(1, int(mem_cfg.get("chat_history_max_rows", 200)))
        self._chat_history = deque(maxlen=max_chat_rows)
        self._chat_order_lock = asyncio.Lock()
        if ctx.memory is not None and hasattr(ctx.memory, "list_chat_messages"):
            try:
                stored = await asyncio.to_thread(ctx.memory.list_chat_messages, limit=max_chat_rows)
                if isinstance(stored, list):
                    self._chat_history.extend(stored)
            except Exception:
                logger.debug("Failed hydrating chat history from memory store", exc_info=True)
        await self._refresh_familiarity()
        if state is not None:
            sv_payload = self._build_state_vector_payload(state)
            if sv_payload is not None:
                self._last_inner_state_key = self._inner_state_key(sv_payload)

        host = str(ctx.config.get("host", ws_cfg.get("host", "127.0.0.1")))
        port = int(ctx.config.get("port", ws_cfg.get("port", 8765)))
        env_ws_port = str(os.environ.get("DESKTOP_FRIEND_WS_PORT", "") or "").strip()
        if env_ws_port:
            try:
                parsed_port = int(env_ws_port)
                if 0 <= parsed_port <= 65535:
                    port = parsed_port
            except ValueError:
                pass
        ping_interval = float(ctx.config.get("ping_interval_s", 30.0))
        ping_timeout = float(ctx.config.get("ping_timeout_s", 10.0))

        self._server = await serve(
            self._handle_client,
            host,
            port,
            ping_interval=ping_interval,
            ping_timeout=ping_timeout,
        )

        self._unsubscribers = [
            ctx.bus.subscribe(
                "sense.fullscreen.entered",
                self._on_fullscreen_entered,
                priority=Priority.CRITICAL,
                name="avatar_ws.fullscreen_entered",
            ),
            ctx.bus.subscribe(
                "sense.fullscreen.exited",
                self._on_fullscreen_exited,
                priority=Priority.HIGH,
                name="avatar_ws.fullscreen_exited",
            ),
            ctx.bus.subscribe(
                "avatar.pose.set",
                self._on_pose_set,
                priority=Priority.NORMAL,
                name="avatar_ws.pose_set",
            ),
            ctx.bus.subscribe(
                "avatar.prop.set",
                self._on_prop_set,
                priority=Priority.NORMAL,
                name="avatar_ws.prop_set",
            ),
            ctx.bus.subscribe(
                "avatar.props.set",
                self._on_props_set,
                priority=Priority.NORMAL,
                name="avatar_ws.props_set",
            ),
            ctx.bus.subscribe(
                "avatar.visibility.set",
                self._on_visibility_set,
                priority=Priority.HIGH,
                name="avatar_ws.visibility_set",
            ),
            ctx.bus.subscribe(
                "avatar.bubble.show",
                self._on_bubble_show,
                priority=Priority.NORMAL,
                name="avatar_ws.bubble_show",
            ),
            ctx.bus.subscribe(
                "avatar.bubble.clear",
                self._on_bubble_clear,
                priority=Priority.HIGH,
                name="avatar_ws.bubble_clear",
            ),
            ctx.bus.subscribe(
                "state.contract.*",
                self._on_state_sync,
                priority=Priority.NORMAL,
                name="avatar_ws.contract_sync",
            ),
            ctx.bus.subscribe(
                "state.snark_lock.set",
                self._on_state_sync,
                priority=Priority.NORMAL,
                name="avatar_ws.snark_lock_sync",
            ),
            ctx.bus.subscribe(
                "state.privacy_mode.set",
                self._on_state_sync,
                priority=Priority.NORMAL,
                name="avatar_ws.privacy_mode_sync",
            ),
            ctx.bus.subscribe(
                "state.screen_peek.set",
                self._on_state_sync,
                priority=Priority.NORMAL,
                name="avatar_ws.screen_peek_sync",
            ),
            ctx.bus.subscribe(
                "state.personality.set",
                self._on_personality_event,
                priority=Priority.NORMAL,
                name="avatar_ws.personality_sync",
            ),
            ctx.bus.subscribe(
                "state.outfit.set",
                self._on_outfit_event,
                priority=Priority.NORMAL,
                name="avatar_ws.outfit_sync",
            ),
            ctx.bus.subscribe(
                "chat.assistant.reply",
                self._on_chat_assistant_reply,
                priority=Priority.HIGH,
                name="avatar_ws.chat_assistant_reply",
            ),
            ctx.bus.subscribe(
                "chat.status",
                self._on_chat_status,
                priority=Priority.HIGH,
                name="avatar_ws.chat_status",
            ),
            ctx.bus.subscribe(
                "avatar.ambient.set",
                self._on_ambient_set,
                priority=Priority.NORMAL,
                name="avatar_ws.ambient_set",
            ),
            ctx.bus.subscribe(
                "sense.window.geometry",
                self._on_window_geometry,
                priority=Priority.NORMAL,
                name="avatar_ws.window_geometry",
            ),
            ctx.bus.subscribe(
                "avatar.activity.status",
                self._on_activity_status,
                priority=Priority.NORMAL,
                name="avatar_ws.activity_status",
            ),
            ctx.bus.subscribe(
                "avatar.spatial_mode.set",
                self._on_spatial_mode_set,
                priority=Priority.NORMAL,
                name="avatar_ws.spatial_mode_set",
            ),
            ctx.bus.subscribe(
                "state.auto_grounded.set",
                self._on_auto_grounded_set,
                priority=Priority.HIGH,
                name="avatar_ws.auto_grounded_set",
            ),
            ctx.bus.subscribe(
                "state.frustration.set",
                self._on_frustration_set,
                priority=Priority.HIGH,
                name="avatar_ws.frustration_set",
            ),
            ctx.bus.subscribe(
                "state.vector.updated",
                self._on_state_vector_updated,
                priority=Priority.NORMAL,
                name="avatar_ws.state_vector_updated",
            ),
            ctx.bus.subscribe(
                "approval.requested",
                self._on_approval_requested,
                priority=Priority.HIGH,
                name="avatar_ws.approval_requested",
            ),
            ctx.bus.subscribe(
                "approval.resolved",
                self._on_approval_resolved,
                priority=Priority.HIGH,
                name="avatar_ws.approval_resolved",
            ),
            ctx.bus.subscribe(
                "project.run.started",
                self._on_project_run_started,
                priority=Priority.NORMAL,
                name="avatar_ws.project_run_started",
            ),
            ctx.bus.subscribe(
                "project.run.progress",
                self._on_project_run_progress,
                priority=Priority.NORMAL,
                name="avatar_ws.project_run_progress",
            ),
            ctx.bus.subscribe(
                "project.run.finished",
                self._on_project_run_finished,
                priority=Priority.NORMAL,
                name="avatar_ws.project_run_finished",
            ),
            ctx.bus.subscribe(
                "state.persona_settings.set",
                self._on_persona_settings_event,
                priority=Priority.HIGH,
                name="avatar_ws.persona_settings_set",
            ),
            ctx.bus.subscribe(
                "chat.tool_trace",
                self._on_chat_tool_trace,
                priority=Priority.HIGH,
                name="avatar_ws.chat_tool_trace",
            ),
            ctx.bus.subscribe(
                "overlay.gui_ghost.set",
                self._on_gui_ghost_set,
                priority=Priority.HIGH,
                name="avatar_ws.gui_ghost_set",
            ),
            ctx.bus.subscribe(
                "chat.stream.start",
                self._on_chat_stream_start,
                priority=Priority.HIGH,
                name="avatar_ws.chat_stream_start",
            ),
            ctx.bus.subscribe(
                "chat.stream.delta",
                self._on_chat_stream_delta,
                priority=Priority.HIGH,
                name="avatar_ws.chat_stream_delta",
            ),
            ctx.bus.subscribe(
                "chat.stream.end",
                self._on_chat_stream_end,
                priority=Priority.HIGH,
                name="avatar_ws.chat_stream_end",
            ),
            ctx.bus.subscribe(
                "chat.artifact",
                self._on_chat_artifact,
                priority=Priority.HIGH,
                name="avatar_ws.chat_artifact",
            ),
            ctx.bus.subscribe(
                "subagent.started",
                self._on_subagent_update,
                priority=Priority.HIGH,
                name="avatar_ws.subagent_started",
            ),
            ctx.bus.subscribe(
                "subagent.finished",
                self._on_subagent_update,
                priority=Priority.HIGH,
                name="avatar_ws.subagent_finished",
            ),
            ctx.bus.subscribe(
                "voice.state",
                self._on_voice_state,
                priority=Priority.HIGH,
                name="avatar_ws.voice_state",
            ),
            ctx.bus.subscribe(
                "state.trust_mode.set",
                self._on_trust_mode_set,
                priority=Priority.HIGH,
                name="avatar_ws.trust_mode_set",
            ),
            ctx.bus.subscribe(
                "state.dnd_mode.set",
                self._on_dnd_mode_set,
                priority=Priority.HIGH,
                name="avatar_ws.dnd_mode_set",
            ),
            ctx.bus.subscribe(
                "overlay.compact.set",
                self._on_overlay_compact_set,
                priority=Priority.HIGH,
                name="avatar_ws.overlay_compact_set",
            ),
        ]
        logger.info("Avatar WebSocket server listening on ws://%s:%d", host, self.bound_port)

    async def stop(self) -> None:
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()

        for task in list(self._perf_tasks):
            task.cancel()
        self._perf_tasks.clear()
        for fut in list(self._pending_perf_requests.values()):
            if not fut.done():
                fut.cancel()
        self._pending_perf_requests.clear()

        if self._clients and not self._suppress_shutdown_broadcast:
            await self._broadcast(msg_shutdown())

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        self._clients.clear()
        self._chat_clients.clear()
        self._overlay_clients.clear()
        self._diag_clients.clear()
        self._pending_approval_card = None
        self._pending_approval_expires_at = 0.0
        self._active_project_run = None

    @staticmethod
    def _read_familiarity_sync(memory: Any) -> dict[str, Any]:
        tier = "new"
        days_active = 0
        v2_tier = "new"
        qualified_days = 0
        unlocked_props = ["coffee", "notebook", "zzz"]
        if hasattr(memory, "get_companion_stats"):
            stats = memory.get_companion_stats()
            tier = str(getattr(stats, "familiarity_tier", "new") or "new")
            days_active = int(getattr(stats, "days_active", 0) or 0)
        if hasattr(memory, "get_v2_engagement_summary"):
            v2 = memory.get_v2_engagement_summary()
            if isinstance(v2, Mapping):
                v2_tier = str(v2.get("v2_tier", v2_tier) or v2_tier)
                qualified_days = int(v2.get("qualified_days", 0) or 0)
                raw_props = v2.get("unlocked_props")
                if isinstance(raw_props, list):
                    unlocked_props = [str(p) for p in raw_props]
        return {
            "tier": tier,
            "v2_tier": v2_tier,
            "qualified_days": qualified_days,
            "days_active": days_active,
            "unlocked_props": unlocked_props,
        }

    async def _refresh_familiarity(self) -> None:
        if self._ctx is None or self._ctx.memory is None:
            return
        try:
            fam = await asyncio.to_thread(self._read_familiarity_sync, self._ctx.memory)
            self._familiarity = fam
        except Exception:
            logger.debug("Failed hydrating familiarity summary", exc_info=True)

    def _build_familiarity_payload(self, state: Any = None) -> dict[str, Any]:
        fam = dict(self._familiarity)
        fam["unlocked_props"] = list(fam.get("unlocked_props", []))
        if state is not None and hasattr(state, "get_fact"):
            fact_v2 = state.get_fact("familiarity.v2_tier")
            if isinstance(fact_v2, str) and fact_v2.strip():
                fam["v2_tier"] = fact_v2.strip()
        return fam

    def _build_state_vector_payload(
        self,
        state: Any,
        *,
        derived_overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        sv = getattr(state, "state_vector", None)
        if sv is None:
            return None
        late_night = False
        if hasattr(state, "has_fact") and state.has_fact("late_night.pose_applied"):
            late_night = True
        elif self._ambient_env.get("tint_name") == "amber_late_night":
            late_night = True
        else:
            dt_fn = getattr(sv, "_now_dt_provider", None)
            hour = dt_fn().hour if callable(dt_fn) else datetime.now().hour
            late_night = 1 <= hour < 5

        auto_grounded = (
            bool(state.is_auto_grounded())
            if hasattr(state, "is_auto_grounded")
            else bool(getattr(state, "auto_grounded", False))
        )
        battery_low = bool(state.has_fact("power.battery_low")) if hasattr(state, "has_fact") else False
        active_contract = getattr(state, "active_contract", None) is not None
        tier = str(self._build_familiarity_payload(state).get("v2_tier", "new"))
        if hasattr(sv, "evaluate"):
            try:
                sv.evaluate(
                    late_night=late_night,
                    battery_low=battery_low,
                    active_contract=active_contract,
                    familiarity_tier=tier,
                )
            except TypeError:
                sv.evaluate()
        axes = {str(k): float(v) for k, v in dict(getattr(sv, "axes", {})).items()}
        if hasattr(sv, "derived"):
            derived = dict(
                sv.derived(
                    snark_locked=bool(getattr(state, "snark_locked", False)),
                    frustration_active=bool(getattr(state, "frustration_active", False)),
                    auto_grounded=auto_grounded,
                    late_night=late_night,
                )
            )
        else:
            derived = {}

        eng = getattr(state, "affect_engine", None)
        if eng is not None:
            posture_hint = str(self._ambient_env.get("posture_hint", "normal") or "normal")
            grounded_locked = bool(
                getattr(state, "snark_locked", False)
                or getattr(state, "frustration_active", False)
                or auto_grounded
            )
            if hasattr(eng, "breath_period_ms"):
                breath_ms = max(3400, min(5600, int(eng.breath_period_ms())))
                if grounded_locked and posture_hint == "grounded_fatigue":
                    breath_ms = max(breath_ms, 5400)
                derived["breath_period_ms"] = max(3400, min(5600, breath_ms))
            if hasattr(eng, "blink_interval_ms"):
                blink_ms = max(3500, min(9000, int(eng.blink_interval_ms())))
                if grounded_locked and posture_hint == "grounded_tender":
                    blink_ms = max(blink_ms, 7800)
                derived["blink_interval_ms"] = max(3500, min(9000, blink_ms))
            if hasattr(eng, "affect_summary"):
                summary_txt = str(eng.affect_summary() or "").strip()
                if summary_txt:
                    derived["affect_summary"] = summary_txt

        if isinstance(derived_overrides, Mapping):
            if "breath_period_ms" in derived_overrides and not isinstance(derived_overrides["breath_period_ms"], bool):
                try:
                    derived["breath_period_ms"] = max(3400, min(5600, int(derived_overrides["breath_period_ms"])))
                except (TypeError, ValueError):
                    pass
            if "blink_interval_ms" in derived_overrides and not isinstance(derived_overrides["blink_interval_ms"], bool):
                try:
                    derived["blink_interval_ms"] = max(3500, min(9000, int(derived_overrides["blink_interval_ms"])))
                except (TypeError, ValueError):
                    pass
            if "affect_summary" in derived_overrides:
                raw_sum = derived_overrides["affect_summary"]
                if isinstance(raw_sum, str) and raw_sum.strip():
                    derived["affect_summary"] = raw_sum.strip()
                elif isinstance(raw_sum, Mapping) and raw_sum:
                    derived["affect_summary"] = dict(raw_sum)
            if not self._fullscreen_hidden:
                raw_seq = derived_overrides.get("recoil_seq")
                if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0:
                    derived["recoil_seq"] = raw_seq
                    raw_kind = str(derived_overrides.get("recoil_kind", "flinch") or "flinch").strip().lower()
                    derived["recoil_kind"] = "orient" if raw_kind == "orient" else "flinch"

        return {
            "version": 2,
            "axes": axes,
            "derived": derived,
        }

    @staticmethod
    def _inner_state_key(
        sv_payload: Mapping[str, Any],
    ) -> tuple[tuple[tuple[str, float], ...], tuple[tuple[str, Any], ...]]:
        axes = tuple(sorted((str(k), round(float(v), 6)) for k, v in sv_payload.get("axes", {}).items()))
        derived_items: list[tuple[str, Any]] = []
        for k, v in sorted(sv_payload.get("derived", {}).items()):
            ks = str(k)
            if ks in ("recoil_seq", "recoil_kind"):
                continue
            if isinstance(v, Mapping):
                derived_items.append((ks, tuple(sorted((str(sk), sv_v) for sk, sv_v in v.items()))))
            else:
                derived_items.append((ks, v))
        return (axes, tuple(derived_items))

    async def _maybe_broadcast_inner_state(
        self,
        *,
        force: bool = False,
        derived_overrides: Mapping[str, Any] | None = None,
    ) -> None:
        if self._ctx is None or self._ctx.state is None:
            return
        sv_payload = self._build_state_vector_payload(self._ctx.state, derived_overrides=derived_overrides)
        if sv_payload is None:
            return
        key = self._inner_state_key(sv_payload)
        has_recoil = isinstance(sv_payload.get("derived"), Mapping) and "recoil_seq" in sv_payload["derived"]
        if not force and not has_recoil and key == self._last_inner_state_key:
            return
        self._last_inner_state_key = key
        await self._broadcast(
            msg_set_inner_state(
                axes=sv_payload["axes"],
                derived=sv_payload["derived"],
            )
        )

    def _state_sync_kwargs(self) -> dict[str, Any]:
        state = self._ctx.state if self._ctx is not None else None
        props = normalize_props(self._props)
        base: dict[str, Any] = {
            "props": props,
            "spatial_mode": self._spatial_mode,
            "ambient_env": dict(self._ambient_env),
            "familiarity": self._build_familiarity_payload(state),
            "activity_status": dict(self._activity_status),
            "available_outfits": _discover_outfits(),
        }
        if state is None:
            return base
        contract = state.active_contract.to_dict() if state.active_contract is not None else None
        auto_grounded = (
            bool(state.is_auto_grounded())
            if hasattr(state, "is_auto_grounded")
            else bool(getattr(state, "auto_grounded", False))
        )
        base.update(
            {
                "snark_locked": bool(state.snark_locked),
                "active_contract": contract,
                "privacy_mode": bool(getattr(state, "privacy_mode", False)),
                "allow_assistant_peek": bool(getattr(state, "allow_assistant_peek", True)),
                "auto_grounded": auto_grounded,
                "personality": str(getattr(state, "personality", DEFAULT_PERSONALITY) or DEFAULT_PERSONALITY),
                "outfit": str(getattr(state, "outfit", DEFAULT_OUTFIT) or DEFAULT_OUTFIT),
            }
        )
        p_set = getattr(state, "persona_settings", None)
        if p_set is not None and hasattr(p_set, "to_dict"):
            base["persona_settings"] = p_set.to_dict()
        sv_payload = self._build_state_vector_payload(state)
        if sv_payload is not None:
            base["state_vector"] = sv_payload
        return base

    async def _handle_client(self, ws: ServerConnection) -> None:
        self._clients.add(ws)
        try:
            initial = msg_sync(
                pose=self._pose,
                visible=self.visible,
                suspend_render=not self.visible,
                reason="initial",
                **self._state_sync_kwargs(),
            )
            await ws.send(encode_message(initial))

            async for raw in ws:
                msg = decode_message(raw)
                if msg is None:
                    continue
                await self._dispatch_client_msg(msg, ws=ws)
        except ConnectionClosed:
            pass
        finally:
            self._clients.discard(ws)
            self._chat_clients.discard(ws)
            self._overlay_clients.discard(ws)
            self._diag_clients.discard(ws)

    async def _dispatch_client_msg(self, msg: dict[str, Any], *, ws: ServerConnection | None = None) -> None:
        if self._ctx is None:
            return
        msg_type = msg.get("type")
        if msg_type == "hello":
            client_kind = str(msg.get("client", "overlay")).strip().lower()
            if ws is not None:
                if client_kind == "chat":
                    self._chat_clients.add(ws)
                    self._overlay_clients.discard(ws)
                elif client_kind in ("diagnostic", "diag", "verifier"):
                    self._diag_clients.add(ws)
                    self._overlay_clients.discard(ws)
                else:
                    self._overlay_clients.add(ws)
            logger.info("Client connected (kind=%s, pid=%s, pose=%s)", client_kind, msg.get("pid"), msg.get("pose"))
        elif msg_type == "chat_history_request":
            if ws is not None:
                self._chat_clients.add(ws)
                limit = max(1, min(200, int(msg.get("limit", 100) or 100)))
                history_slice = list(self._chat_history)[-limit:]
                try:
                    await ws.send(encode_message(msg_chat_history(messages=history_slice)))
                    if self._pending_approval_card is not None:
                        remaining = self._pending_approval_expires_at - time.monotonic()
                        if remaining <= 0.0:
                            self._pending_approval_card = None
                            self._pending_approval_expires_at = 0.0
                        else:
                            card_msg = msg_approval_request(
                                approval_id=self._pending_approval_card["approval_id"],
                                tool_name=self._pending_approval_card["tool_name"],
                                title=self._pending_approval_card["title"],
                                summary=self._pending_approval_card["summary"],
                                details=self._pending_approval_card["details"],
                                risk=self._pending_approval_card["risk"],
                                expires_in_s=remaining,
                            )
                            await ws.send(encode_message(card_msg))
                    if self._active_project_run is not None:
                        prog_msg = msg_project_progress(
                            run_id=int(self._active_project_run["run_id"]),
                            index=int(self._active_project_run["index"]),
                            summary=str(self._active_project_run["summary"]),
                            status=str(self._active_project_run["status"]),
                            slug=str(self._active_project_run["slug"]),
                        )
                        await ws.send(encode_message(prog_msg))
                except Exception:
                    self._chat_clients.discard(ws)
                    self._clients.discard(ws)
        elif msg_type == "chat_send":
            if ws is not None:
                self._chat_clients.add(ws)
            text = str(msg.get("text", "")).strip()
            include_vision = bool(msg.get("include_vision", False))
            req_mode = str(msg.get("mode", "auto")).strip().lower()
            if req_mode not in ("auto", "banter", "tutor"):
                req_mode = "auto"
            raw_attachments = msg.get("attachments")
            attachments = [dict(a) for a in raw_attachments if isinstance(a, Mapping)] if isinstance(raw_attachments, list) else []
            if text or attachments:
                display_text = text or f"[Attached {len(attachments)} item(s)]"
                await self._record_and_broadcast_chat_message(
                    role="user",
                    text=display_text,
                    source="chat_window",
                    used_vision=include_vision,
                )
                payload_qr: dict[str, Any] = {
                    "text": text or "Please inspect the attached file(s).",
                    "include_vision": include_vision,
                    "provenance": "user_explicit",
                    "surface": "chat_window",
                    "requested_mode": req_mode,
                }
                if attachments:
                    payload_qr["attachments"] = attachments
                for opt_key in (
                    "thread_id",
                    "workspace_path",
                    "provider_override",
                    "model_override",
                    "effort_override",
                    "context_refs",
                    "stream_mode",
                ):
                    if opt_key in msg and msg[opt_key] is not None:
                        payload_qr[opt_key] = msg[opt_key]
                await self._ctx.bus.publish(
                    Event(
                        topic="user.quick_reply",
                        payload=payload_qr,
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "set_trust_mode":
            from core.tools.policy import normalize_trust_mode

            tm = normalize_trust_mode(msg.get("trust_mode", "full_auto"))
            if self._ctx.state is not None:
                self._ctx.state.trust_mode = tm
            await self._ctx.bus.publish(
                Event(topic="state.trust_mode.set", payload={"trust_mode": tm}, source="avatar_ws", priority=Priority.HIGH)
            )
        elif msg_type == "set_dnd_mode":
            dnd = bool(msg.get("enabled", False))
            if self._ctx.state is not None:
                self._ctx.state.dnd_mode = dnd
            await self._ctx.bus.publish(
                Event(topic="state.dnd_mode.set", payload={"enabled": dnd}, source="avatar_ws", priority=Priority.HIGH)
            )
        elif msg_type == "set_overlay_compact":
            compact = bool(msg.get("compact", False))
            if self._ctx.state is not None:
                self._ctx.state.compact_overlay_mode = compact
            await self._ctx.bus.publish(
                Event(topic="overlay.compact.set", payload={"compact": compact}, source="avatar_ws", priority=Priority.HIGH)
            )
        elif msg_type == "bubble_action_click":
            await self._ctx.bus.publish(
                Event(
                    topic="bubble.action.clicked",
                    payload={
                        "action_id": str(msg.get("action_id") or ""),
                        "label": str(msg.get("label") or ""),
                        "prompt": str(msg.get("prompt") or ""),
                    },
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
        elif msg_type in ("voice_ptt", "voice_live_set", "voice_barge_in"):
            await self._ctx.bus.publish(
                Event(topic=f"voice.cmd.{msg_type}", payload=dict(msg), source="avatar_ws", priority=Priority.HIGH)
            )
        elif msg_type == "chat_clear":
            if ws is not None:
                self._chat_clients.add(ws)
            self._chat_history.clear()
            self._pending_approval_card = None
            self._pending_approval_expires_at = 0.0
            if self._ctx.memory is not None and hasattr(self._ctx.memory, "clear_chat_messages"):
                try:
                    await asyncio.to_thread(self._ctx.memory.clear_chat_messages)
                except Exception:
                    logger.debug("Failed clearing persisted chat messages", exc_info=True)
            await self._ctx.bus.publish(
                Event(
                    topic="chat.clear",
                    payload={"source": "chat_window"},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
            await self._broadcast_chat(msg_chat_cleared())
        elif msg_type == "chat_cancel":
            if ws is not None:
                self._chat_clients.add(ws)
            await self._ctx.bus.publish(
                Event(
                    topic="chat.cancel",
                    payload={"source": "chat_window"},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
        elif msg_type == "approval_response":
            if ws is not None:
                self._chat_clients.add(ws)
            approval_id = msg.get("approval_id")
            decision = str(msg.get("decision", "") or "").strip().lower()
            if (
                isinstance(approval_id, str)
                and 1 <= len(approval_id.strip()) <= 128
                and decision in ("approve", "deny")
            ):
                await self._ctx.bus.publish(
                    Event(
                        topic="chat.approval_response",
                        payload={
                            "approval_id": approval_id.strip(),
                            "decision": decision,
                            "provenance": "user_explicit",
                            "surface": "chat_window",
                        },
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "project_cancel":
            if ws is not None:
                self._chat_clients.add(ws)
            raw_run_id = msg.get("run_id")
            if isinstance(raw_run_id, int) and not isinstance(raw_run_id, bool) and raw_run_id > 0:
                await self._ctx.bus.publish(
                    Event(
                        topic="project.cancel.requested",
                        payload={
                            "run_id": int(raw_run_id),
                            "provenance": "user_explicit",
                        },
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "avatar_clicked":
            button = str(msg.get("button", "left"))
            await self._ctx.bus.publish(
                Event(
                    topic="sense.avatar.clicked",
                    payload={"button": button},
                    source="avatar_ws",
                    priority=Priority.NORMAL,
                )
            )
        elif msg_type == "avatar_moved":
            await self._ctx.bus.publish(
                Event(
                    topic="sense.avatar.moved",
                    payload={
                        "x": int(msg.get("x", 0) or 0),
                        "y": int(msg.get("y", 0) or 0),
                        "edge": str(msg.get("edge", "")),
                        "offset_x": int(msg.get("offset_x", 0) or 0),
                        "offset_y": int(msg.get("offset_y", 0) or 0),
                    },
                    source="avatar_ws",
                    priority=Priority.NORMAL,
                )
            )
        elif msg_type == "avatar_poked":
            await self._ctx.bus.publish(
                Event(
                    topic="sense.avatar.poked",
                    payload={
                        "poke_count": max(1, int(msg.get("poke_count", 1) or 1)),
                    },
                    source="avatar_ws",
                    priority=Priority.NORMAL,
                )
            )
        elif msg_type == "avatar_patted":
            pat_count = max(1, int(msg.get("pat_count", 1) or 1))
            duration_s = max(0.0, float(msg.get("duration_s", 0.0) or 0.0))
            state = self._ctx.state
            if state is not None and getattr(state, "state_vector", None) is not None:
                sv = state.state_vector
                if hasattr(sv, "apply_event"):
                    sv.apply_event("avatar.patted", {"pat_count": pat_count, "duration_s": duration_s})
            await self._ctx.bus.publish(
                Event(
                    topic="sense.avatar.patted",
                    payload={"pat_count": pat_count, "duration_s": duration_s},
                    source="avatar_ws",
                    priority=Priority.NORMAL,
                )
            )
            await self._maybe_broadcast_inner_state()
        elif msg_type == "avatar_touched":
            zone = str(msg.get("zone", "head") or "head").strip().lower()
            gesture = str(msg.get("gesture", "pat") or "pat").strip().lower()
            intensity = max(1, int(msg.get("intensity", 1) or 1))
            if is_valid_touch_zone(zone) and is_valid_touch_gesture(gesture):
                state = self._ctx.state
                if state is not None and getattr(state, "state_vector", None) is not None:
                    sv = state.state_vector
                    if hasattr(sv, "apply_event"):
                        sv.apply_event(
                            "sense.avatar.touched",
                            {"zone": zone, "gesture": gesture, "intensity": intensity},
                        )
                if state is not None and getattr(state, "affect_engine", None) is not None:
                    try:
                        from core.affect import AppraisalClassifier

                        av = AppraisalClassifier.classify_bus_event(
                            "sense.avatar.touched",
                            {"zone": zone, "gesture": gesture, "intensity": intensity},
                        )
                        state.affect_engine.apply_appraisal_impulse(av, provenance="user_explicit")
                    except Exception:
                        pass
                await self._ctx.bus.publish(
                    Event(
                        topic="sense.avatar.touched",
                        payload={"zone": zone, "gesture": gesture, "intensity": intensity},
                        source="avatar_ws",
                        priority=Priority.NORMAL,
                    )
                )
                await self._maybe_broadcast_inner_state()
        elif msg_type == "request_personality":
            from core.personalities import is_valid_personality_with_custom

            raw_p = str(msg.get("personality", "") or "").strip().lower()
            state = self._ctx.state
            custom_map = getattr(getattr(state, "persona_settings", None), "custom_personalities", None)
            if is_valid_personality(raw_p) or is_valid_personality_with_custom(raw_p, custom_map):
                reason = str(msg.get("reason", "user") or "user")
                if state is not None and hasattr(state, "set_personality"):
                    state.set_personality(raw_p, reason=reason)
                await self._ctx.bus.publish(
                    Event(
                        topic="state.personality.set",
                        payload={"personality": raw_p, "reason": reason},
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "request_persona_settings":
            patch = msg.get("patch")
            if isinstance(patch, Mapping):
                reason = str(msg.get("reason", "user") or "user")
                state = self._ctx.state
                if state is not None and hasattr(state, "set_persona_settings"):
                    state.set_persona_settings(patch, persist_file=True)
                    voice_eng = getattr(state, "voice_engine", None)
                    if voice_eng is not None and hasattr(voice_eng, "set_enabled"):
                        voice_eng.set_enabled(
                            bool(state.persona_settings.voice_enabled),
                            hotkey=str(state.persona_settings.voice_hotkey or "ctrl+alt+v"),
                        )
                    await self._ctx.bus.publish(
                        Event(
                            topic="state.persona_settings.set",
                            payload={"settings": state.persona_settings.to_dict(), "reason": reason},
                            source="avatar_ws",
                            priority=Priority.HIGH,
                        )
                    )
        elif msg_type == "request_outfit":
            raw_o = str(msg.get("outfit", "") or "").strip()
            if raw_o:
                clean_o = sanitize_outfit_id(raw_o)
                reason = str(msg.get("reason", "user") or "user")
                state = self._ctx.state
                if state is not None and hasattr(state, "set_outfit"):
                    state.set_outfit(clean_o, reason=reason)
                await self._ctx.bus.publish(
                    Event(
                        topic="state.outfit.set",
                        payload={"outfit": clean_o, "reason": reason},
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "avatar_spatial_event":
            ev_name = str(msg.get("event", "") or "").strip()
            x = int(msg.get("x", 0) or 0)
            y = int(msg.get("y", 0) or 0)
            edge = str(msg.get("edge", "") or "")
            raw_mode = msg.get("spatial_mode")
            if isinstance(raw_mode, str) and is_valid_spatial_mode(raw_mode.strip()):
                self._spatial_mode = raw_mode.strip()
            await self._ctx.bus.publish(
                Event(
                    topic="sense.avatar.spatial",
                    payload={"event": ev_name, "x": x, "y": y, "edge": edge},
                    source="avatar_ws",
                    priority=Priority.NORMAL,
                )
            )
        elif msg_type == "set_spatial_mode":
            mode = str(msg.get("mode", "") or "").strip()
            if is_valid_spatial_mode(mode):
                await self._ctx.bus.publish(
                    Event(
                        topic="avatar.spatial_mode.set",
                        payload={"mode": mode, "reason": str(msg.get("reason", "user") or "user")},
                        source="avatar_ws",
                        priority=Priority.NORMAL,
                    )
                )
        elif msg_type == "get_perf_stats":
            if ws is not None:
                self._diag_clients.add(ws)
                self._overlay_clients.discard(ws)
                caller_req_id = msg.get("request_id")
                caller_req_str = str(caller_req_id) if caller_req_id is not None else None
                targets = [
                    c
                    for c in self._overlay_clients
                    if c in self._clients and c is not ws and c not in self._chat_clients and c not in self._diag_clients
                ]
                if not targets:
                    targets = [
                        c
                        for c in self._clients
                        if c is not ws and c not in self._chat_clients and c not in self._diag_clients
                    ]
                if not targets:
                    try:
                        await ws.send(
                            encode_message(
                                msg_perf_stats(
                                    paint_count=0,
                                    active_timers=0,
                                    anim_fps=0,
                                    request_id=caller_req_str,
                                )
                            )
                        )
                    except Exception:
                        self._clients.discard(ws)
                        self._diag_clients.discard(ws)
                else:
                    self._perf_seq += 1
                    internal_req_id = f"perf-{self._perf_seq}"
                    fut: asyncio.Future[tuple[int, int, int]] = asyncio.get_running_loop().create_future()
                    self._pending_perf_requests[internal_req_id] = fut
                    forward_encoded = encode_message(msg_get_perf_stats(request_id=internal_req_id))
                    sent_any = False
                    for target in targets:
                        try:
                            await target.send(forward_encoded)
                            sent_any = True
                            break
                        except Exception:
                            self._clients.discard(target)
                            self._overlay_clients.discard(target)
                    if not sent_any:
                        self._pending_perf_requests.pop(internal_req_id, None)
                        if not fut.done():
                            fut.cancel()
                        try:
                            await ws.send(
                                encode_message(
                                    msg_perf_stats(
                                        paint_count=0,
                                        active_timers=0,
                                        anim_fps=0,
                                        request_id=caller_req_str,
                                    )
                                )
                            )
                        except Exception:
                            self._clients.discard(ws)
                            self._diag_clients.discard(ws)
                    else:
                        task = asyncio.create_task(
                            self._relay_perf_stats_response(
                                ws=ws,
                                internal_req_id=internal_req_id,
                                caller_req_id=caller_req_str,
                                fut=fut,
                            )
                        )
                        self._perf_tasks.add(task)
                        task.add_done_callback(self._perf_tasks.discard)
        elif msg_type == "perf_stats":
            paint_count = max(0, int(msg.get("paint_count", 0) or 0))
            active_timers = max(0, int(msg.get("active_timers", 0) or 0))
            anim_fps = max(0, int(msg.get("anim_fps", 0) or 0))
            req_id = msg.get("request_id")
            fut: asyncio.Future[tuple[int, int, int]] | None = None
            if req_id is not None:
                fut = self._pending_perf_requests.get(str(req_id))
            if fut is None:
                for cand in self._pending_perf_requests.values():
                    if not cand.done():
                        fut = cand
                        break
            if fut is not None and not fut.done():
                fut.set_result((paint_count, active_timers, anim_fps))
        elif msg_type == "request_pose":
            pose = str(msg.get("pose", ""))
            if is_valid_pose(pose):
                await self._ctx.bus.publish(
                    Event(
                        topic="avatar.pose.set",
                        payload={"pose": pose},
                        source="avatar_ws",
                        priority=Priority.NORMAL,
                    )
                )
        elif msg_type == "set_contract":
            if bool(msg.get("clear", False)):
                completed = bool(msg.get("completed", False))
                state = self._ctx.state
                prev_goal = (
                    state.active_contract.goal
                    if state is not None and state.active_contract is not None
                    else ""
                )
                await self._ctx.bus.publish(
                    Event(
                        topic="state.contract.cleared",
                        payload={"completed": completed, "goal": prev_goal},
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
                if completed:
                    goal_l = prev_goal.lower()
                    tags: list[str] = []
                    if any(tok in goal_l for tok in ("code", "coding", "dev", "build", "debug")):
                        tags.append("coding")
                    elif any(tok in goal_l for tok in ("study", "read", "course", "research", "write")):
                        tags.append("study")
                    await self._ctx.bus.publish(
                        Event(
                            topic="reaction.intent",
                            payload={
                                "rule_id": "focus_contract",
                                "category": "contract_complete",
                                "pose": "hype",
                                "mood": "hype",
                                "delay_seconds": 0.4,
                                "priority": Priority.HIGH,
                                "tags": tags,
                                "context": {"goal": prev_goal or "that session"},
                                "user_triggered": True,
                                "require_breakpoint": False,
                            },
                            source="avatar_ws",
                            priority=Priority.HIGH,
                        )
                    )
            else:
                goal = str(msg.get("goal", "")).strip() or "Focus Session"
                keywords = msg.get("keywords", [])
                processes = msg.get("processes", [])
                await self._ctx.bus.publish(
                    Event(
                        topic="state.contract.set",
                        payload={
                            "goal": goal,
                            "keywords": list(keywords) if isinstance(keywords, list) else [],
                            "processes": list(processes) if isinstance(processes, list) else [],
                        },
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "toggle_snark_lock":
            raw_locked = msg.get("locked")
            state = self._ctx.state
            if raw_locked is None:
                locked = not bool(state.snark_locked) if state is not None else True
            else:
                locked = bool(raw_locked)
            await self._ctx.bus.publish(
                Event(
                    topic="state.snark_lock.set",
                    payload={"locked": locked, "reason": str(msg.get("reason", "user_toggle"))},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
        elif msg_type == "quick_reply":
            text = str(msg.get("text", "")).strip()
            include_vision = bool(msg.get("include_vision", False))
            if text:
                await self._record_and_broadcast_chat_message(
                    role="user",
                    text=text,
                    source="quick_reply",
                    used_vision=include_vision,
                )
                await self._ctx.bus.publish(
                    Event(
                        topic="user.quick_reply",
                        payload={
                            "text": text,
                            "include_vision": include_vision,
                            "provenance": "user_explicit",
                        },
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "toggle_privacy_mode":
            raw_enabled = msg.get("enabled")
            state = self._ctx.state
            if raw_enabled is None:
                enabled = not bool(getattr(state, "privacy_mode", False)) if state is not None else True
            else:
                enabled = bool(raw_enabled)
            await self._ctx.bus.publish(
                Event(
                    topic="state.privacy_mode.set",
                    payload={"enabled": enabled, "reason": str(msg.get("reason", "user_toggle"))},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
        elif msg_type == "toggle_screen_peek":
            raw_enabled = msg.get("enabled")
            state = self._ctx.state
            if raw_enabled is None:
                enabled = not bool(getattr(state, "allow_assistant_peek", True)) if state is not None else False
            else:
                enabled = bool(raw_enabled)
            await self._ctx.bus.publish(
                Event(
                    topic="state.screen_peek.set",
                    payload={"enabled": enabled, "reason": str(msg.get("reason", "user_toggle"))},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
        elif msg_type == "trigger_test_bubble":
            await self._ctx.bus.publish(
                Event(
                    topic="reaction.intent",
                    payload={
                        "rule_id": "tray_test",
                        "category": "idle_return",
                        "pose": "side_eye",
                        "mood": "side_eye",
                        "delay_seconds": 0.7,
                        "priority": Priority.HIGH,
                        "user_triggered": True,
                        "require_breakpoint": False,
                    },
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
        elif msg_type == "quit_app":
            logger.info("Received quit_app request from overlay")
            await self._ctx.bus.publish(
                Event(
                    topic="system.quit_requested",
                    payload={"reason": "tray_quit"},
                    source="avatar_ws",
                    priority=Priority.CRITICAL,
                )
            )

    async def _relay_perf_stats_response(
        self,
        *,
        ws: ServerConnection,
        internal_req_id: str,
        caller_req_id: str | None,
        fut: asyncio.Future[tuple[int, int, int]],
    ) -> None:
        try:
            paint_count, active_timers, anim_fps = await asyncio.wait_for(fut, timeout=1.0)
        except asyncio.TimeoutError:
            paint_count, active_timers, anim_fps = (0, 0, 0)
        except asyncio.CancelledError:
            return
        finally:
            self._pending_perf_requests.pop(internal_req_id, None)

        try:
            await ws.send(
                encode_message(
                    msg_perf_stats(
                        paint_count=paint_count,
                        active_timers=active_timers,
                        anim_fps=anim_fps,
                        request_id=caller_req_id,
                    )
                )
            )
        except Exception:
            self._clients.discard(ws)
            self._diag_clients.discard(ws)

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        if not self._clients:
            return
        encoded = encode_message(payload)
        clients = list(self._clients)
        results = await asyncio.gather(
            *(client.send(encoded) for client in clients),
            return_exceptions=True,
        )
        for client, res in zip(clients, results):
            if isinstance(res, Exception):
                self._clients.discard(client)
                self._chat_clients.discard(client)
                self._overlay_clients.discard(client)
                self._diag_clients.discard(client)

    async def _broadcast_chat(self, payload: dict[str, Any]) -> None:
        if not self._chat_clients:
            return
        encoded = encode_message(payload)
        clients = list(self._chat_clients)
        results = await asyncio.gather(
            *(client.send(encoded) for client in clients),
            return_exceptions=True,
        )
        for client, res in zip(clients, results):
            if isinstance(res, Exception):
                self._chat_clients.discard(client)
                self._clients.discard(client)
                self._overlay_clients.discard(client)
                self._diag_clients.discard(client)

    async def _record_and_broadcast_chat_message(
        self,
        *,
        role: str,
        text: str,
        pose: str | None = None,
        mood: str | None = None,
        source: str = "chat",
        provider: str = "",
        model: str = "",
        used_vision: bool = False,
    ) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            ts_val = time.time()
            msg_id: int | None = None
            if self._ctx is not None and self._ctx.memory is not None and hasattr(self._ctx.memory, "add_chat_message"):
                try:
                    saved = await asyncio.to_thread(
                        self._ctx.memory.add_chat_message,
                        role=role,
                        content=clean,
                        pose=pose,
                        mood=mood,
                        source=source,
                        provider=provider,
                        model=model,
                        used_vision=used_vision,
                        created_at=ts_val,
                    )
                    if isinstance(saved, dict) and saved.get("id") is not None:
                        msg_id = int(saved["id"])
                except Exception:
                    logger.debug("Failed persisting chat message", exc_info=True)

            payload = msg_chat_message(
                role=role,
                text=clean,
                pose=pose,
                mood=mood,
                source=source,
                provider=provider,
                model=model,
                used_vision=used_vision,
                msg_id=msg_id,
                ts=ts_val,
            )
            self._chat_history.append(
                {
                    "id": msg_id,
                    "role": str(role),
                    "text": clean,
                    "pose": pose,
                    "mood": mood,
                    "source": str(source),
                    "provider": str(provider),
                    "model": str(model),
                    "used_vision": bool(used_vision),
                    "ts": ts_val,
                }
            )
            await self._broadcast_chat(payload)

    async def _on_fullscreen_entered(self, event: Event) -> None:
        del event
        self._fullscreen_hidden = True
        await self._broadcast(
            msg_set_visibility(
                visible=False,
                suspend_render=True,
                reason="fullscreen_entered",
            )
        )
        if self._bubble_active:
            self._bubble_active = False
            await self._broadcast(msg_clear_bubble(reason="fullscreen_entered"))

    async def _on_fullscreen_exited(self, event: Event) -> None:
        del event
        self._fullscreen_hidden = False
        await self._broadcast(
            msg_set_visibility(
                visible=self.visible,
                suspend_render=not self.visible,
                reason="fullscreen_exited",
            )
        )

    async def _on_pose_set(self, event: Event) -> None:
        pose = str(event.payload.get("pose", ""))
        if not is_valid_pose(pose):
            logger.warning("Ignoring invalid pose %r", pose)
            return
        self._pose = pose
        transition_ms = int(event.payload.get("transition_ms", self._transition_ms))
        await self._broadcast(msg_set_pose(pose=pose, transition_ms=transition_ms))

    async def _on_prop_set(self, event: Event) -> None:
        prop = str(event.payload.get("prop", "")).strip().lower()
        if not is_valid_prop(prop):
            logger.warning("Ignoring invalid prop %r", prop)
            return
        enabled = bool(event.payload.get("enabled", False))
        next_props = set(self._props)
        if enabled:
            next_props.add(prop)
        else:
            next_props.discard(prop)
        if next_props == self._props:
            return
        self._props = next_props
        await self._broadcast(msg_set_props(normalize_props(self._props)))

    async def _on_props_set(self, event: Event) -> None:
        raw = event.payload.get("props", ())
        if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes)):
            return
        next_props = set(normalize_props(raw))
        if next_props == self._props:
            return
        self._props = next_props
        await self._broadcast(msg_set_props(normalize_props(self._props)))

    async def _on_visibility_set(self, event: Event) -> None:
        visible = bool(event.payload.get("visible", True))
        self._manual_hidden = not visible
        await self._broadcast(
            msg_set_visibility(
                visible=self.visible,
                suspend_render=not self.visible,
                reason=str(event.payload.get("reason", "manual")),
            )
        )
        if not self.visible and self._bubble_active:
            self._bubble_active = False
            await self._broadcast(msg_clear_bubble(reason="visibility_hidden"))

    async def _on_bubble_show(self, event: Event) -> None:
        if self._fullscreen_hidden or self._manual_hidden:
            return
        p = event.payload
        pose = p.get("pose")
        if isinstance(pose, str) and is_valid_pose(pose):
            self._pose = pose
        else:
            pose = None
        text = str(p.get("text", ""))
        mood = str(p["mood"]) if p.get("mood") else None
        self._bubble_active = True
        raw_actions = p.get("actions")
        actions_list = list(raw_actions) if isinstance(raw_actions, (list, tuple)) else None
        await self._broadcast(
            msg_show_bubble(
                text=text,
                pose=pose,
                delay_seconds=float(p.get("delay_seconds", 0.0)),
                duration_ms=int(p.get("duration_ms", self._default_bubble_duration_ms)),
                mood=mood,
                actions=actions_list,
            )
        )
        if text.strip():
            await self._record_and_broadcast_chat_message(
                role="assistant",
                text=text,
                pose=pose,
                mood=mood or pose,
                source=str(p.get("rule_id") or "bubble"),
            )

    async def _on_chat_assistant_reply(self, event: Event) -> None:
        p = event.payload
        pose = p.get("pose")
        if isinstance(pose, str) and is_valid_pose(pose):
            self._pose = pose
        else:
            pose = None
        mood = str(p["mood"]) if p.get("mood") else pose
        await self._record_and_broadcast_chat_message(
            role="assistant",
            text=str(p.get("text", "")),
            pose=pose,
            mood=mood,
            source=str(p.get("source") or "chat_window"),
            provider=str(p.get("provider") or ""),
            model=str(p.get("model") or ""),
            used_vision=bool(p.get("used_vision", False)),
        )

    async def _on_chat_status(self, event: Event) -> None:
        p = event.payload
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(
                msg_chat_status(
                    status=str(p.get("status", "idle")),
                    detail=str(p.get("detail", "")),
                )
            )

    async def _on_bubble_clear(self, event: Event) -> None:
        self._bubble_active = False
        await self._broadcast(msg_clear_bubble(reason=str(event.payload.get("reason", ""))))

    async def _on_state_sync(self, event: Event) -> None:
        if event.topic == "state.contract.cleared":
            await self._refresh_familiarity()
        await self._broadcast(
            msg_sync(
                pose=self._pose,
                visible=self.visible,
                suspend_render=not self.visible,
                reason="state_sync",
                **self._state_sync_kwargs(),
            )
        )

    async def _on_personality_event(self, event: Event) -> None:
        state = self._ctx.state if self._ctx is not None else None
        raw_p = str(
            event.payload.get(
                "personality",
                getattr(state, "personality", DEFAULT_PERSONALITY) if state is not None else DEFAULT_PERSONALITY,
            )
        ).strip().lower()
        p_norm = raw_p if is_valid_personality(raw_p) else DEFAULT_PERSONALITY
        reason = str(event.payload.get("reason", "state") or "state")
        await self._broadcast(msg_set_personality(p_norm, reason=reason))
        await self._on_state_sync(event)

    async def _on_outfit_event(self, event: Event) -> None:
        state = self._ctx.state if self._ctx is not None else None
        raw_o = str(
            event.payload.get(
                "outfit",
                getattr(state, "outfit", DEFAULT_OUTFIT) if state is not None else DEFAULT_OUTFIT,
            )
        )
        o_norm = sanitize_outfit_id(raw_o)
        reason = str(event.payload.get("reason", "state") or "state")
        await self._broadcast(
            msg_set_outfit(o_norm, available_outfits=_discover_outfits(), reason=reason)
        )
        await self._on_state_sync(event)

    async def _on_persona_settings_event(self, event: Event) -> None:
        state = self._ctx.state if self._ctx is not None else None
        raw_settings = event.payload.get("settings")
        if not isinstance(raw_settings, Mapping) and state is not None and hasattr(state, "persona_settings"):
            raw_settings = state.persona_settings.to_dict()
        if isinstance(raw_settings, Mapping):
            reason = str(event.payload.get("reason", "state") or "state")
            await self._broadcast(msg_set_persona_settings(raw_settings, reason=reason))
        await self._on_state_sync(event)

    async def _on_chat_tool_trace(self, event: Event) -> None:
        p = event.payload or {}
        payload = msg_tool_trace(
            trace_id=str(p.get("trace_id") or ""),
            tool_name=str(p.get("tool_name") or ""),
            status=str(p.get("status") or "running"),
            args_preview=str(p.get("args_preview") or ""),
            summary=str(p.get("summary") or ""),
            output_preview=str(p.get("output_preview") or ""),
            duration_ms=int(p.get("duration_ms") or 0),
        )
        async with self._chat_order_lock:
            await self._broadcast_chat(payload)

    async def _on_gui_ghost_set(self, event: Event) -> None:
        ghosted = bool((event.payload or {}).get("ghosted", False))
        await self._broadcast(msg_set_gui_ghost(ghosted))

    async def _on_chat_stream_start(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(
            msg_chat_stream_start(
                stream_id=str(p.get("stream_id") or ""),
                thread_id=str(p.get("thread_id") or "default"),
                surface=str(p.get("surface") or "chat_window"),
            )
        )

    async def _on_chat_stream_delta(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(
            msg_chat_stream_delta(
                stream_id=str(p.get("stream_id") or ""),
                delta=str(p.get("delta") or ""),
                thread_id=str(p.get("thread_id") or "default"),
                surface=str(p.get("surface") or "chat_window"),
            )
        )

    async def _on_chat_stream_end(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(
            msg_chat_stream_end(
                stream_id=str(p.get("stream_id") or ""),
                text=str(p.get("text") or ""),
                thread_id=str(p.get("thread_id") or "default"),
                surface=str(p.get("surface") or "chat_window"),
                mood=str(p.get("mood") or "chill"),
                provider=str(p.get("provider") or ""),
                model=str(p.get("model") or ""),
                subvocal=str(p.get("subvocal") or ""),
            )
        )

    async def _on_chat_artifact(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(msg_chat_artifact(p))

    async def _on_subagent_update(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(msg_subagent_update(p))

    async def _on_voice_state(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(
            msg_voice_state(
                state=str(p.get("state") or "idle"),
                level=float(p.get("level") or 0.0),
                live_mode=bool(p.get("live_mode", False)),
            )
        )

    async def _on_trust_mode_set(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(msg_set_trust_mode(str(p.get("trust_mode") or "full_auto")))

    async def _on_dnd_mode_set(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(msg_set_dnd_mode(bool(p.get("enabled", False))))

    async def _on_overlay_compact_set(self, event: Event) -> None:
        p = event.payload or {}
        await self._broadcast(msg_set_overlay_compact(bool(p.get("compact", False))))

    async def _on_ambient_set(self, event: Event) -> None:
        p = event.payload
        next_env = {
            "tint_name": str(p.get("tint_name", self._ambient_env["tint_name"])),
            "tint_hex": str(p.get("tint_hex", self._ambient_env["tint_hex"])),
            "tint_alpha": float(p.get("tint_alpha", self._ambient_env["tint_alpha"])),
            "lamp_mode": str(p.get("lamp_mode", self._ambient_env["lamp_mode"])),
            "posture_hint": str(p.get("posture_hint", self._ambient_env["posture_hint"])),
            "cadence_bpm": int(p.get("cadence_bpm", self._ambient_env["cadence_bpm"])),
            "tinkering_active": bool(p.get("tinkering_active", self._ambient_env["tinkering_active"])),
        }
        self._ambient_env = next_env
        await self._broadcast(
            msg_set_ambient_env(
                tint_name=next_env["tint_name"],
                tint_hex=next_env["tint_hex"],
                tint_alpha=next_env["tint_alpha"],
                lamp_mode=next_env["lamp_mode"],
                posture_hint=next_env["posture_hint"],
                cadence_bpm=next_env["cadence_bpm"],
                tinkering_active=next_env["tinkering_active"],
            )
        )
        await self._maybe_broadcast_inner_state()

    async def _on_window_geometry(self, event: Event) -> None:
        p = event.payload
        raw_rect = p.get("rect_phys", (0, 0, 0, 0))
        raw_mon = p.get("mon_rc_phys", (0, 0, 0, 0))
        rect_phys = [int(v) for v in raw_rect] if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4 else [0, 0, 0, 0]
        mon_rc_phys = [int(v) for v in raw_mon] if isinstance(raw_mon, (list, tuple)) and len(raw_mon) == 4 else [0, 0, 0, 0]
        await self._broadcast(
            msg_window_geometry(
                hwnd=int(p.get("hwnd", 0) or 0),
                rect_phys=rect_phys,
                mon_rc_phys=mon_rc_phys,
                is_maximized=bool(p.get("is_maximized", False)),
                is_shell=bool(p.get("is_shell", False)),
            )
        )

    async def _on_activity_status(self, event: Event) -> None:
        p = event.payload
        kind = str(p.get("kind", "idle") or "idle").strip()
        if not is_valid_activity_kind(kind):
            logger.warning("Ignoring invalid activity_status kind %r", kind)
            return
        label = str(p.get("label", "") or "")
        detail = str(p.get("detail", "") or "")
        self._activity_status = {"kind": kind, "label": label, "detail": detail}
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(
                msg_activity_status(kind=kind, label=label, detail=detail)
            )

    async def _on_spatial_mode_set(self, event: Event) -> None:
        p = event.payload
        mode = str(p.get("mode", "") or "").strip()
        if not is_valid_spatial_mode(mode):
            logger.warning("Ignoring invalid spatial_mode %r", mode)
            return
        reason = str(p.get("reason", "auto") or "auto")
        self._spatial_mode = mode
        if self._ctx is not None and self._ctx.state is not None and hasattr(self._ctx.state, "set_fact"):
            self._ctx.state.set_fact("avatar.spatial_mode", mode)
        await self._broadcast(msg_set_spatial_mode(mode=mode, reason=reason))

    async def _on_auto_grounded_set(self, event: Event) -> None:
        del event
        await self._broadcast(
            msg_sync(
                pose=self._pose,
                visible=self.visible,
                suspend_render=not self.visible,
                reason="auto_grounded_sync",
                **self._state_sync_kwargs(),
            )
        )
        await self._maybe_broadcast_inner_state(force=True)

    async def _on_frustration_set(self, event: Event) -> None:
        del event
        await self._broadcast(
            msg_sync(
                pose=self._pose,
                visible=self.visible,
                suspend_render=not self.visible,
                reason="frustration_sync",
                **self._state_sync_kwargs(),
            )
        )
        await self._maybe_broadcast_inner_state(force=True)

    async def _on_state_vector_updated(self, event: Event) -> None:
        raw_derived = event.payload.get("derived") if isinstance(event.payload, Mapping) else None
        overrides = raw_derived if isinstance(raw_derived, Mapping) else None
        has_recoil = bool(overrides and "recoil_seq" in overrides)
        force = (event.source != "sensory_choreographer") or has_recoil
        await self._maybe_broadcast_inner_state(force=force, derived_overrides=overrides)

    async def _on_approval_requested(self, event: Event) -> None:
        p = event.payload
        try:
            payload = msg_approval_request(
                approval_id=str(p.get("approval_id", "") or ""),
                tool_name=str(p.get("tool_name", "") or ""),
                title=str(p.get("title", "") or ""),
                summary=str(p.get("summary", "") or ""),
                details=p.get("details") or (),
                risk=str(p.get("risk", "medium") or "medium"),
                expires_in_s=float(p.get("expires_in_s", 90.0)),
            )
        except (TypeError, ValueError) as exc:
            logger.warning("Ignoring invalid approval.requested payload: %s", exc)
            return

        self._pending_approval_card = {
            "approval_id": payload["approval_id"],
            "tool_name": payload["tool_name"],
            "title": payload["title"],
            "summary": payload["summary"],
            "details": [dict(d) for d in payload["details"]],
            "risk": payload["risk"],
        }
        self._pending_approval_expires_at = time.monotonic() + float(payload["expires_in_s"])
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(payload)

    async def _on_approval_resolved(self, event: Event) -> None:
        p = event.payload
        try:
            payload = msg_approval_resolved(
                approval_id=str(p.get("approval_id", "") or ""),
                outcome=str(p.get("outcome", "") or ""),
            )
        except (TypeError, ValueError) as exc:
            logger.warning("Ignoring invalid approval.resolved payload: %s", exc)
            return

        if (
            self._pending_approval_card is not None
            and self._pending_approval_card.get("approval_id") == payload["approval_id"]
        ):
            self._pending_approval_card = None
            self._pending_approval_expires_at = 0.0
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(payload)

    async def _on_project_run_started(self, event: Event) -> None:
        p = event.payload
        raw_rid = p.get("run_id")
        if isinstance(raw_rid, bool) or raw_rid is None:
            return
        try:
            run_id = int(raw_rid)
        except (TypeError, ValueError):
            return
        slug = str(p.get("slug", "") or "")
        mode = str(p.get("mode", "") or "").strip()
        summary = f"Starting ({mode})..." if mode else "Starting..."
        self._active_project_run = {
            "run_id": run_id,
            "slug": slug,
            "index": 0,
            "summary": summary,
            "status": "running",
        }
        payload = msg_project_progress(
            run_id=run_id,
            index=0,
            summary=summary,
            status="running",
            slug=slug,
        )
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(payload)

    async def _on_project_run_progress(self, event: Event) -> None:
        p = event.payload
        raw_rid = p.get("run_id")
        raw_idx = p.get("index", 0)
        if isinstance(raw_rid, bool) or raw_rid is None or isinstance(raw_idx, bool):
            return
        try:
            run_id = int(raw_rid)
            index = int(raw_idx)
        except (TypeError, ValueError):
            return
        slug = str(p.get("slug", "") or "")
        if not slug and self._active_project_run is not None and self._active_project_run.get("run_id") == run_id:
            slug = str(self._active_project_run.get("slug", "") or "")
        summary = str(p.get("summary", "") or "")
        self._active_project_run = {
            "run_id": run_id,
            "slug": slug,
            "index": index,
            "summary": summary,
            "status": "running",
        }
        payload = msg_project_progress(
            run_id=run_id,
            index=index,
            summary=summary,
            status="running",
            slug=slug,
        )
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(payload)

    async def _on_project_run_finished(self, event: Event) -> None:
        p = event.payload
        raw_rid = p.get("run_id")
        if isinstance(raw_rid, bool) or raw_rid is None:
            return
        try:
            run_id = int(raw_rid)
        except (TypeError, ValueError):
            return
        slug = str(p.get("slug", "") or "")
        if not slug and self._active_project_run is not None and self._active_project_run.get("run_id") == run_id:
            slug = str(self._active_project_run.get("slug", "") or "")
        if self._active_project_run is None or self._active_project_run.get("run_id") == run_id:
            self._active_project_run = None
        payload = msg_project_progress(
            run_id=run_id,
            index=-1,
            summary="",
            status="finished",
            slug=slug,
        )
        if self._chat_order_lock is None:
            self._chat_order_lock = asyncio.Lock()
        async with self._chat_order_lock:
            await self._broadcast_chat(payload)
