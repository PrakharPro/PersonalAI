from __future__ import annotations

import asyncio
import logging
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from core.bus import Event, Priority
from core.loader import PluginContext, sense

logger = logging.getLogger(__name__)

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")

_STATUS_MAP: dict[int, str] = {
    0: "Closed",
    1: "Opened",
    2: "Changing",
    3: "Stopped",
    4: "Playing",
    5: "Paused",
}


def _clean_text(value: Any, *, max_len: int = 120) -> str:
    cleaned = _CTRL_RE.sub(" ", str(value or "")).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _normalize_status(raw: Any) -> str:
    if raw is None:
        return "Unknown"
    if isinstance(raw, str):
        low = raw.strip().lower()
        for label in _STATUS_MAP.values():
            if low == label.lower() or low.endswith(f".{label.lower()}"):
                return label
        return "Unknown"
    val = getattr(raw, "value", raw)
    try:
        return _STATUS_MAP.get(int(val), "Unknown")
    except (TypeError, ValueError):
        return "Unknown"


@dataclass(frozen=True, slots=True)
class MediaSnapshot:
    status: str
    title: str
    artist: str
    source_app: str
    position_s: float | None = None


class _WinrtSmtcBackend:
    """Event-driven PyWinRT SMTC session wrapper running in a dedicated MTA thread."""

    def __init__(self) -> None:
        self._manager: Any = None
        self._session: Any = None
        self._caller_loop: asyncio.AbstractEventLoop | None = None
        self._mta_loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready_evt = threading.Event()
        self._on_change: Callable[[], None] | None = None
        self._mgr_tokens: list[tuple[str, Any]] = []
        self._sess_tokens: list[tuple[str, Any]] = []

    def _run_mta_loop(self, wr: Any) -> None:
        wr.init_apartment(wr.MTA)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._mta_loop = loop
        self._ready_evt.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            self._mta_loop = None
            try:
                wr.uninit_apartment()
            except Exception:
                pass

    async def _call_mta(self, coro: Any) -> Any:
        if self._mta_loop is None or self._mta_loop.is_closed():
            coro.close()
            return None
        fut = asyncio.run_coroutine_threadsafe(coro, self._mta_loop)
        return await asyncio.wrap_future(fut)

    async def start(
        self,
        loop: asyncio.AbstractEventLoop,
        on_change: Callable[[], None],
    ) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import winrt.runtime as wr
            import winrt.windows.media.control as mc
        except Exception as exc:
            logger.info("PyWinRT SMTC unavailable (%s); media_sense disabled", exc)
            return False

        self._caller_loop = loop
        self._on_change = on_change
        self._ready_evt.clear()
        self._thread = threading.Thread(
            target=self._run_mta_loop,
            args=(wr,),
            name="winrt-smtc-mta",
            daemon=True,
        )
        self._thread.start()
        await asyncio.to_thread(self._ready_evt.wait, 2.0)
        if self._mta_loop is None:
            return False

        ok = await self._call_mta(self._mta_start(mc))
        if not ok:
            await self.stop()
            return False
        return True

    async def _mta_start(self, mc: Any) -> bool:
        try:
            self._manager = await mc.GlobalSystemMediaTransportControlsSessionManager.request_async()
        except Exception as exc:
            logger.info("Could not acquire SMTC SessionManager (%s); media_sense disabled", exc)
            self._manager = None
            return False

        self._mgr_tokens.append(
            (
                "current_session_changed",
                self._manager.add_current_session_changed(self._handle_manager_event),
            )
        )
        self._mgr_tokens.append(
            (
                "sessions_changed",
                self._manager.add_sessions_changed(self._handle_manager_event),
            )
        )
        self._bind_current_session()
        return True

    def _notify_threadsafe(self) -> None:
        loop = self._caller_loop
        cb = self._on_change
        if loop is None or loop.is_closed() or cb is None:
            return
        try:
            loop.call_soon_threadsafe(cb)
        except RuntimeError:
            pass

    def _handle_manager_event(self, _sender: Any, _args: Any) -> None:
        self._notify_threadsafe()

    def _handle_session_event(self, _sender: Any, _args: Any) -> None:
        self._notify_threadsafe()

    def _unbind_session(self) -> None:
        sess = self._session
        tokens = list(self._sess_tokens)
        self._sess_tokens.clear()
        self._session = None
        if sess is None:
            return
        for kind, token in tokens:
            try:
                if kind == "playback_info_changed":
                    sess.remove_playback_info_changed(token)
                elif kind == "media_properties_changed":
                    sess.remove_media_properties_changed(token)
            except Exception:
                pass

    def _bind_current_session(self) -> Any:
        if self._manager is None:
            return None
        try:
            current = self._manager.get_current_session()
        except Exception:
            current = None
        if current is self._session:
            return current
        self._unbind_session()
        self._session = current
        if current is not None:
            try:
                self._sess_tokens.append(
                    (
                        "playback_info_changed",
                        current.add_playback_info_changed(self._handle_session_event),
                    )
                )
            except Exception:
                pass
            try:
                self._sess_tokens.append(
                    (
                        "media_properties_changed",
                        current.add_media_properties_changed(self._handle_session_event),
                    )
                )
            except Exception:
                pass
        return current

    async def get_snapshot(self) -> MediaSnapshot | None:
        return await self._call_mta(self._mta_get_snapshot())

    async def _mta_get_snapshot(self) -> MediaSnapshot | None:
        sess = self._bind_current_session()
        if sess is None:
            return MediaSnapshot(status="Closed", title="", artist="", source_app="", position_s=None)

        status = "Unknown"
        try:
            pb = sess.get_playback_info()
            if pb is not None:
                status = _normalize_status(getattr(pb, "playback_status", None))
        except Exception:
            pass

        title = ""
        artist = ""
        try:
            props = await sess.try_get_media_properties_async()
            if props is not None:
                title = _clean_text(getattr(props, "title", ""))
                artist = _clean_text(getattr(props, "artist", ""))
        except Exception:
            pass

        pos_s: float | None = None
        try:
            tl = sess.get_timeline_properties()
            pos = getattr(tl, "position", None)
            if pos is not None and hasattr(pos, "total_seconds"):
                pos_s = max(0.0, float(pos.total_seconds()))
        except Exception:
            pass

        source_app = _clean_text(getattr(sess, "source_app_user_model_id", ""), max_len=80)
        return MediaSnapshot(
            status=status,
            title=title,
            artist=artist,
            source_app=source_app,
            position_s=pos_s,
        )

    async def _mta_stop(self) -> None:
        self._unbind_session()
        mgr = self._manager
        tokens = list(self._mgr_tokens)
        self._mgr_tokens.clear()
        self._manager = None
        if mgr is not None:
            for kind, token in tokens:
                try:
                    if kind == "current_session_changed":
                        mgr.remove_current_session_changed(token)
                    elif kind == "sessions_changed":
                        mgr.remove_sessions_changed(token)
                except Exception:
                    pass

    async def stop(self) -> None:
        self._on_change = None
        mta_loop = self._mta_loop
        if mta_loop is not None and not mta_loop.is_closed():
            try:
                await self._call_mta(self._mta_stop())
            except Exception:
                pass
            try:
                mta_loop.call_soon_threadsafe(mta_loop.stop)
            except RuntimeError:
                pass
        if self._thread is not None and self._thread.is_alive():
            await asyncio.to_thread(self._thread.join, 2.0)
        self._thread = None
        self._caller_loop = None


@sense("media_sense", description="Event-driven Windows SMTC media awareness and repeat detector")
class MediaSense:
    """Listens to Windows SMTC sessions, toggles headphones prop, and detects track loops."""

    def __init__(
        self,
        *,
        backend_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend_factory = backend_factory or _WinrtSmtcBackend
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._backend: Any = None
        self._refresh_handle: asyncio.TimerHandle | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._stopped: bool = True

        self._coalesce_ms: int = 250
        self._repeat_threshold: int = 3
        self._repeat_window_s: float = 3600.0
        self._repeat_cooldown_s: float = 1800.0
        self._min_replay_gap_s: float = 20.0

        self._headphones_active: bool = False
        self._last_snapshot: MediaSnapshot | None = None
        self._last_track_key: tuple[str, str] | None = None
        self._last_play_ts: float = 0.0
        self._last_pos_s: float | None = None
        self._track_plays: dict[tuple[str, str], deque[float]] = {}
        self._repeat_cooldowns: dict[tuple[str, str], float] = {}

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._loop = asyncio.get_running_loop()
        self._stopped = False

        cfg = ctx.config
        self._coalesce_ms = max(0, int(cfg.get("coalesce_ms", 250)))
        self._repeat_threshold = max(2, int(cfg.get("repeat_threshold", 3)))
        self._repeat_window_s = max(60.0, float(cfg.get("repeat_window_s", 3600.0)))
        self._repeat_cooldown_s = max(0.0, float(cfg.get("repeat_cooldown_s", 1800.0)))
        self._min_replay_gap_s = max(0.0, float(cfg.get("min_replay_gap_s", 20.0)))

        self._headphones_active = False
        self._last_snapshot = None
        self._last_track_key = None
        self._last_play_ts = 0.0
        self._last_pos_s = None
        self._track_plays.clear()
        self._repeat_cooldowns.clear()

        backend = self._backend_factory()
        ok = await backend.start(self._loop, self._schedule_refresh)
        if not ok:
            self._backend = None
            return
        self._backend = backend
        await self.refresh_now()

    async def stop(self) -> None:
        self._stopped = True
        if self._refresh_handle is not None:
            self._refresh_handle.cancel()
            self._refresh_handle = None
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)
        self._refresh_task = None

        if self._headphones_active and self._ctx is not None:
            self._headphones_active = False
            state = self._ctx.state
            if not (state is not None and hasattr(state, "has_fact") and state.has_fact("choreographer.active")):
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="avatar.prop.set",
                        payload={"prop": "headphones", "enabled": False, "reason": "media_sense_stop"},
                        source="media_sense",
                        priority=Priority.NORMAL,
                    )
                )

        if self._backend is not None:
            try:
                await self._backend.stop()
            except Exception:
                logger.debug("Error stopping SMTC backend", exc_info=True)
            self._backend = None
        self._ctx = None

    def _schedule_refresh(self) -> None:
        if self._stopped or self._loop is None:
            return
        if self._refresh_handle is not None:
            self._refresh_handle.cancel()
            self._refresh_handle = None
        delay = max(0.0, self._coalesce_ms / 1000.0)
        self._refresh_handle = self._loop.call_later(delay, self._trigger_refresh_task)

    def _trigger_refresh_task(self) -> None:
        self._refresh_handle = None
        if self._stopped or self._loop is None:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = self._loop.create_task(self.refresh_now(), name="sense:media_refresh")

    async def refresh_now(self) -> None:
        if self._stopped or self._backend is None or self._ctx is None:
            return
        try:
            snap = await self._backend.get_snapshot()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("SMTC snapshot read failed", exc_info=True)
            return
        if snap is None or self._stopped:
            return
        self._process_snapshot(snap)

    def _set_headphones(self, enabled: bool) -> None:
        if self._ctx is None or enabled == self._headphones_active:
            return
        self._headphones_active = enabled
        state = self._ctx.state
        if state is not None and hasattr(state, "has_fact") and state.has_fact("choreographer.active"):
            return
        self._ctx.bus.emit_nowait(
            Event(
                topic="avatar.prop.set",
                payload={"prop": "headphones", "enabled": enabled, "reason": "media_sense"},
                source="media_sense",
                priority=Priority.NORMAL,
            )
        )

    def _record_play_and_check_repeat(
        self,
        key: tuple[str, str],
        snap: MediaSnapshot,
        now: float,
    ) -> None:
        if self._ctx is None or not key[0]:
            return
        dq = self._track_plays.get(key)
        if dq is None:
            dq = deque(maxlen=32)
            self._track_plays[key] = dq

        cutoff = now - self._repeat_window_s
        while dq and dq[0] < cutoff:
            dq.popleft()
        dq.append(now)

        if len(dq) >= self._repeat_threshold:
            last_cd = self._repeat_cooldowns.get(key, -1e9)
            if (now - last_cd) >= self._repeat_cooldown_s:
                self._repeat_cooldowns[key] = now
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="sense.media.track_repeated",
                        payload={
                            "title": snap.title,
                            "artist": snap.artist,
                            "source_app": snap.source_app,
                            "play_count": len(dq),
                            "window_s": int(self._repeat_window_s),
                            "provenance": "external_untrusted",
                        },
                        source="media_sense",
                        priority=Priority.LOW,
                    )
                )

    def _process_snapshot(self, snap: MediaSnapshot) -> None:
        if self._ctx is None:
            return
        now = self._clock()
        prev = self._last_snapshot
        status = _normalize_status(snap.status)
        clean_snap = MediaSnapshot(
            status=status,
            title=_clean_text(snap.title),
            artist=_clean_text(snap.artist),
            source_app=_clean_text(snap.source_app, max_len=80),
            position_s=snap.position_s,
        )

        # Detect track restarts/loops vs simple Paused -> Playing resume
        track_key = (clean_snap.title.lower(), clean_snap.artist.lower())
        is_playing = status == "Playing"
        self._set_headphones(is_playing)

        if is_playing and clean_snap.title:
            prev_status = prev.status if prev is not None else "Closed"
            different_track = track_key != self._last_track_key
            from_stopped = prev_status in ("Closed", "Stopped", "Opened", "Changing", "Unknown")
            timeline_looped = (
                clean_snap.position_s is not None
                and self._last_pos_s is not None
                and self._last_pos_s >= 30.0
                and clean_snap.position_s < 10.0
                and (now - self._last_play_ts) >= self._min_replay_gap_s
            )
            if different_track or from_stopped or timeline_looped:
                self._last_track_key = track_key
                self._last_play_ts = now
                self._record_play_and_check_repeat(track_key, clean_snap, now)
        if clean_snap.position_s is not None:
            self._last_pos_s = clean_snap.position_s

        changed = (
            prev is None
            or prev.status != clean_snap.status
            or prev.title != clean_snap.title
            or prev.artist != clean_snap.artist
            or prev.source_app != clean_snap.source_app
        )
        self._last_snapshot = clean_snap
        if changed:
            self._ctx.bus.emit_nowait(
                Event(
                    topic="sense.media.changed",
                    payload={
                        "status": clean_snap.status,
                        "title": clean_snap.title,
                        "artist": clean_snap.artist,
                        "source_app": clean_snap.source_app,
                        "provenance": "external_untrusted",
                    },
                    source="media_sense",
                    priority=Priority.LOW,
                )
            )
