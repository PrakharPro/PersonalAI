from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from datetime import datetime
import logging
import re
import time
from typing import Any

from core.bus import Event, Priority
from core.loader import PluginContext, rule
from core.memory import VALID_APP_USAGE_BUCKETS
from plugins.rules.debug_spiral import DEFAULT_BROWSER_PROCESSES
from plugins.rules.distraction_drift import DEFAULT_DISTRACTION_PROCESSES
from plugins.rules.stuck_vs_dodging import (
    DEFAULT_IDE_PROCESSES,
    DEFAULT_TERMINAL_PROCESSES,
    _matches_any,
    classify_work_bucket,
)

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")

DEFAULT_MEDIA_PROCESSES: tuple[str, ...] = (
    "spotify.exe",
    "vlc.exe",
    "foobar2000.exe",
    "musicbee.exe",
    "wmplayer.exe",
    "itunes.exe",
    "mpc-hc*.exe",
    "mpv.exe",
    "applemusic.exe",
    "tidal.exe",
    "aimp.exe",
    "audacious.exe",
    "potplayermini*.exe",
)

_IGNORED_AGENT_PROCESSES: frozenset[str] = frozenset({"playwright-chromium"})


def normalize_process_name(raw: Any) -> str:
    """Return lowercased executable basename (<=80 chars, control chars stripped)."""
    if raw is None:
        return ""
    base = str(raw).replace("\\", "/").split("/")[-1].strip().lower()
    cleaned = _CTRL_RE.sub("", base)[:80]
    return cleaned


def classify_process_bucket(
    process_name: str,
    *,
    work_processes: Iterable[str] = (),
    reference_processes: Iterable[str] = (),
    distraction_processes: Iterable[str] = DEFAULT_DISTRACTION_PROCESSES,
    media_processes: Iterable[str] = DEFAULT_MEDIA_PROCESSES,
    ide_processes: Iterable[str] = DEFAULT_IDE_PROCESSES,
    terminal_processes: Iterable[str] = DEFAULT_TERMINAL_PROCESSES,
    browser_processes: Iterable[str] = DEFAULT_BROWSER_PROCESSES,
) -> str:
    """Strictly title-free process bucket classification into the 5 SQLite buckets."""
    proc = normalize_process_name(process_name)
    if not proc:
        return "other"

    if _matches_any(proc, distraction_processes):
        return "distraction"
    if _matches_any(proc, media_processes):
        return "media"
    if _matches_any(proc, work_processes):
        return "work"
    if _matches_any(proc, reference_processes):
        return "reference"

    # Reuse stuck_vs_dodging classifier strictly with empty title & no keywords.
    bucket, _sub = classify_work_bucket(
        proc,
        "",
        None,
        ide_processes=ide_processes,
        terminal_processes=terminal_processes,
        browser_processes=browser_processes,
        distraction_keywords=(),
        distraction_processes=distraction_processes,
    )
    return bucket if bucket in VALID_APP_USAGE_BUCKETS else "other"


@rule(
    "app_usage_tracker",
    subscribes=(
        "sense.window.changed",
        "sense.idle.threshold",
        "sense.idle.resumed",
        "sense.fullscreen.entered",
        "sense.fullscreen.exited",
        "system.stopping",
    ),
    priority=Priority.LOW,
    description="Event-batched, strictly title-free app_usage_daily rollup tracker",
)
class AppUsageTrackerRule:
    """Aggregates foreground executable usage in RAM and flushes batched deltas to SQLite."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        now_dt_provider: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._clock = clock
        self._now_dt_provider = now_dt_provider
        self._ctx: PluginContext | None = None
        self._flush_lock = asyncio.Lock()

        self._flush_interval_s: float = 60.0
        self._flush_batch_size: int = 10
        self._retention_days: int = 90
        self._max_segment_s: int = 1800

        self._work_processes: tuple[str, ...] = ()
        self._reference_processes: tuple[str, ...] = ()
        self._distraction_processes: tuple[str, ...] = DEFAULT_DISTRACTION_PROCESSES
        self._media_processes: tuple[str, ...] = DEFAULT_MEDIA_PROCESSES
        self._ide_processes: tuple[str, ...] = DEFAULT_IDE_PROCESSES
        self._terminal_processes: tuple[str, ...] = DEFAULT_TERMINAL_PROCESSES
        self._browser_processes: tuple[str, ...] = DEFAULT_BROWSER_PROCESSES

        self._cur_process: str = ""
        self._cur_bucket: str = "other"
        self._segment_start_mono: float | None = None
        self._is_idle: bool = False
        self._is_fullscreen: bool = False
        self._last_flush_mono: float = 0.0
        self._pending_events: int = 0
        self._pending_deltas: dict[tuple[str, str, str], tuple[int, int]] = {}

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config or {}
        global_cfg = ctx.global_config if isinstance(ctx.global_config, dict) else {}
        rules_cfg = global_cfg.get("rules", {}) if isinstance(global_cfg.get("rules"), dict) else {}
        dd_cfg = rules_cfg.get("distraction_drift", {}) if isinstance(rules_cfg.get("distraction_drift"), dict) else {}
        svd_cfg = rules_cfg.get("stuck_vs_dodging", {}) if isinstance(rules_cfg.get("stuck_vs_dodging"), dict) else {}

        self._flush_interval_s = max(1.0, float(cfg.get("flush_interval_s", 60.0)))
        self._flush_batch_size = max(1, int(cfg.get("flush_batch_size", 10)))
        self._retention_days = max(1, int(cfg.get("retention_days", 90)))
        self._max_segment_s = max(60, min(3600, int(cfg.get("max_segment_s", 1800))))

        self._work_processes = tuple(
            p for p in (normalize_process_name(x) for x in cfg.get("work_processes", ())) if p
        )
        self._reference_processes = tuple(
            p for p in (normalize_process_name(x) for x in cfg.get("reference_processes", ())) if p
        )
        raw_dist = cfg.get("distraction_processes", dd_cfg.get("distraction_processes", DEFAULT_DISTRACTION_PROCESSES))
        self._distraction_processes = tuple(
            p for p in (normalize_process_name(x) for x in raw_dist) if p
        )
        raw_media = cfg.get("media_processes", DEFAULT_MEDIA_PROCESSES)
        self._media_processes = tuple(
            p for p in (normalize_process_name(x) for x in raw_media) if p
        )
        raw_ide = cfg.get("ide_processes", svd_cfg.get("ide_processes", DEFAULT_IDE_PROCESSES))
        self._ide_processes = tuple(
            p for p in (normalize_process_name(x) for x in raw_ide) if p
        )
        raw_term = cfg.get("terminal_processes", svd_cfg.get("terminal_processes", DEFAULT_TERMINAL_PROCESSES))
        self._terminal_processes = tuple(
            p for p in (normalize_process_name(x) for x in raw_term) if p
        )
        raw_br = cfg.get("browser_processes", svd_cfg.get("browser_processes", DEFAULT_BROWSER_PROCESSES))
        self._browser_processes = tuple(
            p for p in (normalize_process_name(x) for x in raw_br) if p
        )

        self._cur_process = ""
        self._cur_bucket = "other"
        self._segment_start_mono = None
        self._is_idle = False
        self._is_fullscreen = False
        self._last_flush_mono = float(self._clock())
        self._pending_events = 0
        self._pending_deltas.clear()

    async def stop(self) -> None:
        now = float(self._clock())
        self._close_current_segment(now)
        self._segment_start_mono = None
        await self.flush(force=True)
        self._cur_process = ""
        self._ctx = None

    def _local_day_str(self) -> str:
        return self._now_dt_provider().strftime("%Y-%m-%d")

    def _classify(self, process_name: str) -> str:
        return classify_process_bucket(
            process_name,
            work_processes=self._work_processes,
            reference_processes=self._reference_processes,
            distraction_processes=self._distraction_processes,
            media_processes=self._media_processes,
            ide_processes=self._ide_processes,
            terminal_processes=self._terminal_processes,
            browser_processes=self._browser_processes,
        )

    def _add_delta(
        self,
        *,
        day_local: str,
        process_name: str,
        bucket: str,
        seconds_delta: int = 0,
        switch_delta: int = 0,
    ) -> None:
        if not day_local or not process_name:
            return
        sec = max(0, int(seconds_delta))
        sw = max(0, int(switch_delta))
        if sec == 0 and sw == 0:
            return
        key = (day_local, process_name, bucket)
        prev_sec, prev_sw = self._pending_deltas.get(key, (0, 0))
        self._pending_deltas[key] = (prev_sec + sec, prev_sw + sw)

    def _close_current_segment(self, end_mono: float) -> None:
        if (
            not self._cur_process
            or self._is_idle
            or self._is_fullscreen
            or self._segment_start_mono is None
        ):
            self._segment_start_mono = None
            return
        elapsed = max(0.0, float(end_mono) - float(self._segment_start_mono))
        delta_sec = min(int(elapsed), self._max_segment_s)
        self._segment_start_mono = None
        if delta_sec > 0:
            self._add_delta(
                day_local=self._local_day_str(),
                process_name=self._cur_process,
                bucket=self._cur_bucket,
                seconds_delta=delta_sec,
                switch_delta=0,
            )

    def _should_flush(self, now: float) -> bool:
        if not self._pending_deltas:
            return False
        if self._pending_events >= self._flush_batch_size:
            return True
        if len(self._pending_deltas) >= self._flush_batch_size:
            return True
        return (float(now) - self._last_flush_mono) >= self._flush_interval_s

    async def flush(self, *, force: bool = False) -> int:
        now = float(self._clock())
        if not force and not self._should_flush(now):
            return 0
        if self._ctx is None or self._ctx.memory is None:
            return 0
        upsert_fn = getattr(self._ctx.memory, "upsert_app_usage_deltas", None)
        if not callable(upsert_fn):
            return 0

        async with self._flush_lock:
            if not self._pending_deltas:
                self._pending_events = 0
                self._last_flush_mono = now
                return 0
            batch = [
                (day, proc, bucket, sec, sw)
                for (day, proc, bucket), (sec, sw) in self._pending_deltas.items()
                if sec > 0 or sw > 0
            ]
            self._pending_deltas.clear()
            self._pending_events = 0
            self._last_flush_mono = now
            if not batch:
                return 0
            try:
                written = await asyncio.to_thread(
                    upsert_fn,
                    batch,
                    retention_days=self._retention_days,
                    now=self._now_dt_provider(),
                )
                return int(written or 0)
            except Exception:
                logger.warning("Failed flushing app_usage_daily deltas; restoring batch", exc_info=True)
                for day, proc, bucket, sec, sw in batch:
                    self._add_delta(
                        day_local=day,
                        process_name=proc,
                        bucket=bucket,
                        seconds_delta=sec,
                        switch_delta=sw,
                    )
                return 0

    async def on_event(self, event: Event) -> None:
        if self._ctx is None:
            return
        topic = event.topic
        now = float(self._clock())

        if topic == "system.stopping":
            self._close_current_segment(now)
            self._segment_start_mono = None
            await self.flush(force=True)
            return

        if topic == "sense.window.changed":
            self._close_current_segment(now)
            if bool(event.payload.get("is_agent_browser", False)):
                self._cur_process = ""
                self._cur_bucket = "other"
                self._segment_start_mono = None
                self._pending_events += 1
                await self.flush(force=False)
                return

            new_proc = normalize_process_name(event.payload.get("process", ""))
            was_idle = self._is_idle
            self._is_idle = False

            if not new_proc or new_proc in _IGNORED_AGENT_PROCESSES:
                self._cur_process = ""
                self._cur_bucket = "other"
                self._segment_start_mono = None
            else:
                new_bucket = self._classify(new_proc)
                switched = (new_proc != self._cur_process) or was_idle or not self._cur_process
                self._cur_process = new_proc
                self._cur_bucket = new_bucket
                if switched:
                    self._add_delta(
                        day_local=self._local_day_str(),
                        process_name=new_proc,
                        bucket=new_bucket,
                        seconds_delta=0,
                        switch_delta=1,
                    )
                self._segment_start_mono = None if self._is_fullscreen else now

            self._pending_events += 1
            await self.flush(force=False)
            return

        if topic == "sense.idle.threshold":
            if not self._is_idle:
                idle_s = max(
                    0.0,
                    float(
                        event.payload.get(
                            "idle_seconds",
                            event.payload.get("threshold_seconds", 0.0),
                        )
                        or 0.0
                    ),
                )
                if self._segment_start_mono is not None:
                    active_end = max(self._segment_start_mono, now - idle_s)
                    self._close_current_segment(active_end)
                self._is_idle = True
                self._segment_start_mono = None
            self._pending_events += 1
            await self.flush(force=False)
            return

        if topic == "sense.idle.resumed":
            self._is_idle = False
            if self._cur_process and not self._is_fullscreen and self._segment_start_mono is None:
                self._segment_start_mono = now
            self._pending_events += 1
            await self.flush(force=False)
            return

        if topic == "sense.fullscreen.entered":
            self._close_current_segment(now)
            self._is_fullscreen = True
            self._segment_start_mono = None
            self._pending_events += 1
            await self.flush(force=False)
            return

        if topic == "sense.fullscreen.exited":
            self._is_fullscreen = False
            if self._cur_process and not self._is_idle:
                self._segment_start_mono = now
            self._pending_events += 1
            await self.flush(force=False)
