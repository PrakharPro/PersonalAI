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
from core.synapses.browser_bridge_research_synapse import BrowserBridgeResearchSynapse

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_MAX_LINE_BYTES = 4 * 1024 * 1024  # 4 MB for full Markdown pages & tab screenshots
_MAX_TITLE_LEN = 300
_MAX_URL_LEN = 2048
_MAX_DOMAIN_LEN = 160


def _sanitize_text(value: Any, *, max_len: int) -> str:
    if value is None:
        return ""
    cleaned = _CTRL_CHARS_RE.sub(" ", str(value)).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _coerce_int(value: Any, *, minimum: int = 0, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, num)


def normalize_browser_message(raw_msg: Mapping[str, Any]) -> tuple[str, int, dict[str, Any]] | None:
    """Validate and translate a browser bridge push payload into (topic, priority, payload)."""
    msg_type = str(raw_msg.get("type", "")).strip()
    if not msg_type or msg_type in ("ping", "pong", "hello"):
        return None

    title = _sanitize_text(raw_msg.get("title", ""), max_len=_MAX_TITLE_LEN)
    domain = _sanitize_text(raw_msg.get("domain", ""), max_len=_MAX_DOMAIN_LEN).lower()
    url = _sanitize_text(raw_msg.get("url", ""), max_len=_MAX_URL_LEN)

    if msg_type in ("active_tab", "active_tab_changed"):
        payload: dict[str, Any] = {
            "tab_id": _coerce_int(raw_msg.get("tab_id", 0), minimum=0, default=0),
            "window_id": _coerce_int(raw_msg.get("window_id", 0), minimum=0, default=0),
            "title": title,
            "url": url,
            "domain": domain,
        }
        return "sense.browser.active_tab", int(Priority.NORMAL), payload

    if msg_type == "selection":
        payload = {
            "tab_id": _coerce_int(raw_msg.get("tab_id", 0), minimum=0, default=0),
            "title": title,
            "url": url,
            "domain": domain,
            "selection": str(raw_msg.get("selection") or "")[:16000],
        }
        return "sense.browser.selection", int(Priority.NORMAL), payload

    return None


@sense("browser_bridge", description="High-bandwidth two-way loopback bridge for Chrome/Edge MV3 DOM & active-page reader")
class BrowserBridgeSense:
    """Stdlib asyncio TCP NDJSON server on 127.0.0.1:8766 (4 MB frames, zero polling)."""

    def __init__(self, *, research_synapse: BrowserBridgeResearchSynapse | None = None) -> None:
        self._ctx: PluginContext | None = None
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES
        self._pending_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._active_tab: dict[str, Any] | None = None
        self._research_synapse = research_synapse or BrowserBridgeResearchSynapse()

    @property
    def research_synapse(self) -> BrowserBridgeResearchSynapse:
        return self._research_synapse

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return 0
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def is_connected(self) -> bool:
        return any(not w.is_closing() for w in self._clients)

    @property
    def active_tab(self) -> dict[str, Any] | None:
        return dict(self._active_tab) if self._active_tab is not None else None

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
        cfg_limit = int(ctx.config.get("max_line_bytes", _DEFAULT_MAX_LINE_BYTES))
        # Enforce at least 4 MB so rich Markdown pages & tab screenshots never truncate
        self._max_line_bytes = max(_DEFAULT_MAX_LINE_BYTES, cfg_limit)

        self._server = await asyncio.start_server(
            self._handle_client,
            host,
            port,
            limit=self._max_line_bytes * 2,
        )
        logger.info("Browser bridge listening on tcp://%s:%d (max_frame=%dB)", host, self.bound_port, self._max_line_bytes)

    async def stop(self) -> None:
        for _rpc_id, fut in list(self._pending_rpcs.items()):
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

    async def list_tabs(self, *, timeout_s: float = 4.0) -> list[dict[str, Any]]:
        """Return open browser tabs from the connected extension (used by Workbench @tab picker)."""
        if not self.is_connected:
            return []
        try:
            resp = await self.send_rpc("list_tabs", {}, timeout_s=timeout_s)
        except Exception:
            return []
        if not isinstance(resp, Mapping) or not resp.get("ok"):
            return []
        result = resp.get("result")
        if isinstance(result, list):
            return [dict(item) for item in result if isinstance(item, Mapping)]
        return []

    async def read_active_page(
        self,
        *,
        tab_id: int | None = None,
        max_chars: int = 20_000,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Read structured Markdown, user text selection, and visible [kiri_id] elements from a live tab."""
        params: dict[str, Any] = {"max_chars": max(500, int(max_chars))}
        if tab_id is not None and int(tab_id) > 0:
            params["tab_id"] = int(tab_id)
        resp = await self.send_rpc("read_page", params, timeout_s=timeout_s)
        if not isinstance(resp, Mapping) or not resp.get("ok"):
            err = str((resp or {}).get("error") or "read_page failed")
            return {"ok": False, "error": err}
        res = resp.get("result")
        if isinstance(res, Mapping):
            return {"ok": True, **dict(res)}
        return {"ok": False, "error": "Empty page response"}

    def _process_line(self, raw_line: bytes) -> bool:
        try:
            decoded = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        if not isinstance(decoded, Mapping):
            return False

        msg_type = str(decoded.get("type", "")).strip()
        if msg_type == "rpc_response":
            rpc_id = str(decoded.get("rpc_id", "")).strip()
            fut = self._pending_rpcs.get(rpc_id)
            if fut is not None and not fut.done():
                fut.set_result(dict(decoded))
            return True

        if msg_type in ("ping", "hello"):
            return True

        if self._ctx is None:
            return False

        normalized = normalize_browser_message(decoded)
        if normalized is None:
            return False

        topic, priority, payload = normalized
        if topic == "sense.browser.active_tab":
            self._active_tab = dict(payload)
            st = self._ctx.state
            if st is not None:
                setattr(st, "active_browser_tab", dict(payload))
                if hasattr(st, "set_fact"):
                    st.set_fact("browser.active_tab", dict(payload))

        self._ctx.bus.emit_nowait(
            Event(
                topic=topic,
                payload=payload,
                source="browser_bridge",
                priority=priority,
            )
        )
        if topic == "sense.browser.active_tab":
            try:
                self._research_synapse.observe_tab_event(
                    payload,
                    bus=self._ctx.bus,
                    state=self._ctx.state,
                )
            except Exception as exc:
                logger.debug("browser_bridge_research_synapse observe failed: %s", exc)
        return True
