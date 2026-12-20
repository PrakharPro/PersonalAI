from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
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
VALID_WORKER_WS_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "completed",
    "succeeded",
    "failed",
    "cancelled",
    "requeued",
)
VALID_SHELL_JOB_STATUSES: tuple[str, ...] = ("running", "completed", "failed", "killed")
VALID_RSI_WS_STATUSES: tuple[str, ...] = (
    "queued",
    "diagnosing",
    "planning",
    "building",
    "verifying",
    "queued_for_merge",
    "merging",
    "ready_to_merge",
    "merged",
    "rejected",
    "failed",
    "rolled_back",
    "cancelled",
    "running",
    "succeeded",
)

DEFAULT_PERSONALITY: str = "normal"
DEFAULT_OUTFIT: str = "casual"

VALID_PERSONALITIES: tuple[str, ...] = (
    "normal",
    "sweet",
    "boring",
    "energetic",
    "angry",
    "scary",
    "yandere",
    "dangerous",
    "pervert",
)

PERSONALITY_LABELS: dict[str, str] = {
    "normal": "Normal",
    "sweet": "Sweet",
    "boring": "Boring",
    "energetic": "Energetic",
    "angry": "Angry",
    "scary": "Scary",
    "yandere": "Yandere",
    "dangerous": "Dangerous",
    "pervert": "Pervert",
}

VALID_TOUCH_ZONES: tuple[str, ...] = ("head", "shoulder", "sides", "body")
VALID_TOUCH_GESTURES: tuple[str, ...] = ("pat", "tap", "tickle", "poke", "bonk")

OVERLAY_WINDOW_TITLE = "DesktopFriendOverlay"
QUICK_REPLY_WINDOW_TITLE = "DesktopFriendQuickReply"
SNIP_OVERLAY_WINDOW_TITLE = "KiriScreenSnipOverlay"
CHAT_WINDOW_TITLE = "Desktop Friend — Chat"
WORKBENCH_WINDOW_TITLE = "Kiri Workbench"
MEMORY_VIEWER_WINDOW_TITLE = "Desktop Friend — Memory Viewer"
SETTINGS_STUDIO_WINDOW_TITLE = "Desktop Friend — Settings Studio"
COMPANION_WINDOW_TITLES: frozenset[str] = frozenset(
    {
        OVERLAY_WINDOW_TITLE,
        QUICK_REPLY_WINDOW_TITLE,
        SNIP_OVERLAY_WINDOW_TITLE,
        CHAT_WINDOW_TITLE,
        WORKBENCH_WINDOW_TITLE,
        MEMORY_VIEWER_WINDOW_TITLE,
        SETTINGS_STUDIO_WINDOW_TITLE,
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


def is_valid_personality(personality: str) -> bool:
    """Return True if personality is one of the supported persona IDs."""
    return str(personality or "").strip().lower() in VALID_PERSONALITIES


def sanitize_outfit_id(outfit: str, *, default: str = DEFAULT_OUTFIT) -> str:
    """Normalize an outfit folder slug to lowercase [a-z0-9_-]{1,40}, falling back to default."""
    raw = str(outfit or "").strip().lower()
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-"))[:40].strip("_-")
    if not cleaned:
        return default
    return cleaned


def is_valid_touch_zone(zone: str) -> bool:
    """Return True if zone is one of the supported body interaction zones."""
    return str(zone or "").strip().lower() in VALID_TOUCH_ZONES


def is_valid_touch_gesture(gesture: str) -> bool:
    """Return True if gesture is one of the supported body touch gestures."""
    return str(gesture or "").strip().lower() in VALID_TOUCH_GESTURES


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
    personality: str | None = None,
    outfit: str | None = None,
    available_outfits: Sequence[Mapping[str, Any]] | None = None,
    persona_settings: Mapping[str, Any] | None = None,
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
    if personality is not None:
        p_norm = str(personality).strip().lower()
        payload["personality"] = p_norm if is_valid_personality(p_norm) else DEFAULT_PERSONALITY
    if outfit is not None:
        payload["outfit"] = sanitize_outfit_id(outfit)
    if available_outfits is not None:
        payload["available_outfits"] = [dict(item) for item in available_outfits if isinstance(item, Mapping)]
    if persona_settings is not None:
        payload["persona_settings"] = dict(persona_settings)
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
    actions: Sequence[Mapping[str, Any]] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "show_bubble",
        "text": str(text),
        "pose": pose,
        "delay_seconds": max(0.0, float(delay_seconds)),
        "duration_ms": max(500, int(duration_ms)),
        "mood": mood,
        "ts": time.time() if ts is None else ts,
    }
    if actions:
        out["actions"] = [dict(a) for a in actions if isinstance(a, Mapping)]
    return out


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


def _normalize_protocol_attachments(
    attachments: Sequence[Mapping[str, Any] | str] | None,
) -> list[dict[str, Any]]:
    if not attachments:
        return []
    norm_att: list[dict[str, Any]] = []
    for a in attachments:
        if isinstance(a, Mapping):
            norm_att.append(dict(a))
        elif isinstance(a, str) and a.strip():
            p = a.strip()
            ext = Path(p).suffix.lower()
            kind = "image" if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif") else "file"
            norm_att.append({"path": p, "name": Path(p).name or p, "kind": kind})
    return norm_att


def msg_quick_reply(
    *,
    text: str,
    include_vision: bool = False,
    stream_mode: bool | None = None,
    surface: str | None = None,
    thread_id: str | None = None,
    attachments: Sequence[Mapping[str, Any] | str] | None = None,
    context_refs: Sequence[Mapping[str, Any]] | None = None,
    active_window: Mapping[str, Any] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "quick_reply",
        "text": str(text),
        "include_vision": bool(include_vision),
        "ts": time.time() if ts is None else ts,
    }
    if stream_mode is not None:
        payload["stream_mode"] = bool(stream_mode)
    if surface is not None and str(surface).strip():
        payload["surface"] = str(surface).strip()
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    norm_att = _normalize_protocol_attachments(attachments)
    if norm_att:
        payload["attachments"] = norm_att
    if context_refs:
        norm_refs = [dict(r) for r in context_refs if isinstance(r, Mapping)]
        if norm_refs:
            payload["context_refs"] = norm_refs
    if isinstance(active_window, Mapping) and active_window:
        payload["active_window"] = dict(active_window)
    return payload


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
    attachments: Sequence[Mapping[str, Any] | str] | None = None,
    stream_mode: bool | None = None,
    surface: str | None = None,
    thread_id: str | None = None,
    context_refs: Sequence[Mapping[str, Any]] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "chat_send",
        "text": str(text),
        "include_vision": bool(include_vision),
        "mode": str(mode),
        "ts": time.time() if ts is None else ts,
    }
    if stream_mode is not None:
        payload["stream_mode"] = bool(stream_mode)
    if surface is not None and str(surface).strip():
        payload["surface"] = str(surface).strip()
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    norm_att = _normalize_protocol_attachments(attachments)
    if norm_att:
        payload["attachments"] = norm_att
    if context_refs:
        norm_refs = [dict(r) for r in context_refs if isinstance(r, Mapping)]
        if norm_refs:
            payload["context_refs"] = norm_refs
    return payload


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


def msg_chat_cancel(
    *,
    thread_id: str | None = None,
    stream_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "chat_cancel",
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    if stream_id is not None and str(stream_id).strip():
        payload["stream_id"] = str(stream_id).strip()
    return payload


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
    thread_id: str | None = None,
    stream_id: str | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    tool_traces: Sequence[Mapping[str, Any]] | None = None,
    shade_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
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
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    if stream_id is not None and str(stream_id).strip():
        payload["stream_id"] = str(stream_id).strip()
    if attachments:
        norm_atts = [dict(a) for a in attachments if isinstance(a, Mapping)]
        if norm_atts:
            payload["attachments"] = norm_atts
    if tool_traces:
        norm_traces = [dict(t) for t in tool_traces if isinstance(t, Mapping)]
        if norm_traces:
            payload["tool_traces"] = norm_traces
    if isinstance(shade_meta, Mapping) and shade_meta:
        payload["shade_meta"] = dict(shade_meta)
    return payload


def msg_chat_status(
    *,
    status: str,
    detail: str = "",
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "chat_status",
        "status": str(status),
        "detail": str(detail),
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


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
    thread_id: str | None = None,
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
    payload: dict[str, Any] = {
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
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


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
    thread_id: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    clean_id = str(approval_id or "").strip()
    if not clean_id:
        raise ValueError("approval_id must not be empty")
    outcome_norm = str(outcome or "").strip().lower()
    if outcome_norm not in VALID_APPROVAL_OUTCOMES:
        raise ValueError(f"Invalid approval outcome: {outcome!r}. Expected one of {VALID_APPROVAL_OUTCOMES}")
    payload: dict[str, Any] = {
        "type": "approval_resolved",
        "approval_id": clean_id,
        "outcome": outcome_norm,
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    if str(reason or "").strip():
        payload["reason"] = str(reason).strip()
    return payload


def msg_project_progress(
    *,
    run_id: int,
    index: int,
    summary: str,
    status: str = "running",
    slug: str = "",
    ts: float | None = None,
    thread_id: str | None = None,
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
    payload: dict[str, Any] = {
        "type": "project_progress",
        "run_id": int(run_id),
        "index": int(index),
        "summary": str(summary),
        "status": status_norm,
        "slug": str(slug),
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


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


def msg_set_personality(
    personality: str,
    *,
    reason: str = "user",
    ts: float | None = None,
) -> dict[str, Any]:
    p_norm = str(personality or "").strip().lower()
    if not is_valid_personality(p_norm):
        raise ValueError(f"Invalid personality: {personality!r}. Expected one of {VALID_PERSONALITIES}")
    return {
        "type": "set_personality",
        "personality": p_norm,
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }


def msg_request_personality(
    personality: str,
    *,
    reason: str = "user",
    ts: float | None = None,
) -> dict[str, Any]:
    p_norm = str(personality or "").strip().lower()
    if not is_valid_personality(p_norm):
        raise ValueError(f"Invalid personality: {personality!r}. Expected one of {VALID_PERSONALITIES}")
    return {
        "type": "request_personality",
        "personality": p_norm,
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_outfit(
    outfit: str,
    *,
    available_outfits: Sequence[Mapping[str, Any]] | None = None,
    reason: str = "user",
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "set_outfit",
        "outfit": sanitize_outfit_id(outfit),
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }
    if available_outfits is not None:
        payload["available_outfits"] = [dict(item) for item in available_outfits if isinstance(item, Mapping)]
    return payload


def msg_request_outfit(
    outfit: str,
    *,
    reason: str = "user",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "request_outfit",
        "outfit": sanitize_outfit_id(outfit),
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }


def msg_avatar_touched(
    *,
    zone: str,
    gesture: str,
    intensity: int = 1,
    ts: float | None = None,
) -> dict[str, Any]:
    zone_norm = str(zone or "").strip().lower()
    gesture_norm = str(gesture or "").strip().lower()
    if not is_valid_touch_zone(zone_norm):
        raise ValueError(f"Invalid touch zone: {zone!r}. Expected one of {VALID_TOUCH_ZONES}")
    if not is_valid_touch_gesture(gesture_norm):
        raise ValueError(f"Invalid touch gesture: {gesture!r}. Expected one of {VALID_TOUCH_GESTURES}")
    return {
        "type": "avatar_touched",
        "zone": zone_norm,
        "gesture": gesture_norm,
        "intensity": max(1, int(intensity)),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_persona_settings(
    settings: Mapping[str, Any],
    *,
    reason: str = "user",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_persona_settings",
        "settings": dict(settings),
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }


def msg_request_persona_settings(
    patch: Mapping[str, Any],
    *,
    reason: str = "user",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "request_persona_settings",
        "patch": dict(patch),
        "reason": str(reason),
        "ts": time.time() if ts is None else ts,
    }


def msg_tool_trace(
    *,
    trace_id: str,
    tool_name: str,
    status: str,
    args_preview: str = "",
    summary: str = "",
    output_preview: str = "",
    duration_ms: int = 0,
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "tool_trace",
        "trace_id": str(trace_id),
        "tool_name": str(tool_name),
        "status": str(status),
        "args_preview": str(args_preview),
        "summary": str(summary),
        "output_preview": str(output_preview),
        "duration_ms": max(0, int(duration_ms)),
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_set_gui_ghost(
    ghosted: bool,
    *,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_gui_ghost",
        "ghosted": bool(ghosted),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_stream_start(
    *,
    stream_id: str,
    thread_id: str = "default",
    surface: str = "chat_window",
    ts: float | None = None,
    shade_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "chat_stream_start",
        "stream_id": str(stream_id),
        "thread_id": str(thread_id or "default"),
        "surface": str(surface or "chat_window"),
        "ts": time.time() if ts is None else ts,
    }
    if isinstance(shade_meta, Mapping) and shade_meta:
        payload["shade_meta"] = dict(shade_meta)
    return payload


def msg_chat_stream_delta(
    *,
    stream_id: str,
    delta: str,
    thread_id: str = "default",
    surface: str = "chat_window",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_stream_delta",
        "stream_id": str(stream_id),
        "thread_id": str(thread_id or "default"),
        "delta": str(delta),
        "surface": str(surface or "chat_window"),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_stream_end(
    *,
    stream_id: str,
    text: str = "",
    thread_id: str = "default",
    surface: str = "chat_window",
    mood: str | None = "chill",
    provider: str = "",
    model: str = "",
    subvocal: str = "",
    ts: float | None = None,
    cancelled: bool = False,
    shade_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "chat_stream_end",
        "stream_id": str(stream_id),
        "thread_id": str(thread_id or "default"),
        "surface": str(surface or "chat_window"),
        "text": str(text),
        "mood": str(mood or "chill"),
        "provider": str(provider or ""),
        "model": str(model or ""),
        "subvocal": str(subvocal or ""),
        "ts": time.time() if ts is None else ts,
    }
    if cancelled:
        payload["cancelled"] = True
    if isinstance(shade_meta, Mapping) and shade_meta:
        payload["shade_meta"] = dict(shade_meta)
    return payload


def msg_chat_artifact(
    artifact: Mapping[str, Any],
    *,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_artifact",
        "artifact": dict(artifact),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_trust_mode(
    trust_mode: str,
    *,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_trust_mode",
        "trust_mode": str(trust_mode or "full_auto"),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_dnd_mode(
    enabled: bool,
    *,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_dnd_mode",
        "enabled": bool(enabled),
        "ts": time.time() if ts is None else ts,
    }


def msg_set_overlay_compact(
    compact: bool,
    *,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "set_overlay_compact",
        "compact": bool(compact),
        "ts": time.time() if ts is None else ts,
    }


def msg_voice_state(
    *,
    state: str,
    level: float = 0.0,
    live_mode: bool = False,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "voice_state",
        "state": str(state or "idle"),
        "level": max(0.0, min(1.0, float(level))),
        "live_mode": bool(live_mode),
        "ts": time.time() if ts is None else ts,
    }


def msg_subagent_update(
    subagent: Mapping[str, Any],
    *,
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "subagent_update",
        "subagent": dict(subagent),
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_worker_job_update(
    *,
    job_id: int | str,
    job_type: str,
    status: str,
    title: str = "",
    summary: str = "",
    error: str = "",
    duration_ms: int = 0,
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    status_norm = str(status or "").strip().lower()
    if status_norm not in VALID_WORKER_WS_STATUSES:
        raise ValueError(
            f"Invalid worker job status: {status!r}. Expected one of {VALID_WORKER_WS_STATUSES}"
        )
    payload: dict[str, Any] = {
        "type": "worker_job_update",
        "job_id": job_id,
        "job_type": str(job_type),
        "status": status_norm,
        "title": str(title),
        "summary": str(summary),
        "error": str(error),
        "duration_ms": max(0, int(duration_ms)),
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_shell_job_update(
    *,
    task_id: str,
    command: str,
    status: str,
    pid: int | None = None,
    returncode: int | None = None,
    stdout_tail: str = "",
    stderr_tail: str = "",
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    status_norm = str(status or "").strip().lower()
    if status_norm not in VALID_SHELL_JOB_STATUSES:
        raise ValueError(
            f"Invalid shell job status: {status!r}. Expected one of {VALID_SHELL_JOB_STATUSES}"
        )
    payload: dict[str, Any] = {
        "type": "shell_job_update",
        "task_id": str(task_id),
        "command": str(command),
        "status": status_norm,
        "pid": pid,
        "returncode": returncode,
        "stdout_tail": str(stdout_tail or "")[-2000:],
        "stderr_tail": str(stderr_tail or "")[-2000:],
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_rsi_run_update(
    *,
    run_id: int | str,
    status: str,
    phase: str = "",
    summary: str = "",
    score_before: float | None = None,
    score_after: float | None = None,
    builder_backend: str = "",
    campaign_id: int | None = None,
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    status_norm = str(status or "").strip().lower()
    if status_norm not in VALID_RSI_WS_STATUSES:
        raise ValueError(
            f"Invalid RSI run status: {status!r}. Expected one of {VALID_RSI_WS_STATUSES}"
        )
    payload: dict[str, Any] = {
        "type": "rsi_run_update",
        "run_id": run_id,
        "status": status_norm,
        "phase": str(phase),
        "summary": str(summary),
        "score_before": score_before,
        "score_after": score_after,
        "ts": time.time() if ts is None else ts,
    }
    if builder_backend:
        payload["builder_backend"] = str(builder_backend)
    if campaign_id is not None:
        payload["campaign_id"] = int(campaign_id)
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_rsi_campaign_update(
    *,
    campaign_id: int,
    goal: str = "",
    status: str = "running",
    total_runs: int = 0,
    completed_runs: int = 0,
    merged_runs: int = 0,
    failed_runs: int = 0,
    run_ids: Sequence[int] = (),
    ts: float | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "rsi_campaign_update",
        "campaign_id": int(campaign_id),
        "goal": str(goal),
        "status": str(status or "running").strip().lower(),
        "total_runs": max(0, int(total_runs)),
        "completed_runs": max(0, int(completed_runs)),
        "merged_runs": max(0, int(merged_runs)),
        "failed_runs": max(0, int(failed_runs)),
        "run_ids": [int(r) for r in run_ids],
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_rsi_merge_queue_update(
    *,
    queued_run_ids: Sequence[int] = (),
    merging_run_id: int | None = None,
    merged_run_ids: Sequence[int] = (),
    pending_restart: bool = False,
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "rsi_merge_queue_update",
        "queued_run_ids": [int(r) for r in queued_run_ids],
        "merging_run_id": int(merging_run_id) if merging_run_id is not None else None,
        "merged_run_ids": [int(r) for r in merged_run_ids],
        "pending_restart": bool(pending_restart),
        "ts": time.time() if ts is None else ts,
    }


def msg_agent_todos_update(
    *,
    items: Sequence[Mapping[str, Any]],
    thread_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "agent_todos_update",
        "items": [dict(item) for item in items if isinstance(item, Mapping)],
        "ts": time.time() if ts is None else ts,
    }
    if thread_id is not None and str(thread_id).strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_thread_updated(
    *,
    thread_id: str,
    title: str,
    pinned: bool = False,
    workspace_path: str = "",
    updated_at: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "thread_updated",
        "thread_id": str(thread_id),
        "title": str(title),
        "pinned": bool(pinned),
        "workspace_path": str(workspace_path),
        "updated_at": str(updated_at),
        "ts": time.time() if ts is None else ts,
    }


def msg_bubble_action_click(
    *,
    action_id: str,
    label: str = "",
    prompt: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "bubble_action_click",
        "action_id": str(action_id),
        "label": str(label),
        "prompt": str(prompt),
        "ts": time.time() if ts is None else ts,
    }


def msg_chat_stream_thinking(
    *,
    stream_id: str,
    delta: str,
    thread_id: str = "default",
    surface: str = "chat_window",
    ts: float | None = None,
) -> dict[str, Any]:
    return {
        "type": "chat_stream_thinking",
        "stream_id": str(stream_id),
        "thread_id": str(thread_id or "default"),
        "delta": str(delta),
        "surface": str(surface or "chat_window"),
        "ts": time.time() if ts is None else ts,
    }


def msg_workbench_navigate(
    *,
    route: str = "chat",
    thread_id: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "workbench_navigate",
        "route": str(route or "chat").strip().lower() or "chat",
        "ts": time.time() if ts is None else ts,
    }
    if str(thread_id or "").strip():
        payload["thread_id"] = str(thread_id).strip()
    return payload


def msg_voice_ptt_toggle(
    *,
    active: bool | None = None,
    reason: str = "spotlight",
    ts: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "voice_ptt_toggle",
        "reason": str(reason or "spotlight"),
        "ts": time.time() if ts is None else ts,
    }
    if active is not None:
        payload["active"] = bool(active)
    return payload
