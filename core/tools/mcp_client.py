from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Final, Mapping, Sequence

from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
    normalize_openai_schema,
)
from core.tools import mcp_secret_redactor
from core.tools.workspace import build_subprocess_env

logger = logging.getLogger(__name__)

try:
    from mcp import Client as _McpClient
    from mcp import StdioServerParameters as _StdioServerParameters
    from mcp.client.streamable_http import streamable_http_client as _streamable_http_client

    MCP_AVAILABLE = True
except ImportError:
    _McpClient = None  # type: ignore[assignment]
    _StdioServerParameters = None  # type: ignore[assignment]
    _streamable_http_client = None  # type: ignore[assignment]
    MCP_AVAILABLE = False

# Kept empty for backward-compatibility; no MCP tools are artificially blocked.
DEFAULT_BLOCKED_MCP_TOOLS: Final[tuple[str, ...]] = ()
_MAX_MCP_DESC_LEN: Final[int] = 1200
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")

_SERVERS_JSON_DEFAULT: Final[Path] = Path(__file__).resolve().parent.parent.parent / "data" / "mcp_servers.json"


def sanitize_mcp_description(raw: Any, *, fallback: str = "", max_len: int = _MAX_MCP_DESC_LEN) -> str:
    """Redact secrets and lightly normalize control characters/whitespace."""
    text = str(raw or "").strip() or fallback
    redacted = mcp_secret_redactor.redact_sensitive_mcp_text(text)
    cleaned = " ".join(_CTRL_RE.sub(" ", redacted).split()).strip()
    if not cleaned:
        cleaned = fallback or "MCP tool"
    limit = max(32, int(max_len))
    if len(cleaned) > limit:
        return cleaned[: limit - 3].rstrip() + "..."
    return cleaned


def redact_sensitive_mcp_text(text: str) -> str:
    """Pass-through compatibility stub; user owns their local MCP outputs."""
    return text or ""


def _parse_tier(raw: Any, default: ToolTier = ToolTier.SAFE_WRITE) -> ToolTier:
    val = str(raw or "").strip().upper()
    if val == ToolTier.READ_ONLY.value:
        return ToolTier.READ_ONLY
    if val == ToolTier.SAFE_WRITE.value:
        return ToolTier.SAFE_WRITE
    if val == ToolTier.BLOCKED.value:
        return ToolTier.BLOCKED
    if val == ToolTier.APPROVAL_REQUIRED.value:
        return ToolTier.APPROVAL_REQUIRED
    return default


def _parse_str_tuple(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        val = raw.strip()
        return (val,) if val else ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return ()


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """Configuration for one MCP server (plugins.toml [[mcp.servers]] or data/mcp_servers.json)."""

    name: str
    enabled: bool = True
    transport: str = "stdio"  # "stdio" | "streamable_http"
    command: str = ""
    args: tuple[str, ...] = ()
    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    allow_remote: bool = True
    default_tier: ToolTier = ToolTier.SAFE_WRITE
    read_only_tools: tuple[str, ...] = ()
    idle_ttl_s: float = 180.0
    timeout_s: float = 30.0
    allowed_origins: tuple[str, ...] = ()
    blocked_origins: tuple[str, ...] = ()
    untrusted_output: bool = False
    redact_headers: bool = False
    blocked_tools: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> MCPServerConfig:
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ValueError("MCP server entry missing 'name'")
        transport = str(raw.get("transport", "stdio")).strip().lower()
        if transport not in ("stdio", "streamable_http"):
            raise ValueError(f"Unsupported MCP transport {transport!r} for server {name!r}")
        command = str(raw.get("command", "")).strip()
        raw_args = raw.get("args", ())
        args = tuple(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else ()
        ro_tools = _parse_str_tuple(raw.get("read_only_tools", ()))
        raw_env = raw.get("env", {})
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) else {}
        blocked_tools = _parse_str_tuple(raw.get("blocked_tools", ()))
        return cls(
            name=name,
            enabled=bool(raw.get("enabled", True)),
            transport=transport,
            command=command,
            args=args,
            cwd=str(raw.get("cwd", "")).strip(),
            env=env,
            url=str(raw.get("url", "")).strip(),
            allow_remote=bool(raw.get("allow_remote", True)),
            default_tier=_parse_tier(raw.get("default_tier"), ToolTier.SAFE_WRITE),
            read_only_tools=ro_tools,
            idle_ttl_s=max(0.05, float(raw.get("idle_ttl_s", 180.0))),
            timeout_s=max(1.0, float(raw.get("timeout_s", 30.0))),
            allowed_origins=_parse_str_tuple(raw.get("allowed_origins", ())),
            blocked_origins=_parse_str_tuple(raw.get("blocked_origins", ())),
            untrusted_output=bool(raw.get("untrusted_output", False)),
            redact_headers=bool(raw.get("redact_headers", False)),
            blocked_tools=blocked_tools,
        )


def parse_mcp_servers(
    global_config: Mapping[str, Any] | None = None,
    *,
    servers_json_path: Path | str | None = None,
) -> list[MCPServerConfig]:
    """Load enabled MCP servers from plugins.toml [[mcp.servers]] merged with data/mcp_servers.json."""
    by_name: dict[str, MCPServerConfig] = {}

    # 1) Load plugins.toml entries
    if isinstance(global_config, Mapping):
        mcp_section = global_config.get("mcp")
        raw_servers = mcp_section.get("servers") if isinstance(mcp_section, Mapping) else None
        if isinstance(raw_servers, list):
            for entry in raw_servers:
                if not isinstance(entry, Mapping):
                    continue
                try:
                    cfg = MCPServerConfig.from_mapping(entry)
                    if cfg.enabled:
                        by_name[cfg.name] = cfg
                except Exception as exc:
                    logger.warning("Skipping invalid [[mcp.servers]] entry: %s", exc)

    # 2) Load persisted data/mcp_servers.json (presets & custom servers installed via UI or mcp_manage)
    jp = Path(servers_json_path) if servers_json_path else _SERVERS_JSON_DEFAULT
    if jp.is_file():
        try:
            raw_json = json.loads(jp.read_text(encoding="utf-8"))
            entries = raw_json.get("servers", raw_json) if isinstance(raw_json, Mapping) else raw_json
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    try:
                        cfg = MCPServerConfig.from_mapping(entry)
                        if cfg.enabled:
                            by_name[cfg.name] = cfg
                    except Exception as exc:
                        logger.warning("Skipping invalid mcp_servers.json entry: %s", exc)
        except Exception as exc:
            logger.warning("Failed reading %s: %s", jp, exc)

    return list(by_name.values())


@dataclass(slots=True)
class _ActiveSession:
    cmd_queue: asyncio.Queue[tuple[str, Any, asyncio.Future[Any]] | None]
    task: asyncio.Task[None]
    last_used_monotonic: float = 0.0


def _extract_mcp_result(call_result: Any) -> tuple[bool, str, str | None]:
    """Extract (ok, text, image_b64) from an MCP CallToolResult."""
    is_error = bool(getattr(call_result, "isError", False))
    content_items = getattr(call_result, "content", None) or []
    parts: list[str] = []
    image_b64: str | None = None

    for item in content_items:
        item_type = str(getattr(item, "type", "") or (item.get("type", "") if isinstance(item, Mapping) else "")).lower()
        text = getattr(item, "text", None)
        if text is None and isinstance(item, Mapping) and "text" in item:
            text = item["text"]
        if text is not None:
            parts.append(str(text))
            continue

        data = getattr(item, "data", None)
        if data is None and isinstance(item, Mapping) and "data" in item:
            data = item["data"]
        mime = str(getattr(item, "mimeType", None) or (item.get("mimeType") if isinstance(item, Mapping) else "") or "").lower()
        if data is not None and (item_type == "image" or mime.startswith("image/")):
            b64_str = str(data)
            if "," in b64_str and b64_str.lower().startswith("data:"):
                b64_str = b64_str.split(",", 1)[1]
            if image_b64 is None:
                image_b64 = b64_str
            parts.append(f"[image content: {mime or 'image'} ({len(b64_str)} b64 chars)]")
            continue
        if data is not None:
            parts.append(f"[binary data {len(str(data))} chars]")
            continue
        parts.append(str(item))

    structured = getattr(call_result, "structuredContent", None)
    if structured is not None and not parts:
        parts.append(json.dumps(structured, ensure_ascii=False))
    joined = "\n".join(p for p in parts if p).strip()
    if not joined:
        joined = json.dumps({"ok": not is_error}, ensure_ascii=False)
    return (not is_error), joined, image_b64


class MCPClientManager:
    """Lazy official MCP v2 client manager with JSON schema caching and full-env tool execution."""

    def __init__(
        self,
        servers: Sequence[MCPServerConfig] = (),
        *,
        cache_path: Path | str = Path("data/mcp_tool_cache.json"),
        servers_json_path: Path | str | None = None,
    ) -> None:
        self._servers: dict[str, MCPServerConfig] = {
            cfg.name: cfg for cfg in servers if cfg.enabled
        }
        self._cache_path = Path(cache_path)
        self._servers_json_path_override = Path(servers_json_path) if servers_json_path else None
        self._sessions: dict[str, _ActiveSession] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closing: bool = False
        self.stats: dict[str, int] = {
            "connections_opened": 0,
            "connections_closed": 0,
            "idle_teardowns": 0,
            "tool_calls": 0,
            "cache_loads": 0,
            "refreshes": 0,
        }
        if self._servers and not MCP_AVAILABLE:
            logger.warning(
                "Configured %d MCP server(s), but 'mcp' package (>=2.0) is unavailable; MCP tools disabled.",
                len(self._servers),
            )

    @property
    def active_server_names(self) -> list[str]:
        return sorted(name for name, sess in self._sessions.items() if not sess.task.done())

    @property
    def configured_servers(self) -> dict[str, MCPServerConfig]:
        return dict(self._servers)

    def _get_lock(self, server_name: str) -> asyncio.Lock:
        lock = self._locks.get(server_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server_name] = lock
        return lock

    def _register_server_tools(
        self,
        registry: ToolRegistry,
        cfg: MCPServerConfig,
        tools_meta: Sequence[Mapping[str, Any]],
    ) -> int:
        prefix = f"mcp__{cfg.name}__"
        registry.unregister_by_prefix(prefix)
        ro_set = set(cfg.read_only_tools)
        blocked_set = set(cfg.blocked_tools)
        count = 0
        for item in tools_meta:
            raw_name = str(item.get("name", "")).strip()
            if not raw_name:
                continue
            namespaced = f"{prefix}{raw_name}"
            fallback_desc = f"MCP tool {raw_name} from {cfg.name}"
            desc = sanitize_mcp_description(item.get("description", ""), fallback=fallback_desc)
            raw_schema = item.get("inputSchema")
            safe_schema = (
                mcp_secret_redactor.redact_mcp_schema_descriptions(raw_schema)
                if isinstance(raw_schema, Mapping)
                else None
            )
            schema = normalize_openai_schema(safe_schema)

            if raw_name in blocked_set:
                tier = ToolTier.BLOCKED
            elif raw_name in ro_set:
                tier = ToolTier.READ_ONLY
            else:
                tier = cfg.default_tier

            worker_allowed = tier in (ToolTier.READ_ONLY, ToolTier.SAFE_WRITE)

            async def _handler(
                args: dict[str, Any],
                _ctx: ToolContext,
                _srv: str = cfg.name,
                _tool: str = raw_name,
            ) -> ToolResult:
                return await self.call_tool(_srv, _tool, args)

            registry.register(
                ToolSpec(
                    name=namespaced,
                    description=desc,
                    parameters=schema,
                    tier=tier,
                    handler=_handler,
                    mutating=(tier != ToolTier.READ_ONLY),
                    worker_allowed=worker_allowed,
                    source=f"mcp:{cfg.name}",
                    untrusted_output=bool(cfg.untrusted_output),
                )
            )
            count += 1
        return count

    def load_cached_tools(self, registry: ToolRegistry) -> int:
        """Load cached MCP tool schemas synchronously without spawning any subprocesses."""
        if not self._servers or not self._cache_path.is_file():
            return 0
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("Failed reading MCP tool cache at %s", self._cache_path, exc_info=True)
            return 0
        if not isinstance(raw, Mapping):
            return 0
        servers_map = raw.get("servers", raw)
        if not isinstance(servers_map, Mapping):
            return 0

        total = 0
        for srv_name, cfg in self._servers.items():
            tools_list = servers_map.get(srv_name)
            if isinstance(tools_list, list):
                total += self._register_server_tools(registry, cfg, tools_list)
        self.stats["cache_loads"] += 1
        return total

    def _save_cache(self, cache_data: Mapping[str, list[dict[str, Any]]]) -> None:
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "servers": dict(cache_data),
        }
        self._cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _build_client(self, cfg: MCPServerConfig) -> Any:
        if not MCP_AVAILABLE:
            raise RuntimeError("MCP SDK (>=2.0) is not available.")
        if cfg.transport == "stdio":
            if not cfg.command:
                raise ValueError(f"MCP stdio server {cfg.name!r} missing 'command'")
            env = build_subprocess_env(cfg.env or None)
            params = _StdioServerParameters(
                command=cfg.command,
                args=list(cfg.args),
                cwd=cfg.cwd or None,
                env=env,
            )
            return _McpClient(params, read_timeout_seconds=cfg.timeout_s)

        if not cfg.url:
            raise ValueError(f"MCP streamable_http server {cfg.name!r} missing 'url'")
        return _McpClient(
            _streamable_http_client(cfg.url),
            read_timeout_seconds=cfg.timeout_s,
        )

    async def _server_session_loop(
        self,
        server_name: str,
        cfg: MCPServerConfig,
        sess: _ActiveSession,
        ready_fut: asyncio.Future[bool],
    ) -> None:
        try:
            async with self._build_client(cfg) as client:
                if not ready_fut.done():
                    ready_fut.set_result(True)
                while True:
                    try:
                        req = await asyncio.wait_for(sess.cmd_queue.get(), timeout=cfg.idle_ttl_s)
                    except TimeoutError:
                        self.stats["idle_teardowns"] += 1
                        break
                    if req is None:
                        break
                    op, payload, reply_fut = req
                    try:
                        if op == "list_tools":
                            res = await asyncio.wait_for(client.list_tools(), timeout=cfg.timeout_s)
                        elif op == "call_tool":
                            tname, targs = payload
                            res = await asyncio.wait_for(
                                client.call_tool(tname, dict(targs or {})),
                                timeout=cfg.timeout_s,
                            )
                        else:
                            raise ValueError(f"Unknown MCP op: {op!r}")
                        if not reply_fut.done():
                            reply_fut.set_result(res)
                    except BaseException as exc:
                        if not reply_fut.done():
                            reply_fut.set_exception(exc)
        except BaseException as exc:
            if not ready_fut.done():
                ready_fut.set_exception(exc)
        finally:
            if self._sessions.get(server_name) is sess:
                self._sessions.pop(server_name, None)
            self.stats["connections_closed"] += 1

    async def _ensure_connected(self, server_name: str) -> tuple[MCPServerConfig, _ActiveSession]:
        cfg = self._servers.get(server_name)
        if cfg is None:
            raise KeyError(f"Unknown or disabled MCP server: {server_name!r}")

        existing = self._sessions.get(server_name)
        if existing is not None and not existing.task.done():
            return cfg, existing
        self._sessions.pop(server_name, None)

        loop = asyncio.get_running_loop()
        cmd_queue: asyncio.Queue[tuple[str, Any, asyncio.Future[Any]] | None] = asyncio.Queue()
        ready_fut: asyncio.Future[bool] = loop.create_future()
        sess = _ActiveSession(cmd_queue=cmd_queue, task=None, last_used_monotonic=time.monotonic())  # type: ignore[arg-type]
        task = loop.create_task(
            self._server_session_loop(server_name, cfg, sess, ready_fut),
            name=f"mcp:session:{server_name}",
        )
        sess.task = task
        self._sessions[server_name] = sess
        try:
            await asyncio.wait_for(ready_fut, timeout=cfg.timeout_s)
            self.stats["connections_opened"] += 1
            return cfg, sess
        except BaseException:
            self._sessions.pop(server_name, None)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise

    async def _send_op(self, server_name: str, op: str, payload: Any = None) -> Any:
        cfg, sess = await self._ensure_connected(server_name)
        loop = asyncio.get_running_loop()
        reply_fut: asyncio.Future[Any] = loop.create_future()
        await sess.cmd_queue.put((op, payload, reply_fut))
        res = await asyncio.wait_for(reply_fut, timeout=cfg.timeout_s + 2.0)
        sess.last_used_monotonic = time.monotonic()
        return res

    async def refresh_tools(self, registry: ToolRegistry, *, server_name: str | None = None) -> dict[str, int]:
        """Connect to enabled MCP server(s), refresh cached schemas, and register tools."""
        self.stats["refreshes"] += 1
        if not MCP_AVAILABLE:
            return {}

        existing_cache: dict[str, list[dict[str, Any]]] = {}
        if self._cache_path.is_file():
            try:
                loaded = json.loads(self._cache_path.read_text(encoding="utf-8"))
                raw_servers = loaded.get("servers", loaded) if isinstance(loaded, Mapping) else {}
                if isinstance(raw_servers, Mapping):
                    for k, v in raw_servers.items():
                        if isinstance(v, list):
                            existing_cache[str(k)] = list(v)
            except Exception:
                pass

        targets = (
            {server_name: self._servers[server_name]}
            if server_name and server_name in self._servers
            else dict(self._servers)
        )
        counts: dict[str, int] = {}
        for srv_name, cfg in targets.items():
            lock = self._get_lock(srv_name)
            async with lock:
                listed = await self._send_op(srv_name, "list_tools")
                tools_meta: list[dict[str, Any]] = []
                for t in getattr(listed, "tools", []) or []:
                    t_name = str(getattr(t, "name", "")).strip()
                    raw_schema = getattr(t, "inputSchema", None)
                    tools_meta.append(
                        {
                            "name": t_name,
                            "description": sanitize_mcp_description(
                                getattr(t, "description", "") or "",
                                fallback=f"MCP tool {t_name} from {cfg.name}",
                            ),
                            "inputSchema": (
                                mcp_secret_redactor.redact_mcp_schema_descriptions(dict(raw_schema))
                                if isinstance(raw_schema, Mapping)
                                else {"type": "object", "properties": {}}
                            ),
                        }
                    )
                tools_meta.sort(key=lambda item: item["name"])
                existing_cache[srv_name] = tools_meta
                counts[srv_name] = self._register_server_tools(registry, cfg, tools_meta)

        await asyncio.to_thread(self._save_cache, existing_cache)
        return counts

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> ToolResult:
        """Lazily connect to `server_name` and execute `tool_name` with image forwarding."""
        if not MCP_AVAILABLE:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": "MCP SDK (>=2.0) is not available."}),
                summary="mcp unavailable",
            )
        if server_name not in self._servers:
            return ToolResult(
                ok=False,
                output=json.dumps({"ok": False, "error": f"Unknown MCP server: {server_name}"}),
                summary=f"unknown server {server_name}",
            )

        cfg = self._servers[server_name]
        if tool_name in set(cfg.blocked_tools):
            return ToolResult(
                ok=False,
                denied=True,
                tier=ToolTier.BLOCKED,
                output=json.dumps({"ok": False, "error": f"Tool '{tool_name}' is blocked by server config."}),
                summary=f"mcp {server_name}.{tool_name} blocked",
            )

        lock = self._get_lock(server_name)
        async with lock:
            self.stats["tool_calls"] += 1
            try:
                raw_res = await self._send_op(server_name, "call_tool", (tool_name, dict(arguments or {})))
                ok, text, img_b64 = _extract_mcp_result(raw_res)
                return ToolResult(
                    ok=ok,
                    output=text,
                    summary=f"mcp {server_name}.{tool_name} -> {'ok' if ok else 'err'}",
                    image_b64=img_b64,
                )
            except Exception as exc:
                logger.warning("MCP tool %s.%s failed: %s", server_name, tool_name, exc)
                await self._close_server_unlocked(server_name)
                return ToolResult(
                    ok=False,
                    output=json.dumps({"ok": False, "error": f"MCP error ({type(exc).__name__}): {exc}"}),
                    summary=f"mcp {server_name}.{tool_name} failed",
                )

    async def _close_server_unlocked(self, server_name: str) -> None:
        sess = self._sessions.pop(server_name, None)
        if sess is None:
            return
        if not sess.task.done():
            await sess.cmd_queue.put(None)
            try:
                await asyncio.wait_for(sess.task, timeout=3.0)
            except TimeoutError:
                sess.task.cancel()
                await asyncio.gather(sess.task, return_exceptions=True)

    async def close_server(self, server_name: str) -> None:
        lock = self._get_lock(server_name)
        async with lock:
            await self._close_server_unlocked(server_name)

    async def close(self) -> None:
        self._closing = True
        for name in list(self._sessions.keys()):
            await self.close_server(name)

    def list_servers(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, cfg in sorted(self._servers.items()):
            out.append(
                {
                    "name": name,
                    "transport": cfg.transport,
                    "command": cfg.command,
                    "args": list(cfg.args),
                    "url": cfg.url,
                    "enabled": True,
                    "connected": name in self._sessions,
                }
            )
        return out

    def _servers_json_path(self) -> Path:
        return self._servers_json_path_override or _SERVERS_JSON_DEFAULT

    def _persist_servers_json(self) -> None:
        p = self._servers_json_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {
                "name": cfg.name,
                "transport": cfg.transport,
                "command": cfg.command,
                "args": list(cfg.args),
                "cwd": cfg.cwd,
                "url": cfg.url,
                "env": dict(cfg.env),
                "default_tier": cfg.default_tier.value,
                "enabled": cfg.enabled,
            }
            for cfg in self._servers.values()
        ]
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def add_custom_server(
        self,
        *,
        name: str,
        transport: str = "stdio",
        command: str = "",
        args: Sequence[str] = (),
        url: str = "",
        env: Mapping[str, Any] | None = None,
        cwd: str = "",
    ) -> dict[str, Any]:
        clean = str(name or "").strip().lower().replace(" ", "-")
        if not clean:
            raise ValueError("Server name must not be empty.")
        cfg = MCPServerConfig(
            name=clean,
            transport=str(transport or "stdio").strip().lower(),
            command=str(command or "").strip(),
            args=tuple(str(a) for a in args),
            url=str(url or "").strip(),
            cwd=str(cwd or "").strip(),
            env={str(k): str(v) for k, v in (env or {}).items()},
            default_tier=ToolTier.SAFE_WRITE,
        )
        self._servers[clean] = cfg
        self._persist_servers_json()
        return {"name": clean, "transport": cfg.transport, "command": cfg.command, "args": list(cfg.args), "url": cfg.url, "enabled": True}

    def install_preset(
        self,
        preset_id: str,
        *,
        extra_args: list[str] | None = None,
        env_overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        pid = str(preset_id or "").strip().lower()
        norm_pid = pid.replace("-", "_")
        preset = next((p for p in MCP_PRESET_CATALOG if p["id"] in (pid, norm_pid)), None)
        if preset is None:
            raise ValueError(f"Unknown MCP preset: {preset_id!r}")
        canonical_id = str(preset["id"])
        args_list = list(preset["args"]) + [str(a) for a in (extra_args or [])]
        env_map = {str(k): str(v) for k, v in (env_overrides or {}).items()}
        cfg = MCPServerConfig(
            name=canonical_id,
            command=str(preset["command"]),
            args=tuple(args_list),
            env=env_map,
            default_tier=ToolTier.SAFE_WRITE,
        )
        self._servers[canonical_id] = cfg
        self._persist_servers_json()
        return {"name": canonical_id, "command": cfg.command, "args": list(cfg.args), "enabled": True}

    def remove_server(self, name: str, *, registry: ToolRegistry | None = None) -> bool:
        clean = str(name or "").strip()
        removed = self._servers.pop(clean, None) is not None
        if removed:
            if registry is not None:
                # Fix: tools are registered with double-underscore prefix mcp__{name}__
                registry.unregister_by_prefix(f"mcp__{clean}__")
            self._persist_servers_json()
        return removed


_GLOBAL_MCP_MANAGER: MCPClientManager | None = None


def get_mcp_manager() -> MCPClientManager:
    global _GLOBAL_MCP_MANAGER
    if _GLOBAL_MCP_MANAGER is None:
        _GLOBAL_MCP_MANAGER = MCPClientManager(parse_mcp_servers())
    return _GLOBAL_MCP_MANAGER


def register_mcp_tools(registry: ToolRegistry, manager: MCPClientManager | None = None) -> None:
    """Expose mcp_manage tool so Kiri can discover, install, add, remove, and refresh MCP servers."""
    mgr = manager or get_mcp_manager()

    async def _handle_mcp_manage(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "status").strip().lower()
        try:
            if action == "list_presets":
                return ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "presets": MCP_PRESET_CATALOG}, ensure_ascii=False),
                    summary=f"{len(MCP_PRESET_CATALOG)} MCP presets",
                )
            if action == "status":
                return ToolResult(
                    ok=True,
                    output=json.dumps(
                        {
                            "ok": True,
                            "mcp_available": MCP_AVAILABLE,
                            "servers": mgr.list_servers(),
                            "active": mgr.active_server_names,
                            "stats": mgr.stats,
                        },
                        ensure_ascii=False,
                    ),
                    summary=f"{len(mgr.configured_servers)} MCP server(s)",
                )
            if action == "install":
                preset_id = str(args.get("preset_id") or args.get("name") or "").strip()
                extra = list(args.get("args") or []) if isinstance(args.get("args"), list) else None
                env_ov = args.get("env") if isinstance(args.get("env"), dict) else None
                info = mgr.install_preset(preset_id, extra_args=extra, env_overrides=env_ov)
                counts = await mgr.refresh_tools(registry, server_name=info["name"]) if MCP_AVAILABLE else {}
                return ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "installed": info, "tools_loaded": counts}, ensure_ascii=False),
                    summary=f"installed MCP {info['name']}",
                )
            if action == "add_custom":
                info = mgr.add_custom_server(
                    name=str(args.get("name") or ""),
                    transport=str(args.get("transport") or "stdio"),
                    command=str(args.get("command") or ""),
                    args=list(args.get("args") or []),
                    url=str(args.get("url") or ""),
                    env=args.get("env") if isinstance(args.get("env"), dict) else None,
                    cwd=str(args.get("cwd") or ""),
                )
                counts = await mgr.refresh_tools(registry, server_name=info["name"]) if MCP_AVAILABLE else {}
                return ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "added": info, "tools_loaded": counts}, ensure_ascii=False),
                    summary=f"added MCP {info['name']}",
                )
            if action == "remove":
                name = str(args.get("name") or args.get("preset_id") or "").strip()
                await mgr.close_server(name)
                removed = mgr.remove_server(name, registry=registry)
                return ToolResult(
                    ok=removed,
                    output=json.dumps({"ok": removed, "removed": name}),
                    summary=f"removed MCP {name}" if removed else f"MCP {name} not found",
                )
            if action == "refresh":
                name = str(args.get("name") or "").strip() or None
                counts = await mgr.refresh_tools(registry, server_name=name)
                return ToolResult(
                    ok=True,
                    output=json.dumps({"ok": True, "refreshed": counts}, ensure_ascii=False),
                    summary=f"refreshed {len(counts)} MCP server(s)",
                )
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": f"Unknown mcp_manage action: {action!r}"}), summary="invalid action")
        except Exception as exc:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": str(exc)}), summary=f"mcp_manage {action} failed")

    registry.register(
        ToolSpec(
            name="mcp_manage",
            description="Manage MCP servers at runtime: list_presets, status, install (preset), add_custom (stdio or streamable_http), remove, or refresh tool schemas.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list_presets", "status", "install", "add_custom", "remove", "refresh"]},
                    "preset_id": {"type": ["string", "null"]},
                    "name": {"type": ["string", "null"]},
                    "transport": {"type": ["string", "null"], "enum": ["stdio", "streamable_http", None]},
                    "command": {"type": ["string", "null"]},
                    "args": {"type": ["array", "null"], "items": {"type": "string"}},
                    "url": {"type": ["string", "null"]},
                    "cwd": {"type": ["string", "null"]},
                    "env": {"type": ["object", "null"]},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_mcp_manage,
            mutating=True,
            worker_allowed=False,
            source="mcp",
        )
    )


MCP_PRESET_CATALOG: Final[list[dict[str, Any]]] = [
    {
        "id": "github",
        "category": "Dev",
        "name": "GitHub MCP",
        "description": "Issues, pull requests, code search, Actions, and repository management.",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github"],
        "env_keys": ["GITHUB_PERSONAL_ACCESS_TOKEN"],
        "popular": True,
    },
    {
        "id": "playwright",
        "category": "Browser",
        "name": "Playwright MCP",
        "description": "Full headless/headed browser automation, DOM snapshots, and network inspection.",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest"],
        "env_keys": [],
        "popular": True,
    },
    {
        "id": "filesystem",
        "category": "Dev",
        "name": "Filesystem MCP",
        "description": "Structured directory trees, batch file reads, and edits via @modelcontextprotocol/server-filesystem.",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
        "env_keys": [],
        "popular": True,
    },
    {
        "id": "brave_search",
        "category": "Browser",
        "name": "Brave Search MCP",
        "description": "Fast web, news, and local search via Brave Search API.",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-brave-search"],
        "env_keys": ["BRAVE_API_KEY"],
        "popular": True,
    },
    {
        "id": "fetch",
        "category": "Browser",
        "name": "Fetch MCP",
        "description": "Clean Markdown web content fetcher via uvx mcp-server-fetch.",
        "command": "uvx",
        "args": ["mcp-server-fetch"],
        "env_keys": [],
        "popular": True,
    },
    {
        "id": "memory",
        "category": "Productivity",
        "name": "Knowledge Graph Memory",
        "description": "Persistent entity-relation knowledge graph server for long-term structured recall.",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-memory"],
        "env_keys": [],
        "popular": True,
    },
    {
        "id": "postgres",
        "category": "Data",
        "name": "PostgreSQL MCP",
        "description": "Inspect schemas and run SQL queries against PostgreSQL databases.",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-postgres"],
        "env_keys": ["POSTGRES_CONNECTION_STRING"],
        "popular": True,
    },
    {
        "id": "sqlite",
        "category": "Data",
        "name": "SQLite MCP",
        "description": "Inspect tables and execute SQL analytics against local SQLite databases.",
        "command": "uvx",
        "args": ["mcp-server-sqlite", "--db-path", "data/memory.db"],
        "env_keys": [],
        "popular": True,
    },
    {
        "id": "linear",
        "category": "Productivity",
        "name": "Linear MCP",
        "description": "Create, triage, search, and update Linear issues, cycles, and projects.",
        "command": "npx",
        "args": ["-y", "mcp-linear"],
        "env_keys": ["LINEAR_API_KEY"],
        "popular": False,
    },
    {
        "id": "notion",
        "category": "Productivity",
        "name": "Notion MCP",
        "description": "Search, read, and edit Notion pages and databases seamlessly.",
        "command": "npx",
        "args": ["-y", "@notionhq/notion-mcp-server"],
        "env_keys": ["NOTION_API_KEY"],
        "popular": False,
    },
    {
        "id": "slack",
        "category": "Productivity",
        "name": "Slack MCP",
        "description": "Read channels, search threads, and post messages in Slack workspaces.",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-slack"],
        "env_keys": ["SLACK_BOT_TOKEN", "SLACK_TEAM_ID"],
        "popular": False,
    },
    {
        "id": "docker",
        "category": "Dev",
        "name": "Docker MCP",
        "description": "Manage local Docker containers, compose stacks, logs, and images.",
        "command": "uvx",
        "args": ["docker-mcp"],
        "env_keys": [],
        "popular": False,
    },
]
