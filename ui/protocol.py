from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

PROTOCOL_VERSION: int = 2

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
    "rsi_wrench",
    "zzz",
)

VALID_SPATIAL_MODES: tuple[str, ...] = (
    "perched_window",
    "edge_peek",
    "taskbar_dock",
    "free_pinned",
)

VALID_ACTIVITY_KINDS: tuple[str, ...] = (
    "idle",
    "focus",
    "worker_job",
    "rsi",
    "music",
    "project",
)

VALID_APPROVAL_RISKS: tuple[str, ...] = ("low", "medium", "high")
VALID_APPROVAL_DECISIONS: tuple[str, ...] = ("approve", "deny")
VALID_APPROVAL_OUTCOMES: tuple[str, ...] = (
    "approved",
    "denied",
    "expired",
    "superseded",
    "stale",
)
VALID_PROJECT_PROGRESS_STATUSES: tuple[str, ...] = ("running", "finished")

OVERLAY_WINDOW_TITLE = "DesktopFriendOverlay"
QUICK_REPLY_WINDOW_TITLE = "DesktopFriendQuickReply"
CHAT_WINDOW_TITLE = "Desktop Friend — Chat"
MEMORY_VIEWER_WINDOW_TITLE = "Desktop Friend — Memory Viewer"
COMPANION_WINDOW_TITLES: frozenset[str] = frozenset(
    {
        OVERLAY_WINDOW_TITLE,
        QUICK_REPLY_WINDOW_TITLE,
        CHAT_WINDOW_TITLE,
        MEMORY_VIEWER_WINDOW_TITLE,
    }
)


def is_valid_pose(pose: str) -> bool:
    """Return True if pose is one of the 7 supported sprite poses."""
    return pose in VALID_POSES


def is_valid_prop(prop: str) -> bool:
    """Return True if prop is one of the supported silent overlay props."""
    return prop in VALID_PROPS


def is_valid_spatial_mode(mode: str) -> bool:
    """Return True if mode is one of the supported v2 spatial anchoring modes."""
    return mode in VALID_SPATIAL_MODES


def is_valid_activity_kind(kind: str) -> bool:
    """Return True if kind is one of the supported v2 chat activity status kinds."""
    return kind in VALID_ACTIVITY_KINDS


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
    protocol_version: int = PROTOCOL_VERSION,
    auto_grounded: bool | None = None,
    spatial_mode: str | None = None,
    state_vector: Mapping[str, Any] | None = None,
    ambient_env: Mapping[str, Any] | None = None,
    familiarity: Mapping[str, Any] | None = None,
    activity_status: Mapping[str, Any] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "sync",
        "protocol_version": int(protocol_version),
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
    if auto_grounded is not None:
        payload["auto_grounded"] = bool(auto_grounded)
    if spatial_mode is not None:
        payload["spatial_mode"] = str(spatial_mode)
    if state_vector is not None:
        payload["state_vector"] = dict(state_vector)
    if ambient_env is not None:
        payload["ambient_env"] = dict(ambient_env)
    if familiarity is not None:
        payload["familiarity"] = dict(familiarity)
    if activity_status is not None:
        payload["activity_status"] = dict(activity_status)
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


def msg_set_inner_state(
    *,
    axes: Mapping[str, float],
    derived: Mapping[str, Any],
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_inner_state",
        "axes": {str(k): float(v) for k, v in axes.items()},
        "derived": dict(derived),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_ambient_env(
    *,
    tint_name: str,
    tint_hex: str,
    tint_alpha: float,
    lamp_mode: str,
    posture_hint: str,
    cadence_bpm: int,
    tinkering_active: bool,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_ambient_env",
        "tint_name": str(tint_name),
        "tint_hex": str(tint_hex),
        "tint_alpha": float(tint_alpha),
        "lamp_mode": str(lamp_mode),
        "posture_hint": str(posture_hint),
        "cadence_bpm": int(cadence_bpm),
        "tinkering_active": bool(tinkering_active),
        "ts": time.time() if ts is None else ts,
    }


def msg_window_geometry(
    *,
    hwnd: int,
    rect_phys: Sequence[int],
    mon_rc_phys: Sequence[int],
    is_maximized: bool,
    is_shell: bool,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "window_geometry",
        "hwnd": int(hwnd),
        "rect_phys": [int(v) for v in rect_phys],
        "mon_rc_phys": [int(v) for v in mon_rc_phys],
        "is_maximized": bool(is_maximized),
        "is_shell": bool(is_shell),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_spatial_mode(
    *,
    mode: str,
    reason: str = "auto",
    ts: float | None = None,
) -> dict[str, Any]:
    mode_norm = str(mode).strip()
    if mode_norm not in VALID_SPATIAL_MODES:
        raise ValueError(f"Invalid spatial_mode: {mode!r}. Expected one of {VALID_SPATIAL_MODES}")
    return {
        "type": "set_spatial_mode",
        "mode": mode_norm,
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }


def msg_activity_status(
    *,
    kind: str,
    label: str,
    detail: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    kind_norm = str(kind).strip()
    if kind_norm not in VALID_ACTIVITY_KINDS:
        raise ValueError(f"Invalid activity_status kind: {kind!r}. Expected one of {VALID_ACTIVITY_KINDS}")
    return {
        "type": "activity_status",
        "kind": kind_norm,
        "label": str(label),
        "detail": str(detail),
        "ts": time.time() if ts is None else ts,
    }


def msg_avatar_patted(
    *,
    pat_count: int = 1,
    duration_s: float = 0.0,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "avatar_patted",
        "pat_count": max(1, int(pat_count)),
        "duration_s": max(0.0, float(duration_s)),
        "ts": time.time() if ts is None else ts,
    }


def msg_avatar_spatial_event(
    *,
    event: str,
    x: int = 0,
    y: int = 0,
    edge: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "avatar_spatial_event",
        "event": str(event),
        "x": int(x),
        "y": int(y),
        "edge": str(edge),
        "ts": time.time() if ts is None else ts,
    }


def msg_get_perf_stats(
    *,
    request_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "get_perf_stats",
        "ts": time.time() if ts is None else ts,
    }
    if request_id is not None:
        payload["request_id"] = str(request_id)
    return payload


def msg_approval_request(
    *,
    approval_id: str,
    tool_name: str,
    title: str,
    summary: str,
    details: Sequence[Mapping[str, Any]],
    risk: str,
    expires_in_s: float,
    ts: float | None = None,
) -> dict[str, Any]:
    clean_id = str(approval_id or "").strip()
    if not clean_id:
        raise ValueError("approval_id must not be empty")
    clean_tool = str(tool_name or "").strip()
    if not clean_tool:
        raise ValueError("tool_name must not be empty")
    risk_norm = str(risk or "").strip().lower()
    if risk_norm not in VALID_APPROVAL_RISKS:
        raise ValueError(f"Invalid approval risk: {risk!r}. Expected one of {VALID_APPROVAL_RISKS}")
    if isinstance(details, (str, bytes, Mapping)) or not isinstance(details, Iterable):
        raise ValueError("details must be a sequence of {'label', 'value'} mappings")
    norm_details: list[dict[str, str]] = []
    for idx, item in enumerate(details):
        if not isinstance(item, Mapping):
            raise ValueError(f"details[{idx}] must be a mapping")
        if "label" not in item or "value" not in item:
            raise ValueError(f"details[{idx}] must contain 'label' and 'value'")
        raw_lbl = item["label"]
        raw_val = item["value"]
        if raw_lbl is None or raw_val is None:
            raise ValueError(f"details[{idx}] label and value must not be None")
        lbl = str(raw_lbl).strip()
        val = str(raw_val).strip()
        if not lbl or not val:
            raise ValueError(f"details[{idx}] label and value must be non-empty strings")
        norm_details.append({"label": lbl, "value": val})
    if isinstance(expires_in_s, bool):
        raise ValueError("expires_in_s must be numeric")
    raw_expires = float(expires_in_s)
    if not math.isfinite(raw_expires):
        raise ValueError("expires_in_s must be finite")
    eff_expires = max(0.0, raw_expires)
    return {
        "type": "approval_request",
        "approval_id": clean_id,
        "tool_name": clean_tool,
        "title": str(title),
        "summary": str(summary),
        "details": norm_details,
        "risk": risk_norm,
        "expires_in_s": eff_expires,
        "ts": time.time() if ts is None else ts,
    }


def msg_approval_response(
    *,
    approval_id: str,
    decision: str,
    ts: float | None = None,
) -> dict[str, Any]:
    clean_id = str(approval_id or "").strip()
    if not clean_id:
        raise ValueError("approval_id must not be empty")
    decision_norm = str(decision or "").strip().lower()
    if decision_norm not in VALID_APPROVAL_DECISIONS:
        raise ValueError(f"Invalid approval decision: {decision!r}. Expected one of {VALID_APPROVAL_DECISIONS}")
    return {
        "type": "approval_response",
        "approval_id": clean_id,
        "decision": decision_norm,
        "ts": time.time() if ts is None else ts,
    }


def msg_approval_resolved(
    *,
    approval_id: str,
    outcome: str,
    ts: float | None = None,
) -> dict[str, Any]:
    clean_id = str(approval_id or "").strip()
    if not clean_id:
        raise ValueError("approval_id must not be empty")
    outcome_norm = str(outcome or "").strip().lower()
    if outcome_norm not in VALID_APPROVAL_OUTCOMES:
        raise ValueError(f"Invalid approval outcome: {outcome!r}. Expected one of {VALID_APPROVAL_OUTCOMES}")
    return {
        "type": "approval_resolved",
        "approval_id": clean_id,
        "outcome": outcome_norm,
        "ts": time.time() if ts is None else ts,
    }


def msg_project_progress(
    *,
    run_id: int,
    index: int,
    summary: str,
    status: str = "running",
    slug: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    if isinstance(run_id, bool):
        raise ValueError("run_id must be an integer")
    if isinstance(index, bool):
        raise ValueError("index must be an integer")
    status_norm = str(status or "").strip().lower()
    if status_norm not in VALID_PROJECT_PROGRESS_STATUSES:
        raise ValueError(
            f"Invalid project progress status: {status!r}. Expected one of {VALID_PROJECT_PROGRESS_STATUSES}"
        )
    return {
        "type": "project_progress",
        "run_id": int(run_id),
        "index": int(index),
        "summary": str(summary),
        "status": status_norm,
        "slug": str(slug),
        "ts": time.time() if ts is None else ts,
    }


def msg_project_cancel(
    *,
    run_id: int,
    ts: float | None = None,
) -> dict[str, Any]:
    if isinstance(run_id, bool) or int(run_id) <= 0:
        raise ValueError(f"run_id must be a positive integer, got {run_id!r}")
    return {
        "type": "project_cancel",
        "run_id": int(run_id),
        "ts": time.time() if ts is None else ts,
    }


def msg_perf_stats(
    *,
    paint_count: int,
    active_timers: int,
    anim_fps: int,
    request_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "perf_stats",
        "paint_count": max(0, int(paint_count)),
        "active_timers": max(0, int(active_timers)),
        "anim_fps": max(0, int(anim_fps)),
        "ts": time.time() if ts is None else ts,
    }
    if request_id is not None:
        payload["request_id"] = str(request_id)
    return payload
