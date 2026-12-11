from __future__ import annotations

import json
import time
from collections.abc import Mapping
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

OVERLAY_WINDOW_TITLE = "DesktopFriendOverlay"


def is_valid_pose(pose: str) -> bool:
    """Return True if pose is one of the 7 supported sprite poses."""
    return pose in VALID_POSES


def encode_message(msg: Mapping[str, Any]) -> str:
    """Serialize a protocol message dict into compact JSON."""
    return json.dumps(msg, separators=(",", ":"))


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
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "sync",
        "pose": pose,
        "visible": bool(visible),
        "suspend_render": bool(suspend_render),
        "reason": reason,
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


def msg_hello(*, pid: int, pose: str, ts: float | None = None) -> dict[str, Any]:
    return {
        "type": "hello",
        "pid": int(pid),
        "pose": pose,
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
