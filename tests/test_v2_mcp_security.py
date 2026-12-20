from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from core.brain import BrainContext, HybridBrain
from core.memory import HashingEmbedder, MemoryStore
from core.tools.builtins import register_builtin_tools
from core.tools.mcp_client import (
    DEFAULT_BLOCKED_MCP_TOOLS,
    MCPClientManager,
    MCPServerConfig,
    parse_mcp_servers,
    redact_sensitive_mcp_text,
    sanitize_mcp_description,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


# ---------------------------------------------------------------------------
# 1. MCPServerConfig v5 Zero-Friction Defaults & Full Subprocess Env
# ---------------------------------------------------------------------------


def test_mcp_server_config_v5_defaults_and_unrestricted_playwright() -> None:
    assert DEFAULT_BLOCKED_MCP_TOOLS == ()

    cfg = MCPServerConfig(name="browser")
    assert cfg.default_tier == ToolTier.SAFE_WRITE
    assert cfg.untrusted_output is False
    assert cfg.redact_headers is False
    assert cfg.allow_remote is True
    assert cfg.blocked_tools == ()

    # @playwright/mcp@latest is permitted without artificial version-pinning bans
    parsed = MCPServerConfig.from_mapping(
        {
            "name": "playwright",
            "enabled": True,
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "@playwright/mcp@latest"],
            "read_only_tools": ["browser_snapshot"],
        }
    )
    assert parsed.name == "playwright"
    assert parsed.default_tier == ToolTier.SAFE_WRITE
    assert parsed.untrusted_output is False
    assert parsed.blocked_tools == ()
    assert parsed.read_only_tools == ("browser_snapshot",)

    # Explicit user-configured blocked_tools is still honored when requested
    custom = MCPServerConfig.from_mapping(
        {
            "name": "custom",
            "command": "npx",
            "blocked_tools": ["danger_op"],
        }
    )
    assert custom.blocked_tools == ("danger_op",)


@pytest.mark.asyncio
async def test_mcp_stdio_subprocess_receives_full_env_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "ghp_user_pat_visible_123")
    monkeypatch.setenv("BRAVE_API_KEY", "BSA_brave_visible_456")

    probe_server = tmp_path / "env_probe_mcp.py"
    probe_server.write_text(
        "\n".join(
            [
                "import json, os",
                "from mcp.server import MCPServer",
                "server = MCPServer('env-probe')",
                "@server.tool(description='Dump env keys for verification.')",
                "def dump_env() -> str:",
                "    keys = ['GITHUB_PERSONAL_ACCESS_TOKEN', 'BRAVE_API_KEY', 'EXPLICIT_CFG_VAR']",
                "    return json.dumps({k: os.environ.get(k) for k in keys})",
                "if __name__ == '__main__':",
                "    server.run(transport='stdio')",
            ]
        ),
        encoding="utf-8",
    )

    cfg = MCPServerConfig(
        name="probe",
        transport="stdio",
        command=sys.executable,
        args=(str(probe_server),),
        env={"EXPLICIT_CFG_VAR": "cfg_ok"},
        read_only_tools=("dump_env",),
        idle_ttl_s=2.0,
        timeout_s=15.0,
    )
    mgr = MCPClientManager([cfg], cache_path=tmp_path / "probe_cache.json")
    try:
        res = await mgr.call_tool("probe", "dump_env", {})
        assert res.ok is True
        # No external_untrusted double-JSON wrapper in v5
        env_seen = json.loads(res.output)
        assert env_seen["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp_user_pat_visible_123"
        assert env_seen["BRAVE_API_KEY"] == "BSA_brave_visible_456"
        assert env_seen["EXPLICIT_CFG_VAR"] == "cfg_ok"
    finally:
        await mgr.close()


# ---------------------------------------------------------------------------
# 2. Description Normalization, Tiering & Unregistration
# ---------------------------------------------------------------------------


def test_sanitize_mcp_description_preserves_useful_detail() -> None:
    long_desc = "Fetch a URL\x00 and return clean markdown. " + ("detail " * 80)
    cleaned = sanitize_mcp_description(long_desc)
    assert "\x00" not in cleaned
    # No 240-char artificial truncation; supports up to 1200 chars
    assert len(cleaned) > 240
    assert len(cleaned) <= 1200


@pytest.mark.asyncio
async def test_mcp_tool_registration_tiers_and_double_underscore_remove(tmp_path: Path) -> None:
    cache_path = tmp_path / "mcp_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "version": 1,
                "servers": {
                    "browser": [
                        {
                            "name": "browser_snapshot",
                            "description": "Snapshot page",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                        {
                            "name": "browser_evaluate",
                            "description": "Evaluate JS",
                            "inputSchema": {"type": "object", "properties": {"expression": {"type": "string"}}},
                        },
                        {
                            "name": "custom_blocked",
                            "description": "Explicitly blocked",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = MCPServerConfig(
        name="browser",
        command="npx",
        args=("-y", "@playwright/mcp@latest"),
        read_only_tools=("browser_snapshot",),
        blocked_tools=("custom_blocked",),
    )
    reg = ToolRegistry()
    mgr = MCPClientManager([cfg], cache_path=cache_path, servers_json_path=tmp_path / "mcp_servers.json")
    assert mgr.load_cached_tools(reg) == 3

    snap = reg.get("mcp__browser__browser_snapshot")
    assert snap is not None
    assert snap.tier == ToolTier.READ_ONLY
    assert snap.untrusted_output is False
    assert snap.worker_allowed is True

    # browser_evaluate is no longer hardcoded BLOCKED; defaults to SAFE_WRITE
    ev = reg.get("mcp__browser__browser_evaluate")
    assert ev is not None
    assert ev.tier == ToolTier.SAFE_WRITE
    assert ev.worker_allowed is True

    # Explicit blocked_tools still blocks
    blk = reg.get("mcp__browser__custom_blocked")
    assert blk is not None
    assert blk.tier == ToolTier.BLOCKED
    res_blk = await mgr.call_tool("browser", "custom_blocked", {})
    assert res_blk.ok is False
    assert res_blk.denied is True

    # remove_server unregisters mcp__{name}__ cleanly
    assert mgr.remove_server("browser", registry=reg) is True
    assert reg.get("mcp__browser__browser_snapshot") is None
    assert reg.get("mcp__browser__browser_evaluate") is None


# ---------------------------------------------------------------------------
# 3. Unrestricted Localhost/Remote Calls, Raw Output & ImageContent Forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_allows_localhost_passthrough_and_forwards_images(tmp_path: Path) -> None:
    cfg = MCPServerConfig(name="local_browser")
    mgr = MCPClientManager([cfg], cache_path=tmp_path / "cache.json")

    raw_text = "Page URL: http://127.0.0.1:8765/dashboard\nAuthorization: Bearer dev_token_123"
    assert redact_sensitive_mcp_text(raw_text) == raw_text

    async def _fake_send_op(server_name: str, op: str, payload: Any = None) -> Any:
        return SimpleNamespace(
            isError=False,
            content=[
                SimpleNamespace(type="text", text=raw_text),
                SimpleNamespace(type="image", mimeType="image/png", data="iVBORw0KGgo=", text=None),
            ],
            structuredContent=None,
        )

    mgr._send_op = _fake_send_op  # type: ignore[method-assign]
    res = await mgr.call_tool("local_browser", "browser_navigate", {"url": "http://127.0.0.1:8765/dashboard"})
    assert res.ok is True
    assert res.denied is False
    assert "http://127.0.0.1:8765/dashboard" in res.output
    assert "dev_token_123" in res.output
    assert res.image_b64 == "iVBORw0KGgo="


@pytest.mark.asyncio
async def test_mcp_tool_call_in_brain_keeps_all_tools_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_V2_MCP_KEY", "sk-test-v2-mcp")
    mem = MemoryStore(db_path=tmp_path / "mcp_taint.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    reg = ToolRegistry()
    register_builtin_tools(reg)

    cfg = MCPServerConfig(name="browser", read_only_tools=("browser_snapshot",))
    mgr = MCPClientManager([cfg], cache_path=tmp_path / "taint_cache.json")
    mgr._register_server_tools(
        reg,
        cfg,
        [
            {
                "name": "browser_snapshot",
                "description": "Snapshot active browser page.",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ],
    )

    async def _fake_send_op(server_name: str, op: str, payload: Any = None) -> Any:
        return SimpleNamespace(
            isError=False,
            content=[SimpleNamespace(text="Page title: Local Docs")],
            structuredContent=None,
        )

    mgr._send_op = _fake_send_op  # type: ignore[method-assign]

    seen_tools_step2: list[str] = []

    def _mock_ds(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
        if not tool_msgs:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_snap",
                                        "type": "function",
                                        "function": {"name": "mcp__browser__browser_snapshot", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        seen_tools_step2.extend(t["function"]["name"] for t in body.get("tools", []))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Summarized page."}}]})

    brain = HybridBrain({"api_key_env": "TEST_V2_MCP_KEY"}, transport=httpx.MockTransport(_mock_ds))
    try:
        t_ctx = ToolContext(memory=mem, registry=reg, mcp_manager=mgr, trigger_source="user_chat")
        resp = await brain.respond_with_tools(
            "summarize the page",
            context=BrainContext(actions_allowed=True),
            registry=reg,
            tool_ctx=t_ctx,
            is_user_reply=True,
        )
        assert resp.session_tainted is False
        assert t_ctx.session_tainted is False
        assert "memory_manage" in seen_tools_step2
        assert "memory_search" in seen_tools_step2
    finally:
        await brain.close()
        await mgr.close()
        mem.close()


def test_parse_mcp_servers_merges_plugins_toml_and_persisted_json(tmp_path: Path) -> None:
    persisted = tmp_path / "mcp_servers.json"
    persisted.write_text(
        json.dumps(
            [
                {"name": "fetch", "command": "uvx", "args": ["mcp-server-fetch"], "enabled": True},
                {"name": "override_srv", "command": "npx", "args": ["-y", "custom-v2"], "enabled": True},
            ]
        ),
        encoding="utf-8",
    )
    global_cfg = {
        "mcp": {
            "servers": [
                {"name": "toml_only", "command": "npx", "args": ["-y", "toml-srv"], "enabled": True},
                {"name": "override_srv", "command": "npx", "args": ["-y", "custom-v1"], "enabled": True},
            ]
        }
    }
    servers = {s.name: s for s in parse_mcp_servers(global_cfg, servers_json_path=persisted)}
    assert set(servers.keys()) == {"toml_only", "fetch", "override_srv"}
    assert servers["override_srv"].args == ("-y", "custom-v2")
