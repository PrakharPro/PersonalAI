from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping
from typing import Any

from core.bus import Event, Priority
from core.loader import PluginContext, sense

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_MAX_LINE_BYTES = 32768
_MAX_TITLE_LEN = 200
_MAX_DOMAIN_LEN = 120


def _sanitize_text(value: Any, *, max_len: int) -> str:
    if value is None:
        return ""
    cleaned = _CTRL_CHARS_RE.sub(" ", str(value)).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _coerce_nonneg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, num) if num == num else default


def _coerce_int(value: Any, *, minimum: int = 0, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, num)


def normalize_browser_message(raw_msg: Mapping[str, Any]) -> tuple[str, int, dict[str, Any]] | None:
    """Validate and translate an untrusted browser bridge payload into (topic, priority, payload)."""
    msg_type = str(raw_msg.get("type", "")).strip()
    if not msg_type:
        return None

    title = _sanitize_text(raw_msg.get("title", ""), max_len=_MAX_TITLE_LEN)
    domain = _sanitize_text(raw_msg.get("domain", ""), max_len=_MAX_DOMAIN_LEN).lower()

    if msg_type == "video_rewind_loop":
        payload: dict[str, Any] = {
            "title": title,
            "domain": domain,
            "rewind_count": _coerce_int(raw_msg.get("rewind_count", 3), minimum=1, default=3),
            "current_time_s": _coerce_nonneg_float(raw_msg.get("current_time_s", 0.0)),
        }
        topic = "sense.browser.video_rewind_loop"
        priority = int(Priority.HIGH)
    elif msg_type == "video_ended":
        payload = {
            "title": title,
            "domain": domain,
            "duration_s": _coerce_nonneg_float(raw_msg.get("duration_s", 0.0)),
        }
        topic = "sense.browser.video_ended"
        priority = int(Priority.NORMAL)
    elif msg_type == "video_paused":
        payload = {
            "title": title,
            "domain": domain,
            "current_time_s": _coerce_nonneg_float(raw_msg.get("current_time_s", 0.0)),
            "duration_s": _coerce_nonneg_float(raw_msg.get("duration_s", 0.0)),
        }
        topic = "sense.browser.video_paused"
        priority = int(Priority.LOW)
    elif msg_type == "video_play":
        payload = {
            "title": title,
            "domain": domain,
            "current_time_s": _coerce_nonneg_float(raw_msg.get("current_time_s", 0.0)),
            "duration_s": _coerce_nonneg_float(raw_msg.get("duration_s", 0.0)),
        }
        topic = "sense.browser.video_play"
        priority = int(Priority.LOW)
    elif msg_type == "tab_count":
        payload = {
            "count": _coerce_int(raw_msg.get("count", 0), minimum=0, default=0),
            "threshold": _coerce_int(raw_msg.get("threshold", 25), minimum=1, default=25),
        }
        topic = "sense.browser.tab_count"
        priority = int(Priority.LOW)
    else:
        return None

    # Anti-poisoning guarantee: forcibly tag all browser-derived payloads after construction.
    payload["provenance"] = "external_untrusted"
    return topic, priority, payload


@sense("browser_bridge", description="Loopback native-messaging bridge for Chrome/Edge MV3 events")
class BrowserBridgeSense:
    """Stdlib asyncio TCP NDJSON server on 127.0.0.1:8766 (zero polling, zero RSS overhead)."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES
        self._pending_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = {}

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return 0
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        host = str(ctx.config.get("host", "127.0.0.1")).strip().lower()
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"browser_bridge only permits loopback hosts, got {host!r}")
        port = int(ctx.config.get("port", 8766))
        env_port = str(os.environ.get("DESKTOP_FRIEND_BROWSER_BRIDGE_PORT", "") or "").strip()
        if env_port:
            try:
                parsed_port = int(env_port)
                if 0 <= parsed_port <= 65535:
                    port = parsed_port
            except ValueError:
                pass
        self._max_line_bytes = max(1024, int(ctx.config.get("max_line_bytes", _DEFAULT_MAX_LINE_BYTES)))

        self._server = await asyncio.start_server(
            self._handle_client,
            host,
            port,
            limit=self._max_line_bytes * 2,
        )
        logger.info("Browser bridge listening on tcp://%s:%d", host, self.bound_port)

    async def stop(self) -> None:
        for rpc_id, fut in list(self._pending_rpcs.items()):
            if not fut.done():
                fut.set_exception(ConnectionError("Browser bridge stopped."))
        self._pending_rpcs.clear()

        for writer in list(self._clients):
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
        self._clients.clear()

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self._ctx = None

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, tuple) and peer else ""
        if peer_ip and peer_ip not in ("127.0.0.1", "::1"):
            logger.warning("Rejected non-loopback browser_bridge connection from %s", peer_ip)
            writer.close()
            return

        self._clients.add(writer)
        try:
            while True:
                try:
                    raw_line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    logger.warning("Dropping oversized browser_bridge payload")
                    break
                if not raw_line:
                    break
                if len(raw_line) > self._max_line_bytes:
                    logger.warning("Ignoring oversized browser_bridge line (%d bytes)", len(raw_line))
                    continue
                self._process_line(raw_line)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            self._clients.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def send_rpc(
        self,
        action: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Send a two-way JSON-RPC command to the connected Chrome/Edge MV3 extension and await its reply."""
        live_writers = [w for w in self._clients if not w.is_closing()]
        if not live_writers:
            raise ConnectionError(
                "Browser extension is not connected. Reload the unpacked extension in chrome://extensions or edge://extensions."
            )
        writer = live_writers[-1]
        rpc_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[rpc_id] = fut
        req = {
            "type": "rpc_request",
            "rpc_id": rpc_id,
            "action": str(action),
            "params": dict(params or {}),
        }
        line = (json.dumps(req, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        try:
            writer.write(line)
            await writer.drain()
            return await asyncio.wait_for(fut, timeout=max(1.0, float(timeout_s)))
        finally:
            self._pending_rpcs.pop(rpc_id, None)

    def _process_line(self, raw_line: bytes) -> bool:
        try:
            decoded = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(decoded, Mapping):
            return False

        if str(decoded.get("type", "")).strip() == "rpc_response":
            rpc_id = str(decoded.get("rpc_id", "")).strip()
            fut = self._pending_rpcs.get(rpc_id)
            if fut is not None and not fut.done():
                fut.set_result(dict(decoded))
            return True

        if self._ctx is None:
            return False

        normalized = normalize_browser_message(decoded)
        if normalized is None:
            return False

        topic, priority, payload = normalized
        self._ctx.bus.emit_nowait(
            Event(
                topic=topic,
                payload=payload,
                source="browser_bridge",
                priority=priority,
            )
        )
        return True
