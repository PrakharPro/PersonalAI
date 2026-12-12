from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Any

from core.bus import Event, Priority
from core.loader import PluginContext, sense

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_MAX_BODY_BYTES = 16384


def _clean_text(value: Any, *, max_len: int) -> str:
    cleaned = _CTRL_RE.sub(" ", str(value or "")).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _http_response(status: int, reason: str, body: Mapping[str, Any]) -> bytes:
    raw_body = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    header = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        f"Content-Length: {len(raw_body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return header + raw_body


@sense("external_webhook", description="Optional stdlib loopback-only JSON event bridge for external tools/MCP")
class ExternalWebhookSense:
    """Opt-in HTTP/1.1 POST /event loopback bridge tagging all events as external_untrusted."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._token_env: str = "DESKTOP_FRIEND_WEBHOOK_TOKEN"
        self._static_token: str = ""
        self._allow_unauthenticated_loopback: bool = False
        self._max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return 0
        return int(self._server.sockets[0].getsockname()[1])

    def _expected_token(self) -> str:
        if self._static_token:
            return self._static_token
        return os.environ.get(self._token_env, "").strip()

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        host = str(ctx.config.get("host", "127.0.0.1")).strip().lower()
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"external_webhook only permits loopback hosts, got {host!r}")
        port = int(ctx.config.get("port", 8767))
        self._token_env = str(ctx.config.get("token_env", "DESKTOP_FRIEND_WEBHOOK_TOKEN")).strip() or "DESKTOP_FRIEND_WEBHOOK_TOKEN"
        self._static_token = str(ctx.config.get("token", "")).strip()
        self._allow_unauthenticated_loopback = bool(ctx.config.get("allow_unauthenticated_loopback", False))
        self._max_body_bytes = max(512, int(ctx.config.get("max_body_bytes", _DEFAULT_MAX_BODY_BYTES)))

        if not self._expected_token() and not self._allow_unauthenticated_loopback:
            logger.warning(
                "external_webhook started with empty token (%s) and allow_unauthenticated_loopback=false; "
                "all /event requests will fail closed with 401 token_required",
                self._token_env,
            )

        self._server = await asyncio.start_server(self._handle_client, host, port)
        logger.info("External webhook bridge listening on http://%s:%d/event", host, self.bound_port)

    async def stop(self) -> None:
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

    async def _send_and_close(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: Mapping[str, Any],
    ) -> None:
        try:
            writer.write(_http_response(status, reason, body))
            await writer.drain()
        except Exception:
            pass

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, tuple) and peer else ""
        if peer_ip and peer_ip not in ("127.0.0.1", "::1"):
            logger.warning("Rejected non-loopback external_webhook request from %s", peer_ip)
            writer.close()
            return

        self._clients.add(writer)
        try:
            raw_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "invalid_headers"})
            self._close_writer(writer)
            return
        except Exception:
            self._close_writer(writer)
            return

        if len(raw_headers) > 8192:
            await self._send_and_close(writer, 431, "Request Header Fields Too Large", {"ok": False, "error": "headers_too_large"})
            self._close_writer(writer)
            return

        try:
            header_text = raw_headers.decode("latin-1")
            lines = header_text.split("\r\n")
            req_parts = lines[0].split()
            if len(req_parts) < 2:
                await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "malformed_request_line"})
                return
            method = req_parts[0].upper()
            path = req_parts[1].split("?", 1)[0]

            if method != "POST":
                await self._send_and_close(writer, 405, "Method Not Allowed", {"ok": False, "error": "method_not_allowed"})
                return
            if path != "/event":
                await self._send_and_close(writer, 404, "Not Found", {"ok": False, "error": "not_found"})
                return

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if not line or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

            expected_token = self._expected_token()
            if not expected_token:
                if not self._allow_unauthenticated_loopback:
                    await self._send_and_close(writer, 401, "Unauthorized", {"ok": False, "error": "token_required"})
                    return
            else:
                provided = headers.get("x-desktop-friend-token", "")
                if not provided:
                    auth_hdr = headers.get("authorization", "")
                    if auth_hdr.lower().startswith("bearer "):
                        provided = auth_hdr[7:].strip()
                if not provided or not hmac.compare_digest(provided, expected_token):
                    await self._send_and_close(writer, 401, "Unauthorized", {"ok": False, "error": "unauthorized"})
                    return

            try:
                content_len = int(headers.get("content-length", "0"))
            except ValueError:
                await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "invalid_content_length"})
                return
            if content_len < 0:
                await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "invalid_content_length"})
                return
            if content_len > self._max_body_bytes:
                await self._send_and_close(writer, 413, "Payload Too Large", {"ok": False, "error": "payload_too_large"})
                return

            body_bytes = b""
            if content_len > 0:
                try:
                    body_bytes = await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)
                except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                    await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "truncated_body"})
                    return

            try:
                parsed = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "invalid_json"})
                return

            if not isinstance(parsed, Mapping):
                await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "json_object_required"})
                return

            event_name = _clean_text(parsed.get("event", ""), max_len=80)
            if not event_name:
                await self._send_and_close(writer, 400, "Bad Request", {"ok": False, "error": "missing_event_name"})
                return

            message = _clean_text(parsed.get("message", ""), max_len=240)
            source_tool = _clean_text(parsed.get("source_tool", parsed.get("source", "")), max_len=80)
            raw_data = parsed.get("data", {})
            data = dict(raw_data) if isinstance(raw_data, Mapping) else {}

            if self._ctx is not None:
                self._ctx.bus.emit_nowait(
                    Event(
                        topic="sense.external.event",
                        payload={
                            "event": event_name,
                            "message": message,
                            "source_tool": source_tool,
                            "data": data,
                            "provenance": "external_untrusted",
                        },
                        source="external_webhook",
                        priority=Priority.LOW,
                    )
                )

            await self._send_and_close(
                writer,
                202,
                "Accepted",
                {"ok": True, "topic": "sense.external.event"},
            )
        finally:
            self._close_writer(writer)

    def _close_writer(self, writer: asyncio.StreamWriter) -> None:
        self._clients.discard(writer)
        try:
            writer.close()
        except Exception:
            pass
