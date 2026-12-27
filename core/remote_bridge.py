from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import math
import os
import secrets
import socket
import threading
import urllib.parse
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger(__name__)

_LEVEL_COLORS: dict[str, int] = {
    "info": 0x7C6CFF,
    "success": 0x10B981,
    "warning": 0xF59E0B,
    "error": 0xEF4444,
}
_MIN_QR_SIZE = 21
_MAX_QR_SIZE = 177


def _validate_port(port: Any, *, name: str = "port") -> int:
    if port is None or isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"{name} must be an integer between 1 and 65535.")
    return port


def _validate_webhook_url(raw_url: Any) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("discord_webhook_url must be a string.")
    clean = raw_url.strip()
    if not clean:
        return ""
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in clean):
        raise ValueError("discord_webhook_url must be a valid http(s) URL.")
    parsed = urllib.parse.urlsplit(clean)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("discord_webhook_url must be a valid http(s) URL.") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("discord_webhook_url must be a valid http(s) URL.")
    return clean


def get_lan_ip() -> str:
    """Discover local LAN IPv4 via UDP route lookup without transmitting any packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.3)
            s.connect(("8.8.8.8", 80))
            ip = str(s.getsockname()[0] or "").strip()
            if ip and not ip.startswith("0."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


def _mask_secret(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


def generate_pairing_qr_svg(url: str, *, size: int = 21) -> str:
    """Generate a crisp deterministic zero-dependency SVG QR-style visual pairing matrix."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty string.")
    if isinstance(size, bool) or not isinstance(size, int) or not (_MIN_QR_SIZE <= size <= _MAX_QR_SIZE):
        raise ValueError(f"size must be an integer between {_MIN_QR_SIZE} and {_MAX_QR_SIZE}.")
    n = size
    grid = [[False] * n for _ in range(n)]
    reserved = [[False] * n for _ in range(n)]

    def _draw_finder(ox: int, oy: int) -> None:
        for dy in range(-1, 8):
            for dx in range(-1, 8):
                x, y = ox + dx, oy + dy
                if 0 <= x < n and 0 <= y < n:
                    reserved[y][x] = True
                    if 0 <= dx <= 6 and 0 <= dy <= 6:
                        border = dx in (0, 6) or dy in (0, 6)
                        core = 2 <= dx <= 4 and 2 <= dy <= 4
                        grid[y][x] = border or core

    _draw_finder(0, 0)
    _draw_finder(n - 7, 0)
    _draw_finder(0, n - 7)

    # Timing lines
    for i in range(8, n - 8):
        reserved[6][i] = True
        reserved[i][6] = True
        grid[6][i] = (i % 2 == 0)
        grid[i][6] = (i % 2 == 0)

    # Deterministic bit stream derived from URL bytes + SHA-256 chain
    raw_bytes = str(url or "").encode("utf-8")
    digest_stream = bytearray()
    seed = raw_bytes
    while len(digest_stream) < (n * n) // 4 + 32:
        seed = hashlib.sha256(seed + raw_bytes).digest()
        digest_stream.extend(seed)

    bit_i = 0
    for y in range(n):
        for x in range(n):
            if reserved[y][x]:
                continue
            byte_val = digest_stream[bit_i // 8]
            grid[y][x] = bool((byte_val >> (bit_i % 8)) & 1)
            bit_i += 1

    cell = 8
    pad = 16
    dim = n * cell + pad * 2
    rects: list[str] = []
    for y in range(n):
        for x in range(n):
            if grid[y][x]:
                rects.append(f'<rect x="{pad + x * cell}" y="{pad + y * cell}" width="{cell}" height="{cell}" rx="1.4" />')

    safe_title = html.escape(str(url or ""))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="{dim}" height="{dim}" role="img" aria-label="Pairing code for {safe_title}">'
        f'<rect width="{dim}" height="{dim}" rx="14" fill="#FFFFFF" />'
        f'<g fill="#0B0D14">{"".join(rects)}</g>'
        f"</svg>"
    )


class RemoteBridgeEngine:
    """Multi-channel LAN Mobile, Telegram, and Discord Remote Control Bridge."""

    def __init__(
        self,
        *,
        config_path: Path | str = Path("data/remote_bridge.json"),
        bus: Any = None,
        port: int = 8768,
        attach_window_synapse: bool = True,
    ) -> None:
        if config_path is None or isinstance(config_path, bool) or not isinstance(config_path, (str, Path)):
            raise ValueError("config_path must be a non-empty path.")
        raw_cfg = str(config_path)
        if not raw_cfg.strip() or "\x00" in raw_cfg:
            raise ValueError("config_path must be a non-empty path.")
        self._config_path = Path(raw_cfg.strip())
        self._default_port = _validate_port(port, name="port")
        self._bus = bus
        self._lock = threading.RLock()
        self._config: dict[str, Any] = {}
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_stop = asyncio.Event()
        self._last_update_id: int = 0
        self._window_synapse: Any = None
        self._load_or_init_unlocked()
        if attach_window_synapse:
            try:
                from core.synapses.win32_window_remote_bridge_synapse import (
                    attach_win32_window_remote_bridge_synapse,
                )

                self._window_synapse = attach_win32_window_remote_bridge_synapse(
                    self,
                    bus=self._bus,
                    port=self._default_port,
                )
            except Exception as exc:
                logger.debug("Failed attaching win32 window remote bridge synapse: %s", exc)

    def bind_bus(self, bus: Any) -> None:
        self._bus = bus
        if self._window_synapse is not None:
            self._window_synapse.bind_bus(bus)

    def _load_or_init_unlocked(self) -> None:
        if self._config_path.is_file():
            try:
                raw = json.loads(self._config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._config = dict(raw)
            except Exception as exc:
                logger.warning("Failed reading remote bridge config %s: %s", self._config_path, exc)
                self._config = {}

        changed = False
        if not self._config.get("pairing_token"):
            self._config["pairing_token"] = secrets.token_urlsafe(16)
            changed = True
        self._config.setdefault("telegram_bot_token", "")
        self._config.setdefault("telegram_allowed_chat_ids", [])
        self._config.setdefault("discord_webhook_url", "")
        self._config.setdefault("enabled", True)
        if changed or not self._config_path.is_file():
            self._save_config_unlocked()

    def _save_config_unlocked(self) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._config_path)

    @property
    def polling_active(self) -> bool:
        return self._poll_task is not None and not self._poll_task.done()

    def verify_token(self, token: str | None) -> bool:
        if not isinstance(token, str) or not token.strip():
            return False
        with self._lock:
            expected = str(self._config.get("pairing_token") or "")
        if not expected:
            return False
        return hmac.compare_digest(token.strip(), expected)

    def configure(
        self,
        *,
        telegram_bot_token: str | None = None,
        telegram_allowed_chat_ids: list[int | str] | None = None,
        discord_webhook_url: str | None = None,
        enabled: bool | None = None,
        rotate_token: bool = False,
    ) -> dict[str, Any]:
        clean_tg_token: str | None = None
        if telegram_bot_token is not None:
            if not isinstance(telegram_bot_token, str):
                raise ValueError("telegram_bot_token must be a string.")
            tok = telegram_bot_token.strip()
            if tok and any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in tok):
                raise ValueError("telegram_bot_token must not contain whitespace or control characters.")
            clean_tg_token = tok

        cleaned_ids: list[str] | None = None
        if telegram_allowed_chat_ids is not None:
            if isinstance(telegram_allowed_chat_ids, (str, bytes)) or not isinstance(telegram_allowed_chat_ids, Iterable):
                raise ValueError("telegram_allowed_chat_ids must be a list of chat IDs.")
            cleaned_ids = []
            for cid in telegram_allowed_chat_ids:
                if cid is None or isinstance(cid, bool) or not isinstance(cid, (int, str)):
                    raise ValueError(f"Invalid Telegram chat ID: {cid!r}")
                s = str(cid).strip()
                if s and s not in cleaned_ids:
                    cleaned_ids.append(s)

        clean_dc_url: str | None = None
        if discord_webhook_url is not None:
            clean_dc_url = _validate_webhook_url(discord_webhook_url)

        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")
        if not isinstance(rotate_token, bool):
            raise ValueError("rotate_token must be a boolean.")

        with self._lock:
            if clean_tg_token is not None:
                self._config["telegram_bot_token"] = clean_tg_token
            if cleaned_ids is not None:
                self._config["telegram_allowed_chat_ids"] = cleaned_ids
            if clean_dc_url is not None:
                self._config["discord_webhook_url"] = clean_dc_url
            if enabled is not None:
                self._config["enabled"] = enabled
            if rotate_token:
                self._config["pairing_token"] = secrets.token_urlsafe(16)
            self._save_config_unlocked()
        return self.get_remote_info()

    def get_remote_info(self, *, port: int = 8768) -> dict[str, Any]:
        eff_port = _validate_port(port, name="port")
        with self._lock:
            token = str(self._config.get("pairing_token") or "")
            tg_tok = str(self._config.get("telegram_bot_token") or "")
            tg_chats = list(self._config.get("telegram_allowed_chat_ids") or [])
            dc_url = str(self._config.get("discord_webhook_url") or "")
            enabled = bool(self._config.get("enabled", True))

        lan_ip = get_lan_ip()
        qs = urllib.parse.urlencode({"token": token})
        mobile_url = f"http://{lan_ip}:{eff_port}/mobile?{qs}"
        qr_svg = generate_pairing_qr_svg(mobile_url)
        return {
            "enabled": enabled,
            "mobile_url": mobile_url,
            "lan_ip": lan_ip,
            "port": eff_port,
            "pairing_token": token,
            "qr_svg": qr_svg,
            "telegram_configured": bool(tg_tok),
            "telegram_token_hint": _mask_secret(tg_tok),
            "discord_configured": bool(dc_url),
            "discord_webhook_hint": _mask_secret(dc_url),
            "polling_active": self.polling_active,
            "allowed_chats_count": len(tg_chats),
        }

    async def send_discord_alert(
        self,
        title: str,
        message: str,
        *,
        level: str = "info",
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip() if isinstance(title, str) else ""
        clean_msg = message.strip() if isinstance(message, str) else ""
        if not clean_title and not clean_msg:
            return {"ok": False, "channel": "discord", "error": "title or message must be non-empty."}
        with self._lock:
            webhook_url = str(self._config.get("discord_webhook_url") or "").strip()
        if not webhook_url:
            return {"ok": False, "channel": "discord", "error": "Discord webhook URL is not configured."}

        color = _LEVEL_COLORS.get(str(level or "info").strip().lower(), _LEVEL_COLORS["info"])
        payload = {
            "username": "Kiri",
            "embeds": [
                {
                    "title": (clean_title or "Kiri Alert")[:250],
                    "description": clean_msg[:3800],
                    "color": color,
                }
            ],
        }
        try:
            if http_client is not None:
                resp = await http_client.post(webhook_url, json=payload)
            else:
                async with httpx.AsyncClient(timeout=12.0) as client:
                    resp = await client.post(webhook_url, json=payload)
            ok = 200 <= resp.status_code < 300
            return {"ok": ok, "channel": "discord", "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "channel": "discord", "error": str(exc)}

    async def send_telegram_message(
        self,
        chat_id: int | str,
        text: str,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        if chat_id is None or isinstance(chat_id, bool) or not isinstance(chat_id, (int, str)) or not str(chat_id).strip():
            return {"ok": False, "channel": "telegram", "error": "chat_id must be a non-empty string or integer."}
        if text is None or not isinstance(text, str) or not text.strip():
            return {"ok": False, "channel": "telegram", "error": "text must be a non-empty string."}
        with self._lock:
            bot_token = str(self._config.get("telegram_bot_token") or "").strip()
        if not bot_token:
            return {"ok": False, "channel": "telegram", "error": "Telegram bot token is not configured."}
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload = {"chat_id": str(chat_id).strip(), "text": text[:4000]}
        try:
            if http_client is not None:
                resp = await http_client.post(url, json=payload)
            else:
                async with httpx.AsyncClient(timeout=12.0) as client:
                    resp = await client.post(url, json=payload)
            ok = resp.status_code == 200
            return {"ok": ok, "channel": "telegram", "chat_id": str(chat_id).strip(), "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "channel": "telegram", "chat_id": str(chat_id).strip(), "error": str(exc)}

    async def poll_telegram_once(
        self,
        on_message: Callable[[dict[str, Any]], Awaitable[Any] | Any],
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> int:
        """Fetch one batch of Telegram getUpdates and dispatch authorized chats to on_message."""
        if on_message is None or not callable(on_message):
            raise ValueError("on_message must be callable.")
        with self._lock:
            bot_token = str(self._config.get("telegram_bot_token") or "").strip()
            allowed = {str(c).strip() for c in (self._config.get("telegram_allowed_chat_ids") or []) if str(c).strip()}
        if not bot_token or not allowed:
            return 0

        url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
        params: dict[str, Any] = {"timeout": 1, "limit": 20}
        if self._last_update_id > 0:
            params["offset"] = self._last_update_id + 1

        if http_client is not None:
            resp = await http_client.get(url, params=params)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, params=params)
        if resp.status_code != 200:
            return 0
        body = resp.json()
        updates = body.get("result") if isinstance(body, dict) else []
        if not isinstance(updates, list):
            return 0

        dispatched = 0
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            uid = int(upd.get("update_id") or 0)
            if uid > self._last_update_id:
                self._last_update_id = uid
            msg = upd.get("message") or upd.get("edited_message")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id") or "").strip()
            text = str(msg.get("text") or "").strip()
            if not chat_id or not text:
                continue
            if chat_id not in allowed:
                logger.debug("Ignoring Telegram message from unauthorized chat_id=%s", chat_id)
                continue
            user = msg.get("from") or {}
            event_payload = {
                "channel": "telegram",
                "chat_id": chat_id,
                "username": str(user.get("username") or user.get("first_name") or ""),
                "text": text,
                "update_id": uid,
            }
            res = on_message(event_payload)
            if asyncio.iscoroutine(res):
                await res
            dispatched += 1
        return dispatched

    def start_telegram_polling(
        self,
        on_message: Callable[[dict[str, Any]], Awaitable[Any] | Any],
        *,
        interval_s: float = 2.0,
    ) -> bool:
        if on_message is None or not callable(on_message):
            raise ValueError("on_message must be callable.")
        if interval_s is None or isinstance(interval_s, bool) or not isinstance(interval_s, (int, float)):
            raise ValueError("interval_s must be a positive finite number.")
        eff_interval = float(interval_s)
        if not math.isfinite(eff_interval) or eff_interval <= 0.0:
            raise ValueError("interval_s must be a positive finite number.")
        with self._lock:
            if not self._config.get("telegram_bot_token") or not self._config.get("telegram_allowed_chat_ids"):
                return False
        if self.polling_active:
            return True
        self._poll_stop.clear()

        async def _loop() -> None:
            while not self._poll_stop.is_set():
                try:
                    await self.poll_telegram_once(on_message)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("Telegram polling iteration error: %s", exc)
                try:
                    await asyncio.wait_for(self._poll_stop.wait(), timeout=max(0.5, eff_interval))
                except TimeoutError:
                    pass

        self._poll_task = asyncio.create_task(_loop(), name="kiri-telegram-bridge")
        return True

    async def stop(self) -> None:
        self._poll_stop.set()
        if self._window_synapse is not None:
            self._window_synapse.detach()
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
        self._poll_task = None

    async def notify_all(
        self,
        title: str,
        message: str,
        *,
        level: str = "info",
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        if (title is None or not str(title).strip()) and (message is None or not str(message).strip()):
            return {
                "ok": False,
                "title": "",
                "level": str(level or "info"),
                "delivered": 0,
                "attempted": 0,
                "deliveries": [],
                "error": "title or message must be non-empty.",
            }
        with self._lock:
            has_discord = bool(self._config.get("discord_webhook_url"))
            has_tg = bool(self._config.get("telegram_bot_token"))
            tg_chats = list(self._config.get("telegram_allowed_chat_ids") or [])

        deliveries: list[dict[str, Any]] = []
        if has_discord:
            deliveries.append(await self.send_discord_alert(title, message, level=level, http_client=http_client))
        if has_tg and tg_chats:
            tg_text = f"[{str(level or 'info').upper()}] {title}\n{message}" if title else message
            for cid in tg_chats:
                deliveries.append(await self.send_telegram_message(cid, tg_text, http_client=http_client))

        sent_ok = sum(1 for d in deliveries if d.get("ok"))
        payload = {
            "ok": sent_ok > 0 or len(deliveries) == 0,
            "title": title,
            "level": level,
            "delivered": sent_ok,
            "attempted": len(deliveries),
            "deliveries": deliveries,
        }
        if self._bus is not None and hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(
                    Event(
                        topic="remote.notification.sent",
                        payload=payload,
                        source="remote_bridge",
                        priority=Priority.NORMAL,
                    )
                )
            except Exception:
                pass
        return payload


_GLOBAL_REMOTE_BRIDGE: RemoteBridgeEngine | None = None


def get_remote_bridge_engine() -> RemoteBridgeEngine:
    global _GLOBAL_REMOTE_BRIDGE
    if _GLOBAL_REMOTE_BRIDGE is None:
        _GLOBAL_REMOTE_BRIDGE = RemoteBridgeEngine()
    return _GLOBAL_REMOTE_BRIDGE


def register_remote_tools(
    registry: ToolRegistry,
    engine: RemoteBridgeEngine | None = None,
) -> RemoteBridgeEngine:
    """Register `remote_notify` and `remote_status` tools."""
    if registry is None:
        raise ValueError("registry must not be None.")
    eng = engine or get_remote_bridge_engine()

    async def _handle_remote_notify(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        if ctx is not None and ctx.bus is not None and eng._bus is None:
            eng.bind_bus(ctx.bus)
        title = str(safe_args.get("title") or "Kiri Notification").strip()
        raw_message = safe_args.get("message")
        if not isinstance(raw_message, str) or not raw_message.strip():
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "message must not be empty."}), summary="empty message")
        message = raw_message.strip()
        level = str(safe_args.get("level") or "info").strip().lower()
        res = await eng.notify_all(title, message, level=level)
        return ToolResult(ok=bool(res.get("ok")), output=json.dumps(res, ensure_ascii=False), summary=f"remote_notify ({res.get('delivered', 0)}/{res.get('attempted', 0)})")

    async def _handle_remote_status(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        safe_args = args if isinstance(args, Mapping) else {}
        raw_port = safe_args.get("port")
        try:
            port = 8768 if raw_port is None else _validate_port(raw_port, name="port")
        except ValueError as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary="invalid port")
        info = eng.get_remote_info(port=port)
        # Omit large SVG markup from compact LLM tool status output
        compact = {k: v for k, v in info.items() if k != "qr_svg"}
        compact["has_qr_svg"] = bool(info.get("qr_svg"))
        return ToolResult(ok=True, output=json.dumps({"ok": True, **compact}, ensure_ascii=False), summary=f"remote status ({info['lan_ip']}:{port})")

    registry.register(
        ToolSpec(
            name="remote_notify",
            description="Send an alert or update to the user's configured Discord webhook and/or Telegram bot chats.",
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": ["string", "null"]},
                    "message": {"type": "string"},
                    "level": {"type": ["string", "null"], "enum": ["info", "success", "warning", "error", None]},
                },
                "required": ["message"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_remote_notify,
            mutating=True,
            worker_allowed=True,
            source="remote_bridge",
        )
    )
    registry.register(
        ToolSpec(
            name="remote_status",
            description="Inspect LAN mobile pairing URL, Telegram/Discord bridge status, and polling state.",
            parameters={
                "type": "object",
                "properties": {
                    "port": {"type": ["integer", "null"]},
                },
            },
            tier=ToolTier.READ_ONLY,
            handler=_handle_remote_status,
            mutating=False,
            worker_allowed=True,
            source="remote_bridge",
        )
    )
    return eng
