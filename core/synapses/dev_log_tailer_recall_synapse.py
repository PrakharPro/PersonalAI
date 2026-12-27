"""Event-driven synapse bridging dev-log tailer events into TemporalRecallEngine."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from core.security.arena_secret_redactor import redact_text
from plugins.senses.dev_log_tailer import is_blocked_secret_path

logger = logging.getLogger("kiri.synapses.dev_log_tailer_recall")

DEV_LOG_RECALL_TOPICS: tuple[str, ...] = (
    "sense.dev_log.traceback",
    "sense.dev_log.edit_thrash",
)


def _clean_text(value: Any, *, max_len: int = 2000) -> str:
    txt = str(value or "").strip()
    if len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt


def format_dev_log_memory_entry(
    payload: Mapping[str, Any],
    *,
    topic: str = "sense.dev_log.traceback",
) -> dict[str, str] | None:
    """Convert a dev-log tailer event payload into a secret-redacted recall entry."""
    if not isinstance(payload, Mapping):
        return None

    log_path = str(
        payload.get("log_path") or payload.get("file_path") or payload.get("path") or ""
    ).strip()
    if log_path and is_blocked_secret_path(log_path):
        return None

    topic_str = str(topic or "sense.dev_log.traceback").strip()
    runtime = str(payload.get("runtime") or "").strip().lower()
    app_name = f"dev_log_tailer:{runtime}" if runtime else "dev_log_tailer"

    is_traceback = (
        topic_str.endswith(".traceback")
        or bool(payload.get("exception_type"))
        or bool(payload.get("frames"))
        or bool(payload.get("snippet"))
    )
    is_thrash = (
        topic_str.endswith(".edit_thrash")
        or "edit_count" in payload
        or "churn_count" in payload
        or bool(payload.get("thrash"))
    )

    lines: list[str] = []
    if is_thrash and not (topic_str.endswith(".traceback") and payload.get("exception_type")):
        edit_count = payload.get("edit_count") or payload.get("churn_count") or payload.get("count") or 0
        window_s = payload.get("window_s")
        target = str(payload.get("file_path") or log_path or payload.get("target") or "workspace").strip()
        summary = _clean_text(payload.get("summary") or payload.get("message") or "", max_len=500)
        window_title = f"edit_thrash ({edit_count}x) @ {target}"
        lines.append(f"[edit_thrash] edits={edit_count} target={target}")
        if window_s is not None:
            lines.append(f"window_s={window_s}")
        if summary:
            lines.append(f"summary: {summary}")
    elif is_traceback:
        exc_type = str(payload.get("exception_type") or "Error").strip()
        message = _clean_text(payload.get("message") or "", max_len=500)
        top_frame = _clean_text(payload.get("top_frame") or "", max_len=240)
        fingerprint = str(payload.get("fingerprint") or "").strip()
        occurrences = payload.get("occurrences")
        snippet = _clean_text(payload.get("snippet") or "", max_len=1600)
        window_title = f"{exc_type} @ {top_frame}" if top_frame else (f"{exc_type} @ {log_path}" if log_path else exc_type)
        header = f"[traceback] {exc_type}: {message}" if message else f"[traceback] {exc_type}"
        lines.append(header)
        if top_frame:
            lines.append(f"top_frame: {top_frame}")
        if log_path:
            lines.append(f"log_path: {log_path}")
        if occurrences is not None:
            lines.append(f"occurrences: {occurrences}")
        if fingerprint:
            lines.append(f"fingerprint: {fingerprint}")
        if snippet:
            lines.append(snippet)
    else:
        summary = _clean_text(
            payload.get("summary") or payload.get("message") or payload.get("content") or "",
            max_len=1200,
        )
        window_title = f"dev_log @ {log_path}" if log_path else "dev_log"
        if summary:
            lines.append(f"[dev_log] {summary}")
        if log_path:
            lines.append(f"log_path: {log_path}")

    redacted_title = _clean_text(redact_text(window_title), max_len=300)
    redacted_url = _clean_text(redact_text(log_path), max_len=1000)
    redacted_content = _clean_text(redact_text("\n".join(lines)), max_len=2400)

    if not redacted_content and not redacted_title:
        return None
    return {
        "app_name": app_name,
        "window_title": redacted_title,
        "url": redacted_url,
        "content": redacted_content,
    }


def ingest_dev_log_event(
    engine: Any,
    payload: Mapping[str, Any],
    *,
    topic: str = "sense.dev_log.traceback",
    dedup_window_s: float = 300.0,
) -> dict[str, Any] | None:
    """Format, redact, and persist a dev-log tailer event into TemporalRecallEngine."""
    record_fn = getattr(engine, "record_snapshot", None)
    if not callable(record_fn):
        raise ValueError("engine must expose callable record_snapshot().")
    entry = format_dev_log_memory_entry(payload, topic=topic)
    if entry is None:
        return None
    return record_fn(
        "terminal",
        entry["content"],
        app_name=entry["app_name"],
        window_title=entry["window_title"],
        url=entry["url"],
        dedup_window_s=dedup_window_s,
    )


def register_dev_log_tailer_recall_hook(
    engine: Any,
    *,
    bus: Any = None,
    dedup_window_s: float = 300.0,
) -> dict[str, Any]:
    """Subscribe TemporalRecallEngine to dev-log tailer sense events idempotently."""
    if engine is None:
        raise ValueError("engine must not be None.")

    target_bus = bus if bus is not None else getattr(engine, "_bus", None)
    attached_ids: set[int] | None = getattr(engine, "_dev_log_tailer_bus_ids", None)
    if attached_ids is None:
        attached_ids = set()
        try:
            setattr(engine, "_dev_log_tailer_bus_ids", attached_ids)
        except Exception:
            pass

    if target_bus is None or not callable(getattr(target_bus, "subscribe", None)):
        return {
            "registered": True,
            "attached": False,
            "topics": list(DEV_LOG_RECALL_TOPICS),
            "unsubscribers": [],
        }

    bus_id = id(target_bus)
    if bus_id in attached_ids:
        return {
            "registered": True,
            "attached": True,
            "topics": list(DEV_LOG_RECALL_TOPICS),
            "unsubscribers": [],
        }

    def _on_dev_log_event(ev: Any) -> None:
        try:
            payload = getattr(ev, "payload", None)
            topic = str(getattr(ev, "topic", "sense.dev_log.traceback") or "sense.dev_log.traceback")
            if isinstance(payload, Mapping):
                ingest_dev_log_event(engine, payload, topic=topic, dedup_window_s=dedup_window_s)
        except Exception as exc:
            logger.debug("dev_log_tailer recall handler error: %s", exc)

    unsubs: list[Any] = []
    for topic in DEV_LOG_RECALL_TOPICS:
        try:
            unsub = target_bus.subscribe(topic, _on_dev_log_event)
            if callable(unsub):
                unsubs.append(unsub)
        except Exception as exc:
            logger.debug("Failed to subscribe recall to %s: %s", topic, exc)

    attached_ids.add(bus_id)
    return {
        "registered": True,
        "attached": True,
        "topics": list(DEV_LOG_RECALL_TOPICS),
        "unsubscribers": unsubs,
    }
