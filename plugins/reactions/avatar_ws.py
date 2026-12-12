from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
import time
from collections.abc import Iterable
from typing import Any, Callable

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from core.bus import Event, Priority
from core.loader import PluginContext, reaction
from ui.protocol import (
    decode_message,
    encode_message,
    is_valid_pose,
    is_valid_prop,
    msg_chat_cleared,
    msg_chat_history,
    msg_chat_message,
    msg_chat_status,
    msg_clear_bubble,
    msg_set_pose,
    msg_set_props,
    msg_set_visibility,
    msg_show_bubble,
    msg_shutdown,
    msg_sync,
    normalize_props,
)

logger = logging.getLogger(__name__)


@reaction("avatar_ws", description="Loopback WebSocket bridge for the detached PySide6 overlay")
class AvatarWsReaction:
    """Authoritative overlay state broadcaster over ws://127.0.0.1:8765."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._server: Server | None = None
        self._clients: set[ServerConnection] = set()
        self._chat_clients: set[ServerConnection] = set()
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
        ]
        logger.info("Avatar WebSocket server listening on ws://%s:%d", host, self.bound_port)

    async def stop(self) -> None:
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()

        if self._clients and not self._suppress_shutdown_broadcast:
            await self._broadcast(msg_shutdown())

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        self._clients.clear()
        self._chat_clients.clear()

    def _state_sync_kwargs(self) -> dict[str, Any]:
        state = self._ctx.state if self._ctx is not None else None
        props = normalize_props(self._props)
        if state is None:
            return {"props": props}
        contract = state.active_contract.to_dict() if state.active_contract is not None else None
        return {
            "snark_locked": bool(state.snark_locked),
            "active_contract": contract,
            "privacy_mode": bool(getattr(state, "privacy_mode", False)),
            "allow_assistant_peek": bool(getattr(state, "allow_assistant_peek", True)),
            "props": props,
        }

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

    async def _dispatch_client_msg(self, msg: dict[str, Any], *, ws: ServerConnection | None = None) -> None:
        if self._ctx is None:
            return
        msg_type = msg.get("type")
        if msg_type == "hello":
            client_kind = str(msg.get("client", "overlay")).strip().lower()
            if client_kind == "chat" and ws is not None:
                self._chat_clients.add(ws)
            logger.info("Client connected (kind=%s, pid=%s, pose=%s)", client_kind, msg.get("pid"), msg.get("pose"))
        elif msg_type == "chat_history_request":
            if ws is not None:
                self._chat_clients.add(ws)
                limit = max(1, min(200, int(msg.get("limit", 100) or 100)))
                history_slice = list(self._chat_history)[-limit:]
                try:
                    await ws.send(encode_message(msg_chat_history(messages=history_slice)))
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
            if text:
                await self._record_and_broadcast_chat_message(
                    role="user",
                    text=text,
                    source="chat_window",
                    used_vision=include_vision,
                )
                await self._ctx.bus.publish(
                    Event(
                        topic="user.quick_reply",
                        payload={
                            "text": text,
                            "include_vision": include_vision,
                            "provenance": "user_explicit",
                            "surface": "chat_window",
                            "requested_mode": req_mode,
                        },
                        source="avatar_ws",
                        priority=Priority.HIGH,
                    )
                )
        elif msg_type == "chat_clear":
            if ws is not None:
                self._chat_clients.add(ws)
            self._chat_history.clear()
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
        await self._broadcast(
            msg_show_bubble(
                text=text,
                pose=pose,
                delay_seconds=float(p.get("delay_seconds", 0.0)),
                duration_ms=int(p.get("duration_ms", self._default_bubble_duration_ms)),
                mood=mood,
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
        del event
        await self._broadcast(
            msg_sync(
                pose=self._pose,
                visible=self.visible,
                suspend_render=not self.visible,
                reason="state_sync",
                **self._state_sync_kwargs(),
            )
        )
