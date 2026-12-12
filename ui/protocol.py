from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from typing import Any

VALID_POSES: tuple[str, ...] = (
    "chill",
    "copilot",
    "side_eye",
    "exasperated",
    "hype",
    "grounded",
    "sleepy",
)

VALID_PROPS: tuple[str, ...] = (
    "headphones",
    "coffee",
    "notebook",
    "zzz",
)

OVERLAY_WINDOW_TITLE = "DesktopFriendOverlay"
QUICK_REPLY_WINDOW_TITLE = "DesktopFriendQuickReply"
CHAT_WINDOW_TITLE = "Desktop Friend — Chat"
COMPANION_WINDOW_TITLES: frozenset[str] = frozenset(
    {OVERLAY_WINDOW_TITLE, QUICK_REPLY_WINDOW_TITLE, CHAT_WINDOW_TITLE}
)


def is_valid_pose(pose: str) -> bool:
    """Return True if pose is one of the 7 supported sprite poses."""
    return pose in VALID_POSES


def is_valid_prop(prop: str) -> bool:
    """Return True if prop is one of the supported silent overlay props."""
    return prop in VALID_PROPS


def normalize_props(props: Iterable[str]) -> list[str]:
    """Return deduplicated valid props ordered in canonical draw order."""
    requested = {str(p).strip().lower() for p in props if str(p).strip()}
    return [prop for prop in VALID_PROPS if prop in requested]


def encode_message(msg: Mapping[str, Any]) -> str:
    """Serialize a protocol message dict into compact UTF-8 JSON."""
    return json.dumps(msg, separators=(",", ":"), ensure_ascii=False)


def decode_message(raw: str | bytes) -> dict[str, Any] | None:
    """Parse JSON protocol payload, returning None if malformed or missing 'type'."""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    msg_type = data.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        return None
    return data


def msg_sync(
    *,
    pose: str,
    visible: bool,
    suspend_render: bool,
    reason: str = "initial",
    snark_locked: bool | None = None,
    active_contract: dict[str, Any] | None = None,
    privacy_mode: bool | None = None,
    allow_assistant_peek: bool | None = None,
    props: list[str] | tuple[str, ...] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "sync",
        "pose": pose,
        "visible": bool(visible),
        "suspend_render": bool(suspend_render),
        "reason": reason,
        "ts": time.time() if ts is None else ts,
    }
    if snark_locked is not None:
        payload["snark_locked"] = bool(snark_locked)
    if active_contract is not None or snark_locked is not None:
        payload["active_contract"] = active_contract
    if privacy_mode is not None:
        payload["privacy_mode"] = bool(privacy_mode)
    if allow_assistant_peek is not None:
        payload["allow_assistant_peek"] = bool(allow_assistant_peek)
    if props is not None:
        payload["props"] = normalize_props(props)
    return payload


def msg_set_props(
    props: list[str] | tuple[str, ...],
    *,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_props",
        "props": normalize_props(props),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_pose(
    *,
    pose: str,
    transition_ms: int = 220,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_pose",
        "pose": pose,
        "transition_ms": int(transition_ms),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_visibility(
    *,
    visible: bool,
    suspend_render: bool,
    reason: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_visibility",
        "visible": bool(visible),
        "suspend_render": bool(suspend_render),
        "reason": reason,
        "ts": time.time() if ts is None else ts,
    }


def msg_shutdown(ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "shutdown",
        "ts": time.time() if ts is None else ts,
    }


def msg_hello(*, pid: int, pose: str, client: str = "overlay", ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "hello",
        "pid": int(pid),
        "pose": pose,
        "client": str(client),
        "ts": time.time() if ts is None else ts,
    }


def msg_avatar_clicked(button: str = "left", ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "avatar_clicked",
        "button": button,
        "ts": time.time() if ts is None else ts,
    }


def msg_request_pose(pose: str, ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "request_pose",
        "pose": pose,
        "ts": time.time() if ts is None else ts,
    }


def msg_quit_app(ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "quit_app",
        "ts": time.time() if ts is None else ts,
    }


def msg_show_bubble(
    *,
    text: str,
    pose: str | None = None,
    delay_seconds: float = 0.0,
    duration_ms: int = 5500,
    mood: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "show_bubble",
        "text": str(text),
        "pose": pose,
        "delay_seconds": max(0.0, float(delay_seconds)),
        "duration_ms": max(500, int(duration_ms)),
        "mood": mood,
        "ts": time.time() if ts is None else ts,
    }


def msg_clear_bubble(*, reason: str = "", ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "clear_bubble",
        "reason": reason,
        "ts": time.time() if ts is None else ts,
    }


def msg_set_contract(
    *,
    goal: str = "",
    keywords: list[str] | tuple[str, ...] = (),
    processes: list[str] | tuple[str, ...] = (),
    clear: bool = False,
    completed: bool = False,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_contract",
        "goal": str(goal),
        "keywords": [str(k) for k in keywords],
        "processes": [str(p) for p in processes],
        "clear": bool(clear),
        "completed": bool(completed),
        "ts": time.time() if ts is None else ts,
    }


def msg_toggle_snark_lock(
    *,
    locked: bool | None = None,
    reason: str = "user_toggle",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "toggle_snark_lock",
        "locked": None if locked is None else bool(locked),
        "reason": reason,
        "ts": time.time() if ts is None else ts,
    }


def msg_trigger_test_bubble(*, ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "trigger_test_bubble",
        "ts": time.time() if ts is None else ts,
    }


def msg_quick_reply(
    *,
    text: str,
    include_vision: bool = False,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "quick_reply",
        "text": str(text),
        "include_vision": bool(include_vision),
        "ts": time.time() if ts is None else ts,
    }


def msg_toggle_privacy_mode(
    *,
    enabled: bool | None = None,
    reason: str = "user_toggle",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "toggle_privacy_mode",
        "enabled": None if enabled is None else bool(enabled),
        "reason": reason,
        "ts": time.time() if ts is None else ts,
    }


def msg_toggle_screen_peek(
    *,
    enabled: bool | None = None,
    reason: str = "user_toggle",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "toggle_screen_peek",
        "enabled": None if enabled is None else bool(enabled),
        "reason": reason,
        "ts": time.time() if ts is None else ts,
    }


def msg_avatar_moved(
    *,
    x: int,
    y: int,
    edge: str = "",
    offset_x: int = 0,
    offset_y: int = 0,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "avatar_moved",
        "x": int(x),
        "y": int(y),
        "edge": str(edge),
        "offset_x": int(offset_x),
        "offset_y": int(offset_y),
        "ts": time.time() if ts is None else ts,
    }


def msg_avatar_poked(
    *,
    poke_count: int,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "avatar_poked",
        "poke_count": max(1, int(poke_count)),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_send(
    *,
    text: str,
    include_vision: bool = False,
    mode: str = "auto",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_send",
        "text": str(text),
        "include_vision": bool(include_vision),
        "mode": str(mode),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_history_request(
    *,
    limit: int = 100,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_history_request",
        "limit": max(1, int(limit)),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_clear(*, ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "chat_clear",
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_cancel(*, ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "chat_cancel",
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_message(
    *,
    role: str,
    text: str,
    pose: str | None = None,
    mood: str | None = None,
    source: str = "chat",
    provider: str = "",
    model: str = "",
    used_vision: bool = False,
    msg_id: int | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_message",
        "role": str(role),
        "text": str(text),
        "pose": pose,
        "mood": mood,
        "source": str(source),
        "provider": str(provider),
        "model": str(model),
        "used_vision": bool(used_vision),
        "id": msg_id,
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_status(
    *,
    status: str,
    detail: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_status",
        "status": str(status),
        "detail": str(detail),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_history(
    *,
    messages: list[dict[str, Any]],
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_history",
        "messages": list(messages),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_cleared(*, ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "chat_cleared",
        "ts": time.time() if ts is None else ts,
    }
