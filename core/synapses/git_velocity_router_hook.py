"""Synapse hook routing read-only git thrash velocity signals into router telemetry alerts."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
import hashlib
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any

from core.bus import Event, Priority
from plugins.senses.git_velocity_sense import GitVelocitySense, assess_workspace_velocity, is_blocked_secret_path

logger = logging.getLogger("kiri.synapses.git_velocity_router_hook")
EVENT_TOPIC = "router.git_velocity.thrash"
_ACTIVE_TASK_KINDS = frozenset({"", "coding", "debugging"})
_DEFAULT_COOLDOWN_S, _HIGH_CHURN_THRESHOLD = 15.0, 80
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SECRET_RE = re.compile(
    r"(?i)(?:bearer\s+[A-Za-z0-9._\-]+|\b(?:sk|rk|pk|ghp|gho|AIza)[A-Za-z0-9_\-]{6,}\b"
    r"|(?<![A-Za-z0-9_])AQ\.[A-Za-z0-9._\-]{8,}|\b[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)\s*=\s*\S+)"
)
_LOCK = threading.RLock()
_BUS: Any | None = None
_SENSE: GitVelocitySense | None = None
_COOLDOWN_S: float = _DEFAULT_COOLDOWN_S
_LAST_PROBED: dict[str, tuple[float, dict[str, Any]]] = {}
_RECENT_SIGNALS: deque[dict[str, Any]] = deque(maxlen=32)


def _sanitize_text(value: Any, *, max_len: int = 160) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", _SECRET_RE.sub("[redacted]", str(value or ""))).split())
    out = " ".join("[redacted]" if is_blocked_secret_path(t.strip("(),:;")) else t for t in cleaned.split(" ")).strip()
    return out[:max_len] if len(out) > max_len else out


def _sanitize_hot_files(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        raw_path = str(row.get("path") or "").replace("\\", "/").strip()
        if not raw_path or is_blocked_secret_path(raw_path):
            continue
        out.append({"path": _sanitize_text(raw_path, max_len=140), "revisits": max(0, int(row.get("revisits") or 0)),
                    "churn": max(0, int(row.get("churn") or 0)), "commit_touches": max(0, int(row.get("commit_touches") or 0))})
    return out


def configure_hook(*, bus: Any | None = None, sense: GitVelocitySense | None = None, cooldown_s: float | None = None) -> None:
    global _BUS, _SENSE, _COOLDOWN_S
    with _LOCK:
        _BUS = bus if bus is not None else _BUS
        _SENSE = sense if sense is not None else _SENSE
        _COOLDOWN_S = max(0.0, float(cooldown_s)) if cooldown_s is not None else _COOLDOWN_S


def _reset_hook_state() -> None:
    global _BUS, _SENSE, _COOLDOWN_S
    with _LOCK:
        _BUS, _SENSE, _COOLDOWN_S = None, None, _DEFAULT_COOLDOWN_S
        _LAST_PROBED.clear()
        _RECENT_SIGNALS.clear()


def _get_recent_signals(limit: int = 16) -> list[dict[str, Any]]:
    with _LOCK:
        return [dict(item) for item in list(_RECENT_SIGNALS)[-max(1, int(limit)):]]


def _compute_routing_signal(assessment: Mapping[str, Any], *, task_kind: str, high_churn_threshold: int) -> dict[str, Any]:
    hot_files = _sanitize_hot_files(assessment.get("hot_files") or ())
    dirty_files = [_sanitize_text(p, max_len=140) for p in (assessment.get("dirty_files") or ()) if p and not is_blocked_secret_path(str(p))]
    reasons = [_sanitize_text(r, max_len=140) for r in (assessment.get("reasons") or ()) if str(r or "").strip()]
    thrash_score = round(min(1.0, max(0.0, float(assessment.get("thrash_score") or 0.0))), 3)
    edit_churn = max(0, int(assessment.get("edit_churn") or 0))
    max_revisit, revert_count = max(0, int(assessment.get("max_revisit_streak") or 0)), max(0, int(assessment.get("revert_indicators") or 0))
    high_churn = edit_churn >= max(1, int(high_churn_threshold))
    should_emit = bool(assessment.get("ok")) and (bool(assessment.get("thrashing")) or high_churn)
    if should_emit and (thrash_score >= 0.70 or revert_count >= 2 or (task_kind == "debugging" and thrash_score >= 0.55)):
        alert_level, routing_hint = "critical", "pause_and_stabilize"
    elif should_emit:
        alert_level, routing_hint = "elevated", "verify_before_edit"
    else:
        alert_level, routing_hint = "none", "normal"
    ws_name = _sanitize_text(Path(str(assessment.get("workspace") or "")).name or "workspace", max_len=64)
    hot_paths = ",".join(row["path"] for row in hot_files[:3])
    signal_id = hashlib.sha1(f"{ws_name}|{task_kind}|{alert_level}|{edit_churn}|{hot_paths}".encode("utf-8", errors="replace")).hexdigest()[:12]
    top_label = hot_files[0]["path"] if hot_files else "workspace"
    alert_message = f"[{alert_level}] churn={edit_churn}, revisits={max_revisit}, reverts={revert_count} ({top_label})" if should_emit else ""
    return {
        "signal_id": signal_id, "topic": EVENT_TOPIC, "workspace": ws_name, "task_kind": task_kind,
        "emitted": should_emit, "cached": False, "skipped": False, "alert_level": alert_level, "routing_hint": routing_hint,
        "thrashing": bool(assessment.get("thrashing")), "high_churn": high_churn, "thrash_score": thrash_score,
        "edit_churn": edit_churn, "max_revisit_streak": max_revisit, "revert_indicators": revert_count,
        "failure_streak": max(0, int(assessment.get("failure_streak") or 0)), "hot_files": hot_files,
        "dirty_files": dirty_files, "reasons": reasons, "alert_message": alert_message,
        "skipped_secret_files": max(0, int(assessment.get("skipped_secret_files") or 0)), "read_only": True,
    }


def emit_thrash_signal(
    workspace: Path | str, *, task_kind: str = "", bus: Any | None = None, sense_instance: GitVelocitySense | None = None,
    snapshot: Mapping[str, Any] | None = None, failure_events: Sequence[Mapping[str, Any]] | None = None,
    now: float | None = None, clock: Callable[[], float] = time.monotonic, threshold: float = 0.45,
    high_churn_threshold: int = _HIGH_CHURN_THRESHOLD, cooldown_s: float | None = None, force: bool = False,
) -> dict[str, Any]:
    """Evaluate read-only git thrash velocity and emit a redacted routing alert event on high churn."""
    kind = str(task_kind or "").strip().lower()
    if snapshot is None and not force and kind not in _ACTIVE_TASK_KINDS:
        return {"topic": EVENT_TOPIC, "task_kind": kind, "emitted": False, "cached": False, "skipped": True,
                "reason": "non_code_task_kind", "alert_level": "none", "routing_hint": "normal", "read_only": True}
    ts_now, ws_key = float(clock() if now is None else now), str(Path(workspace).resolve(strict=False)).lower()
    with _LOCK:
        eff_bus, eff_sense = (bus if bus is not None else _BUS), (sense_instance if sense_instance is not None else _SENSE)
        eff_cooldown = _COOLDOWN_S if cooldown_s is None else max(0.0, float(cooldown_s))
        cached_entry = _LAST_PROBED.get(ws_key)
        if snapshot is None and not force and cached_entry is not None and (ts_now - cached_entry[0]) < eff_cooldown:
            return {**cached_entry[1], "task_kind": kind, "emitted": False, "cached": True}
    assessment = assess_workspace_velocity(workspace, failure_events=failure_events, now=ts_now, threshold=threshold, sense_instance=eff_sense, snapshot=snapshot)
    payload = _compute_routing_signal(assessment, task_kind=kind, high_churn_threshold=high_churn_threshold)
    with _LOCK:
        _LAST_PROBED[ws_key] = (ts_now, dict(payload))
        if payload["emitted"]:
            _RECENT_SIGNALS.append(dict(payload))
    if payload["emitted"] and eff_bus is not None and hasattr(eff_bus, "emit_nowait"):
        priority = Priority.HIGH if payload["alert_level"] == "critical" else Priority.NORMAL
        try:
            eff_bus.emit_nowait(Event(topic=EVENT_TOPIC, payload=dict(payload), source="git_velocity_router_hook", priority=priority))
        except Exception as exc:
            logger.debug("Failed to emit git thrash routing event: %s", exc)
    return payload
