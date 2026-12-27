"""Secret-redacted synapse bridging dev-log tailer signals into TemporalRecallEngine and MemoryStore."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib
import logging
from pathlib import Path
import re
import threading
from typing import Any, Final
from weakref import WeakKeyDictionary

from core.security.arena_secret_redactor import (
    PLACEHOLDER_API_KEY, PLACEHOLDER_BEARER, PLACEHOLDER_ENV, PLACEHOLDER_JWT,
    redact_text as _arena_redact_text,
)
from core.synapses.dev_log_tailer_recall_synapse import format_dev_log_memory_entry
from plugins.senses.dev_log_tailer import (
    DevLogTracebackTailerSense, is_blocked_secret_path, redact_secrets as _tailer_redact_secrets,
)

logger = logging.getLogger("kiri.synapses.dev_log_tailer_memory")

_MAX_PERSISTED_FPS: Final[int] = 512
_REDACTED_MARKER: Final[str] = "[REDACTED"

_NVAPI_RE: Final[re.Pattern[str]] = re.compile(r"\bnvapi-[A-Za-z0-9_-]{12,}\b")
_JWT_RE: Final[re.Pattern[str]] = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{8,}\b"
)
_BASIC_AUTH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b((?:Authorization\s*[:=]\s*)?Basic\s+)([A-Za-z0-9._~+/=-]{8,})"
)
_INLINE_ENV_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"((?:export\s+)?[A-Z][A-Z0-9_]*"
    r"(?:KEY|SECRET|TOKEN|PASS(?:WORD|WD)?|PWD|AUTH|CREDENTIAL|PRIVATE|DSN|DATABASE_URL|CONNECTION_STRING)"
    r"[A-Z0-9_]*\s*=\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s#,;}\r\n]+))"
)

_SIGNAL_TEXT_FIELDS: Final[tuple[str, ...]] = (
    "message", "snippet", "top_frame", "summary", "content", "window_title",
    "log_path", "file_path", "path", "target",
)
_CONSOLIDATION_TEXT_FIELDS: Final[tuple[str, ...]] = (
    "content", "snippet", "window_title", "url", "summary", "message",
)


@dataclass(frozen=True)
class RedactionResult:
    """Outcome of running layered secret redaction on a text value."""

    text: str
    redacted: bool
    total_redactions: int
    categories: dict[str, int]


class _EngineTailerState:
    """Per-engine incremental tailer state and bounded MemoryStore dedupe cache."""

    def __init__(self, *, dedupe_window_s: float = 300.0) -> None:
        self.lock = threading.RLock()
        self.tailer = DevLogTracebackTailerSense(dedupe_window_s=dedupe_window_s)
        self.persisted_memory_fps: OrderedDict[str, None] = OrderedDict()

    def has_persisted(self, fp: str) -> bool:
        return fp in self.persisted_memory_fps

    def mark_persisted(self, fp: str) -> None:
        if fp in self.persisted_memory_fps:
            self.persisted_memory_fps.move_to_end(fp)
            return
        self.persisted_memory_fps[fp] = None
        while len(self.persisted_memory_fps) > _MAX_PERSISTED_FPS:
            self.persisted_memory_fps.popitem(last=False)


_ENGINE_STATES: WeakKeyDictionary[Any, _EngineTailerState] = WeakKeyDictionary()
_REGISTRY_LOCK = threading.RLock()


def _get_engine_state(engine: Any, *, dedupe_window_s: float = 300.0) -> _EngineTailerState:
    with _REGISTRY_LOCK:
        state = _ENGINE_STATES.get(engine)
        if state is None:
            state = _EngineTailerState(dedupe_window_s=dedupe_window_s)
            try:
                _ENGINE_STATES[engine] = state
            except TypeError:
                pass
        return state


def _merge_counts(target: dict[str, int], source: Mapping[str, int]) -> None:
    for key, count in source.items():
        if count > 0:
            target[key] = target.get(key, 0) + int(count)


def _bump(stats: dict[str, int], category: str) -> None:
    stats[category] = stats.get(category, 0) + 1


def _is_already_redacted(val: str) -> bool:
    stripped = val.strip()
    return not stripped or stripped.startswith(_REDACTED_MARKER)


def redact_devlog_secret_text(text: str) -> RedactionResult:
    """Apply layered AST + regex secret redaction to dev-log text."""
    raw = str(text or "")
    if not raw:
        return RedactionResult(text="", redacted=False, total_redactions=0, categories={})

    stats: dict[str, int] = {}
    out = _arena_redact_text(raw, stats=stats)

    def _sub_nvapi(_: re.Match[str]) -> str:
        _bump(stats, "api_key")
        return PLACEHOLDER_API_KEY

    def _sub_jwt(_: re.Match[str]) -> str:
        _bump(stats, "jwt")
        return PLACEHOLDER_JWT

    def _sub_basic(match: re.Match[str]) -> str:
        if _is_already_redacted(match.group(2)):
            return match.group(0)
        _bump(stats, "bearer_token")
        return f"{match.group(1)}{PLACEHOLDER_BEARER}"

    def _sub_inline_env(match: re.Match[str]) -> str:
        prefix, dq, sq, bare = match.group(1), match.group(2), match.group(3), match.group(4)
        val = dq if dq is not None else (sq if sq is not None else (bare or ""))
        if _is_already_redacted(val):
            return match.group(0)
        _bump(stats, "env_secret")
        if dq is not None:
            return f'{prefix}"{PLACEHOLDER_ENV}"'
        if sq is not None:
            return f"{prefix}'{PLACEHOLDER_ENV}'"
        return f"{prefix}{PLACEHOLDER_ENV}"

    out = _NVAPI_RE.sub(_sub_nvapi, out)
    out = _JWT_RE.sub(_sub_jwt, out)
    out = _BASIC_AUTH_RE.sub(_sub_basic, out)
    out = _INLINE_ENV_ASSIGN_RE.sub(_sub_inline_env, out)

    fallback_out, changed = _tailer_redact_secrets(out)
    if changed:
        out = fallback_out
        _bump(stats, "secret")

    total = sum(stats.values())
    return RedactionResult(text=out, redacted=total > 0, total_redactions=total, categories=stats)


def redact_tailer_signal(signal: Mapping[str, Any]) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """Drop blocked secret paths and deep-redact all string fields of a tailer signal."""
    if not isinstance(signal, Mapping):
        return None, {}

    raw_path = str(signal.get("log_path") or signal.get("file_path") or signal.get("path") or "").strip()
    if raw_path and is_blocked_secret_path(raw_path):
        return None, {}

    cleaned = dict(signal)
    cats: dict[str, int] = {}

    for field in _SIGNAL_TEXT_FIELDS:
        if field in cleaned and isinstance(cleaned[field], str):
            res = redact_devlog_secret_text(cleaned[field])
            cleaned[field] = res.text
            _merge_counts(cats, res.categories)

    frames = cleaned.get("frames")
    if isinstance(frames, (list, tuple)):
        redacted_frames: list[str] = []
        for frame in frames:
            if isinstance(frame, str):
                res = redact_devlog_secret_text(frame)
                redacted_frames.append(res.text)
                _merge_counts(cats, res.categories)
            else:
                redacted_frames.append(str(frame))
        cleaned["frames"] = redacted_frames

    cleaned["redacted"] = bool(signal.get("redacted") or sum(cats.values()) > 0)
    return cleaned, cats


def sanitize_consolidation_record(record: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Redact sensitive text fields on a recall or consolidation record."""
    cleaned = dict(record)
    cats: dict[str, int] = {}
    for field in _CONSOLIDATION_TEXT_FIELDS:
        val = cleaned.get(field)
        if isinstance(val, str) and val:
            res = redact_devlog_secret_text(val)
            cleaned[field] = res.text
            _merge_counts(cats, res.categories)
    return cleaned, cats


def _resolve_topic(signal: Mapping[str, Any]) -> str:
    topic = str(signal.get("topic") or "").strip()
    if topic:
        return topic
    if "edit_count" in signal or "churn_count" in signal or bool(signal.get("thrash")):
        return "sense.dev_log.edit_thrash"
    return "sense.dev_log.traceback"


def _signal_fingerprint(cleaned: Mapping[str, Any], content: str) -> str:
    fp = str(cleaned.get("fingerprint") or "").strip()
    if fp:
        return fp
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:16]


def ingest_redacted_tailer_signals(
    engine: Any,
    *,
    signals: Sequence[Mapping[str, Any]] | None = None,
    workspace_root: Path | str | None = None,
    log_paths: Sequence[Path | str] | None = None,
    memory_store: Any = None,
    dedup_window_s: float = 300.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Incrementally collect, secret-redact, and ingest dev-log tailer signals into recall & memory."""
    del now  # Reserved for deterministic hook signature compatibility.
    record_fn = getattr(engine, "record_snapshot", None)
    if not callable(record_fn):
        raise ValueError("engine must expose callable record_snapshot().")

    state = _get_engine_state(engine, dedupe_window_s=dedup_window_s)
    candidates: list[Mapping[str, Any]] = []
    skipped_secret_files = 0

    if signals:
        candidates.extend(signals)

    pending = getattr(engine, "_pending_dev_log_signals", None)
    if isinstance(pending, list) and pending:
        candidates.extend(pending)
        pending.clear()

    eff_root_raw = workspace_root if workspace_root is not None else getattr(engine, "workspace_root", None)
    eff_root = Path(eff_root_raw) if eff_root_raw is not None else None
    should_scan = bool(log_paths) or (eff_root is not None and eff_root.is_dir())
    if should_scan:
        with state.lock:
            scan_res = state.tailer.scan_once(
                log_paths=log_paths,
                workspaces=[eff_root] if (eff_root is not None and eff_root.is_dir()) else None,
            )
        skipped_secret_files += int(scan_res.get("skipped_secret_files") or 0)
        candidates.extend(scan_res.get("crashes") or ())

    target_store = memory_store if memory_store is not None else getattr(engine, "_memory_store", None)
    add_memory_fn = getattr(target_store, "add_memory", None) if target_store is not None else None

    ingested_count = 0
    deduped_count = 0
    memory_writes = 0
    redacted_signals = 0
    total_cats: dict[str, int] = {}
    snapshot_ids: list[int] = []
    memory_ids: list[Any] = []

    for raw_sig in candidates:
        cleaned, sig_cats = redact_tailer_signal(raw_sig)
        if cleaned is None:
            skipped_secret_files += 1
            continue

        topic = _resolve_topic(cleaned)
        entry = format_dev_log_memory_entry(cleaned, topic=topic)
        if entry is None:
            continue

        cleaned_entry, entry_cats = sanitize_consolidation_record(entry)
        _merge_counts(sig_cats, entry_cats)

        if sig_cats:
            _merge_counts(total_cats, sig_cats)
            redacted_signals += 1
        elif cleaned.get("redacted"):
            redacted_signals += 1

        content_text = str(cleaned_entry.get("content") or "")
        title_text = str(cleaned_entry.get("window_title") or "")
        url_text = str(cleaned_entry.get("url") or "")

        snap = record_fn(
            "terminal", content_text, app_name=entry["app_name"],
            window_title=title_text, url=url_text, dedup_window_s=dedup_window_s,
        )
        if isinstance(snap, Mapping):
            if snap.get("deduped"):
                deduped_count += 1
            else:
                ingested_count += 1
            sid = snap.get("id")
            if sid is not None:
                snapshot_ids.append(int(sid))
        else:
            ingested_count += 1

        if callable(add_memory_fn):
            fp = _signal_fingerprint(cleaned, content_text)
            with state.lock:
                already_persisted = state.has_persisted(fp)
            if not already_persisted:
                runtime = str(cleaned.get("runtime") or "").strip().lower()
                mem_rec = add_memory_fn(
                    "session_logs", content_text, provenance="system_observed", importance=6,
                    metadata={
                        "source": "dev_log_tailer", "fingerprint": fp,
                        "redacted": bool(sig_cats or cleaned.get("redacted")),
                        "redaction_categories": sig_cats,
                    },
                    entity_tags=["dev_log_tailer", runtime or "log"],
                )
                with state.lock:
                    state.mark_persisted(fp)
                memory_writes += 1
                mem_id = getattr(mem_rec, "id", None)
                if mem_id is not None:
                    memory_ids.append(mem_id)

    return {
        "ok": True,
        "ingested_count": ingested_count,
        "deduped_count": deduped_count,
        "memory_writes": memory_writes,
        "redacted_signals": redacted_signals,
        "total_redactions": sum(total_cats.values()),
        "redaction_categories": dict(total_cats),
        "skipped_secret_files": skipped_secret_files,
        "snapshot_ids": snapshot_ids,
        "memory_ids": memory_ids,
    }
