"""Sibling synapse extracting StreamTextFilter and Brain island methods from core/brain.py."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from typing import Any
from weakref import WeakKeyDictionary

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", flags=re.IGNORECASE | re.DOTALL)


def _new_owner_metrics() -> dict[str, Any]:
    return {
        "raw_buffer_reads": 0,
        "last_buffer_len": 0,
        "warmup_scheduled": 0,
        "warmup_reused": 0,
        "warmup_forced": 0,
        "pantheon_attachments": 0,
        "bound_sources": {
            "hp": False,
            "conclave": False,
            "parliament": False,
            "autonomy": False,
        },
        "last_activity_ts": 0.0,
    }


class BrainIslandSynapse:
    """Thread-safe sibling managing extracted Brain and StreamTextFilter island methods."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner_metrics: WeakKeyDictionary[Any, dict[str, Any]] = WeakKeyDictionary()
        self._global_metrics: dict[str, Any] = _new_owner_metrics()

    def _metrics_for(self, owner: Any) -> dict[str, Any] | None:
        try:
            entry = self._owner_metrics.get(owner)
            if entry is None:
                entry = _new_owner_metrics()
                self._owner_metrics[owner] = entry
            return entry
        except TypeError:
            return None

    def _touch(self, owner: Any, now: float) -> dict[str, Any] | None:
        self._global_metrics["last_activity_ts"] = now
        entry = self._metrics_for(owner)
        if entry is not None:
            entry["last_activity_ts"] = now
        return entry

    def get_raw_buffer(
        self,
        stream_filter: Any,
        *,
        strip_ignored: bool = False,
        max_chars: int | None = None,
    ) -> str:
        """Read a stream filter's raw buffer with optional `<think>` stripping and tail truncation."""
        raw = str(getattr(stream_filter, "_buf", "") or "")
        result = _THINK_BLOCK_RE.sub("", raw) if strip_ignored else raw
        if max_chars is not None and int(max_chars) > 0:
            limit = int(max_chars)
            if len(result) > limit:
                result = result[-limit:]

        now = time.time()
        with self._lock:
            self._global_metrics["raw_buffer_reads"] += 1
            self._global_metrics["last_buffer_len"] = len(result)
            entry = self._touch(stream_filter, now)
            if entry is not None:
                entry["raw_buffer_reads"] += 1
                entry["last_buffer_len"] = len(result)
        return result

    def schedule_warmup(
        self,
        brain: Any,
        *args: Any,
        **kwargs: Any,
    ) -> asyncio.Task[dict[str, Any]] | None:
        """Schedule a single one-shot background semantic-cache warmup task on the active loop."""
        force = bool(kwargs.get("force"))
        existing = getattr(brain, "_warmup_task", None)
        now = time.time()
        if existing is not None and not existing.done() and not force:
            with self._lock:
                self._global_metrics["warmup_reused"] += 1
                entry = self._touch(brain, now)
                if entry is not None:
                    entry["warmup_reused"] += 1
            return existing

        task: asyncio.Task[dict[str, Any]] = asyncio.create_task(
            brain.prefetch_warmup(*args, **kwargs),
            name="kiri_brain_semantic_cache_warmup",
        )
        brain._warmup_task = task

        def _clear_task(completed: asyncio.Task[Any]) -> None:
            if getattr(brain, "_warmup_task", None) is completed:
                brain._warmup_task = None

        task.add_done_callback(_clear_task)

        with self._lock:
            self._global_metrics["warmup_scheduled"] += 1
            if force:
                self._global_metrics["warmup_forced"] += 1
            entry = self._touch(brain, now)
            if entry is not None:
                entry["warmup_scheduled"] += 1
                if force:
                    entry["warmup_forced"] += 1
        return task

    def attach_pantheon_sources(
        self,
        brain: Any,
        *,
        hp: Any = None,
        conclave: Any = None,
        parliament: Any = None,
        autonomy: Any = None,
    ) -> dict[str, bool]:
        """Bind optional HeavenlyPrinciples, conclave, parliament, and autonomy engines to `brain`."""
        if hp is not None:
            brain._pantheon_hp = hp
            conclave = conclave if conclave is not None else getattr(hp, "_conclave", None)
            parliament = parliament if parliament is not None else getattr(hp, "_parliament", None)
            autonomy = autonomy if autonomy is not None else getattr(hp, "_autonomy_engine", None)
        if conclave is not None:
            brain._pantheon_conclave = conclave
        if parliament is not None:
            brain._pantheon_parliament = parliament
        if autonomy is not None:
            brain._pantheon_autonomy = autonomy

        bound = {
            "hp": getattr(brain, "_pantheon_hp", None) is not None,
            "conclave": getattr(brain, "_pantheon_conclave", None) is not None,
            "parliament": getattr(brain, "_pantheon_parliament", None) is not None,
            "autonomy": getattr(brain, "_pantheon_autonomy", None) is not None,
        }
        now = time.time()
        with self._lock:
            self._global_metrics["pantheon_attachments"] += 1
            self._global_metrics["bound_sources"] = dict(bound)
            entry = self._touch(brain, now)
            if entry is not None:
                entry["pantheon_attachments"] += 1
                entry["bound_sources"] = dict(bound)
        return bound

    def get_diagnostics(self, owner: Any = None) -> dict[str, Any]:
        """Return a snapshot of global or per-owner island method diagnostics."""
        with self._lock:
            source = self._owner_metrics.get(owner) if owner is not None else self._global_metrics
            if source is None:
                source = _new_owner_metrics()
            return {
                **source,
                "bound_sources": dict(source["bound_sources"]),
            }

    def reset_diagnostics(self) -> None:
        """Reset all in-memory island diagnostics (intended for tests)."""
        with self._lock:
            self._owner_metrics.clear()
            self._global_metrics = _new_owner_metrics()


_DEFAULT_SYNAPSE = BrainIslandSynapse()


def get_raw_buffer(
    stream_filter: Any,
    *,
    strip_ignored: bool = False,
    max_chars: int | None = None,
) -> str:
    """Delegate raw buffer reads through the shared BrainIslandSynapse singleton."""
    return _DEFAULT_SYNAPSE.get_raw_buffer(
        stream_filter, strip_ignored=strip_ignored, max_chars=max_chars
    )


def schedule_warmup(
    brain: Any,
    *args: Any,
    **kwargs: Any,
) -> asyncio.Task[dict[str, Any]] | None:
    """Delegate semantic-cache warmup scheduling through the shared BrainIslandSynapse singleton."""
    return _DEFAULT_SYNAPSE.schedule_warmup(brain, *args, **kwargs)


def attach_pantheon_sources(
    brain: Any,
    *,
    hp: Any = None,
    conclave: Any = None,
    parliament: Any = None,
    autonomy: Any = None,
) -> dict[str, bool]:
    """Delegate Pantheon source attachment through the shared BrainIslandSynapse singleton."""
    return _DEFAULT_SYNAPSE.attach_pantheon_sources(
        brain, hp=hp, conclave=conclave, parliament=parliament, autonomy=autonomy
    )


def _get_island_diagnostics(owner: Any = None) -> dict[str, Any]:
    return _DEFAULT_SYNAPSE.get_diagnostics(owner)


def _reset_island_diagnostics() -> None:
    _DEFAULT_SYNAPSE.reset_diagnostics()
