from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import time
import urllib.parse
from typing import Any, Mapping, Sequence

from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    ToolTier,
    normalize_openai_schema,
)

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


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower()
    return parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1")


def _parse_tier(raw: Any, default: ToolTier = ToolTier.APPROVAL_REQUIRED) -> ToolTier:
    val = str(raw or "").strip().upper()
    if val == ToolTier.READ_ONLY.value:
        return ToolTier.READ_ONLY
    if val == ToolTier.BLOCKED.value:
        return ToolTier.BLOCKED
    if val == ToolTier.APPROVAL_REQUIRED.value:
        return ToolTier.APPROVAL_REQUIRED
    return default


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """Configuration for one [[mcp.servers]] entry in plugins.toml."""

    name: str
    enabled: bool = True
    transport: str = "stdio"  # "stdio" | "streamable_http"
    command: str = ""
    args: tuple[str, ...] = ()
    cwd: str = ""
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    allow_remote: bool = False
    default_tier: ToolTier = ToolTier.APPROVAL_REQUIRED
    read_only_tools: tuple[str, ...] = ()
    idle_ttl_s: float = 120.0
    timeout_s: float = 20.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> MCPServerConfig:
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ValueError("MCP server entry missing 'name'")
        transport = str(raw.get("transport", "stdio")).strip().lower()
        if transport not in ("stdio", "streamable_http"):
            raise ValueError(f"Unsupported MCP transport {transport!r} for server {name!r}")
        raw_args = raw.get("args", ())
        args = tuple(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else ()
        raw_ro = raw.get("read_only_tools", ())
        ro_tools = tuple(str(t).strip() for t in raw_ro if str(t).strip()) if isinstance(raw_ro, (list, tuple)) else ()
        raw_env = raw.get("env", {})
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) else {}
        return cls(
            name=name,
            enabled=bool(raw.get("enabled", True)),
            transport=transport,
            command=str(raw.get("command", "")).strip(),
            args=args,
            cwd=str(raw.get("cwd", "")).strip(),
            env=env,
            url=str(raw.get("url", "")).strip(),
            allow_remote=bool(raw.get("allow_remote", False)),
            default_tier=_parse_tier(raw.get("default_tier"), ToolTier.APPROVAL_REQUIRED),
            read_only_tools=ro_tools,
            idle_ttl_s=max(0.05, float(raw.get("idle_ttl_s", 120.0))),
            timeout_s=max(1.0, float(raw.get("timeout_s", 20.0))),
        )


def parse_mcp_servers(global_config: Mapping[str, Any] | None) -> list[MCPServerConfig]:
    """Extract enabled [[mcp.servers]] definitions from plugins.toml dict."""
    if not isinstance(global_config, Mapping):
        return []
    mcp_section = global_config.get("mcp")
    if not isinstance(mcp_section, Mapping):
        return []
    raw_servers = mcp_section.get("servers")
    if not isinstance(raw_servers, list):
        return []
    configs: list[MCPServerConfig] = []
    for entry in raw_servers:
        if not isinstance(entry, Mapping):
            continue
        try:
            cfg = MCPServerConfig.from_mapping(entry)
        except Exception as exc:
            logger.warning("Skipping invalid [[mcp.servers]] entry: %s", exc)
            continue
        if cfg.enabled:
            configs.append(cfg)
    return configs


@dataclass(slots=True)
class _ActiveSession:
    cmd_queue: asyncio.Queue[tuple[str, Any, asyncio.Future[Any]] | None]
    task: asyncio.Task[None]
    last_used_monotonic: float = 0.0


def _extract_mcp_result_text(call_result: Any) -> tuple[bool, str]:
    is_error = bool(getattr(call_result, "isError", False))
    content_items = getattr(call_result, "content", None) or []
    parts: list[str] = []
    for item in content_items:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
        elif isinstance(item, Mapping) and "text" in item:
            parts.append(str(item["text"]))
        else:
            data = getattr(item, "data", None)
            if data is not None:
                parts.append(f"[binary data {len(str(data))} chars]")
            else:
                parts.append(str(item))
    structured = getattr(call_result, "structuredContent", None)
    if structured is not None and not parts:
        parts.append(json.dumps(structured, ensure_ascii=True))
    joined = "\n".join(p for p in parts if p).strip()
    if not joined:
        joined = json.dumps({"ok": not is_error}, ensure_ascii=True)
    return (not is_error), joined


class MCPClientManager:
    """Lazy official MCP v2 client manager with JSON schema caching and same-task session ownership."""

    def __init__(
        self,
        servers: Sequence[MCPServerConfig] = (),
        *,
        cache_path: Path | str = Path("data/mcp_tool_cache.json"),
    ) -> None:
        self._servers: dict[str, MCPServerConfig] = {
            cfg.name: cfg for cfg in servers if cfg.enabled
        }
        self._cache_path = Path(cache_path)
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
        count = 0
        for item in tools_meta:
            raw_name = str(item.get("name", "")).strip()
            if not raw_name:
                continue
            namespaced = f"{prefix}{raw_name}"
            desc = str(item.get("description", "") or f"MCP tool {raw_name} from {cfg.name}").strip()
            schema = normalize_openai_schema(
                item.get("inputSchema") if isinstance(item.get("inputSchema"), Mapping) else None
            )
            tier = ToolTier.READ_ONLY if raw_name in ro_set else cfg.default_tier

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
                    worker_allowed=(tier == ToolTier.READ_ONLY),
                    source=f"mcp:{cfg.name}",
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
            json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def _build_client(self, cfg: MCPServerConfig) -> Any:
        if not MCP_AVAILABLE:
            raise RuntimeError("MCP SDK (>=2.0) is not available.")
        if cfg.transport == "stdio":
            if not cfg.command:
                raise ValueError(f"MCP stdio server {cfg.name!r} missing 'command'")
            params = _StdioServerParameters(
                command=cfg.command,
                args=list(cfg.args),
                cwd=cfg.cwd or None,
                env=cfg.env or None,
            )
            return _McpClient(params, read_timeout_seconds=cfg.timeout_s)

        if not cfg.url:
            raise ValueError(f"MCP streamable_http server {cfg.name!r} missing 'url'")
        if not cfg.allow_remote and not _is_loopback_url(cfg.url):
            raise ValueError(
                f"MCP streamable_http server {cfg.name!r} blocked non-loopback URL {cfg.url!r} "
                "(set allow_remote=true to permit)."
            )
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

    async def refresh_tools(self, registry: ToolRegistry) -> dict[str, int]:
        """Connect briefly to enabled MCP servers, refresh cached schemas, and register tools."""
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

        counts: dict[str, int] = {}
        for srv_name, cfg in self._servers.items():
            lock = self._get_lock(srv_name)
            async with lock:
                listed = await self._send_op(srv_name, "list_tools")
                tools_meta: list[dict[str, Any]] = []
                for t in getattr(listed, "tools", []) or []:
                    raw_schema = getattr(t, "inputSchema", None)
                    tools_meta.append(
                        {
                            "name": str(getattr(t, "name", "")),
                            "description": str(getattr(t, "description", "") or ""),
                            "inputSchema": dict(raw_schema) if isinstance(raw_schema, Mapping) else {"type": "object", "properties": {}},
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
        """Lazily connect to `server_name`, execute `tool_name`, and rely on owner-task idle TTL."""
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

        lock = self._get_lock(server_name)
        async with lock:
            self.stats["tool_calls"] += 1
            try:
                raw_res = await self._send_op(server_name, "call_tool", (tool_name, dict(arguments or {})))
                ok, text = _extract_mcp_result_text(raw_res)
                return ToolResult(
                    ok=ok,
                    output=text,
                    summary=f"mcp {server_name}.{tool_name} -> {'ok' if ok else 'err'}",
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
