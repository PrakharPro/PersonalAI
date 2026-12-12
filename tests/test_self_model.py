from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.memory import HashingEmbedder, MemoryStore
from core.self_model import build_static_capability_manifest
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.dev_runner import register_dev_runner_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.mcp_client import MCPClientManager, MCPServerConfig
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import WorkspaceManager
from core.worker import BackgroundWorker, register_worker_tools


def _full_registry(cfg: dict[str, Any] | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_dev_runner_tools(reg, cfg or {})
    register_worker_tools(reg)
    return reg


# ---------------------------------------------------------------------------
# 1. Boot Capability Manifest Determinism, Dynamism & Prefix-Cache Safety
# ---------------------------------------------------------------------------


def test_capability_manifest_reflects_config_and_plugins_dynamically() -> None:
    cfg = {
        "memory": {"enabled": True},
        "vision": {"allow_assistant_peek": True},
        "brain": {"deepseek_model": "deepseek-flash", "local_fallback_policy": "emergency_only"},
        "worker": {"enabled": True},
        "agent": {
            "workspaces": {
                "default_workspace": "desktop_friend",
                "desktop_friend": "C:/Users/secret_user/projects/desktop_friend",
                "godot_demo": "D:/private/repos/godot_demo",
            }
        },
        "mcp": {
            "servers": [
                {
                    "name": "github_srv",
                    "enabled": True,
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@modelcontextprotocol/server-github"],
                    "env": {"GITHUB_TOKEN": "ghp_SUPER_SECRET_12345"},
                    "read_only_tools": ["list_issues"],
                },
                {
                    "name": "disabled_srv",
                    "enabled": False,
                    "transport": "stdio",
                    "command": "npx",
                },
            ]
        },
    }
    reg = _full_registry(cfg)
    reg.register(
        ToolSpec(
            name="mcp__github_srv__list_issues",
            description="List issues",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            source="mcp:github_srv",
        )
    )
    loaded_plugins = {
        "sense.win32_window": object(),
        "sense.media_sense": object(),
        "sense.browser_bridge": object(),
        "rule.stuck_vs_dodging": object(),
        "rule.auto_focus": object(),
        "reaction.avatar_ws": object(),
    }

    manifest = build_static_capability_manifest(reg, cfg, loaded_plugins)
    lines = manifest.splitlines()
    assert lines[0] == "[RUNTIME CAPABILITIES]"
    assert 8 <= len(lines) <= 12

    assert "WAL SQLite" in manifest
    assert (
        "memories, chat_turns, assistant_activity_log, focus_sessions, background_jobs, "
        "inner_life_state, episodic_diary, open_loops, daily_engagement, app_usage_daily"
    ) in manifest
    assert "win32_window" in manifest
    assert "media_sense" in manifest
    assert "browser_bridge" in manifest
    assert "stuck_vs_dodging" in manifest
    assert "auto_focus" in manifest
    assert "fullscreen_guard" not in manifest
    assert "on-demand screen_peek" in manifest
    assert "desktop_friend (default), godot_demo" in manifest
    assert "github_srv (1 cached tools)" in manifest
    assert "disabled_srv" not in manifest
    assert "repo_diff_audit" in manifest
    assert "self_inspect" in manifest

    # Zero raw paths or secret values
    assert "C:/Users/secret_user" not in manifest
    assert "D:/private/repos" not in manifest
    assert "ghp_SUPER_SECRET_12345" not in manifest
    assert "GITHUB_TOKEN" not in manifest

    # Disabled features reflect dynamically
    disabled_cfg = {
        "memory": {"enabled": False},
        "vision": {"allow_assistant_peek": False},
        "worker": {"enabled": False},
        "brain": {"deepseek_model": "deepseek-flash", "local_fallback_policy": "never"},
    }
    disabled_manifest = build_static_capability_manifest(ToolRegistry(), disabled_cfg, {})
    assert "persistence is disabled" in disabled_manifest
    assert "Active Senses: none." in disabled_manifest
    assert "screen_peek disabled" in disabled_manifest
    assert "Workspaces: none configured." in disabled_manifest
    assert "MCP Servers: none configured" in disabled_manifest
    assert "Async Worker: disabled" in disabled_manifest


def test_capability_manifest_is_byte_identical_and_prefix_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-prefix-key-999")
    cfg_a = {
        "memory": {"enabled": True},
        "vision": {"allow_assistant_peek": True},
        "worker": {"enabled": True},
        "agent": {"workspaces": {"default_workspace": "alpha", "zeta": ".", "alpha": "."}},
        "mcp": {
            "servers": [
                {"name": "beta_mcp", "enabled": True, "transport": "stdio", "command": "echo"},
                {"name": "alpha_mcp", "enabled": True, "transport": "stdio", "command": "echo"},
            ]
        },
    }
    cfg_b = {
        "worker": {"enabled": True},
        "vision": {"allow_assistant_peek": True},
        "memory": {"enabled": True},
        "mcp": {
            "servers": [
                {"name": "alpha_mcp", "enabled": True, "transport": "stdio", "command": "echo"},
                {"name": "beta_mcp", "enabled": True, "transport": "stdio", "command": "echo"},
            ]
        },
        "agent": {"workspaces": {"alpha": ".", "zeta": ".", "default_workspace": "alpha"}},
    }
    reg = _full_registry(cfg_a)
    plugins_a = ["sense.idle_hook", "sense.win32_window", "rule.auto_focus"]
    plugins_b = ["rule.auto_focus", "sense.win32_window", "sense.idle_hook"]

    m1 = build_static_capability_manifest(reg, cfg_a, plugins_a)
    m2 = build_static_capability_manifest(reg, cfg_b, plugins_b)
    assert m1 == m2
    assert "sk-secret-prefix-key-999" not in m1

    # Default HybridBrain without manifest preserves exact STATIC_SYSTEM_PROMPT identity
    plain_brain = HybridBrain({"api_key_env": "DEEPSEEK_API_KEY"})
    assert plain_brain.build_messages("hi")[0]["content"] is STATIC_SYSTEM_PROMPT

    # HybridBrain with frozen boot manifest keeps messages[0] byte-identical across turns
    boot_brain = HybridBrain({"api_key_env": "DEEPSEEK_API_KEY"}, capability_manifest=m1)
    msg_turn1 = boot_brain.build_messages(
        "first turn",
        context=BrainContext(
            local_time_str="2026-12-12 09:00",
            active_window_process="code.exe",
            active_window_title="main.py",
            snark_locked=False,
            privacy_mode=False,
            workspace_hint="alpha",
        ),
    )
    msg_turn2 = boot_brain.build_messages(
        "second turn",
        context=BrainContext(
            local_time_str="2026-12-12 23:45",
            active_window_process="chrome.exe",
            active_window_title="docs",
            snark_locked=True,
            privacy_mode=True,
            workspace_hint="zeta",
        ),
    )
    assert msg_turn1[0]["content"] == msg_turn2[0]["content"]
    assert msg_turn1[0]["content"].startswith(STATIC_SYSTEM_PROMPT)
    assert "[RUNTIME CAPABILITIES]" in msg_turn1[0]["content"]
    assert "2026-12-12" not in msg_turn1[0]["content"]


# ---------------------------------------------------------------------------
# 2. Live self_inspect Tool Behavior & Secret Hygiene
# ---------------------------------------------------------------------------


async def test_self_inspect_schema_and_live_sections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-live-secret-token-xyz")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-top-secret-abc")

    ws_main = tmp_path / "secret_parent_dir" / "my_repo"
    ws_other = tmp_path / "secret_parent_dir" / "notes_vault"
    ws_main.mkdir(parents=True)
    ws_other.mkdir(parents=True)

    global_cfg: dict[str, Any] = {
        "agent": {
            "workspaces": {
                "default_workspace": "my_repo",
                "my_repo": str(ws_main),
                "notes_vault": str(ws_other),
            }
        },
        "worker": {"enabled": True, "max_worker_jobs_per_day": 7},
        "mcp": {
            "servers": [
                {
                    "name": "tiny",
                    "enabled": True,
                    "transport": "stdio",
                    "command": "python",
                    "args": ["-m", "secret_arg"],
                    "env": {"API_SECRET": "super_secret_env_val"},
                },
                {
                    "name": "web_srv",
                    "enabled": True,
                    "transport": "streamable_http",
                    "url": "http://127.0.0.1:9999/mcp?token=secret_url_tok",
                },
            ]
        },
    }

    reg = _full_registry(global_cfg)
    spec = reg.get("self_inspect")
    assert spec is not None
    assert spec.tier == ToolTier.READ_ONLY
    assert spec.mutating is False
    assert spec.worker_allowed is True
    assert spec.parameters["additionalProperties"] is False
    assert spec.parameters["required"] == ["section"]

    reg.register(
        ToolSpec(
            name="mcp__tiny__echo",
            description="Echo",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            source="mcp:tiny",
        )
    )

    mem = MemoryStore(db_path=tmp_path / "self_inspect.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        mem.add_memory("goals", "Ship self-model", provenance="user_explicit")
        mem.add_memory("preferences", "Concise answers", provenance="user_explicit")
        j1 = mem.enqueue_job("repo_diff_audit", priority="offpeak")
        j2 = mem.enqueue_job("episodic_digest", priority="now")
        mem.complete_job(j2["id"], result_summary="done", result_markdown="done")

        state = CompanionState()
        state.set_privacy_mode(True)
        state.set_snark_lock(True, reason="testing")
        state.set_allow_assistant_peek(False)
        state.set_contract("Finish self-model", keywords=["self_model", "pytest"])
        state.update_work_assessment(
            label="stuck",
            confidence=0.85,
            friction_score=0.85,
            avoidance_score=0.0,
            reasons=["debugging"],
        )
        state.record_window_transition(process="code.exe", title="notes_vault - Editor")

        ws_mgr = WorkspaceManager.from_global_config(global_cfg)
        mcp_mgr = MCPClientManager(
            [
                MCPServerConfig(name="tiny", enabled=True, transport="stdio", command="python"),
                MCPServerConfig(name="web_srv", enabled=True, transport="streamable_http", url="http://127.0.0.1:9999/mcp"),
            ],
            cache_path=tmp_path / "mcp_cache.json",
        )
        # Simulate one active MCP session without spawning a real subprocess
        class _FakeTask:
            def done(self) -> bool:
                return False

        mcp_mgr._sessions["tiny"] = type(
            "_FakeSess",
            (),
            {"task": _FakeTask()},
        )()

        fixed_peak_utc = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)  # Monday 02:00 UTC -> peak!
        brain = HybridBrain(
            {
                "api_key_env": "DEEPSEEK_API_KEY",
                "max_autonomous_quips_per_day": 5,
                "max_daily_lookup_hops": 20,
            },
            now_dt_provider=lambda: fixed_peak_utc,
        )
        brain._autonomous_budget_date = "2026-12-14"
        brain._autonomous_quips_used = 2
        brain.consume_lookup_hop()

        worker = BackgroundWorker(
            memory=mem,
            brain=brain,
            registry=reg,
            state=state,
            workspace_manager=ws_mgr,
            config=global_cfg["worker"],
            now_utc_provider=lambda: fixed_peak_utc,
        )

        ctx = ToolContext(
            state=state,
            memory=mem,
            brain=brain,
            global_config=global_cfg,
            workspace_manager=ws_mgr,
            worker=worker,
            mcp_manager=mcp_mgr,
            registry=reg,
            allow_screen_peek=True,
        )

        res_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert res_all.ok is True
        data = json.loads(res_all.output)
        assert data["section"] == "all"

        # State
        assert data["state"]["privacy_mode"] is True
        assert data["state"]["snark_locked"] is True
        assert data["state"]["allow_assistant_peek"] is False
        assert data["state"]["active_contract"]["goal"] == "Finish self-model"
        assert data["state"]["work_assessment"]["label"] == "stuck"
        assert data["state"]["familiarity_tier"] in ("new", "settled", "familiar")

        # Tools
        assert data["tools"]["READ_ONLY"]["count"] > 0
        assert "self_inspect" in data["tools"]["READ_ONLY"]["names"]
        assert "memory_clear_category" in data["tools"]["APPROVAL_REQUIRED"]["names"]

        # Workspaces (aliases only, zero raw paths)
        assert data["workspaces"]["aliases"] == ["my_repo", "notes_vault"]
        assert data["workspaces"]["default_workspace"] == "my_repo"
        assert data["workspaces"]["active_workspace"] == "notes_vault"

        # MCP
        assert data["mcp"]["enabled_count"] == 2
        srv_map = {s["name"]: s for s in data["mcp"]["servers"]}
        assert srv_map["tiny"]["status"] == "connected"
        assert srv_map["tiny"]["cached_tool_count"] == 1
        assert srv_map["web_srv"]["status"] == "idle/lazy"
        assert srv_map["web_srv"]["cached_tool_count"] == 0

        # Worker (Monday 02:00 UTC is peak; next offpeak is 04:00 UTC)
        assert data["worker"]["enabled"] is True
        assert data["worker"]["is_offpeak"] is False
        assert "04:00:00+00:00" in data["worker"]["next_offpeak_utc"]
        assert data["worker"]["jobs"]["queued"] == 1
        assert data["worker"]["jobs"]["completed"] == 1

        # Budgets
        assert data["budgets"]["autonomous_quips"] == {"cap": 5, "used_today": 2, "remaining": 3}
        assert data["budgets"]["worker_jobs"]["cap"] == 7
        assert data["budgets"]["chat_safety_fuse"]["daily_lookup_hops"] == {
            "cap": 20,
            "used_today": 1,
            "remaining": 19,
        }
        assert data["budgets"]["active_memories"] == 2

        # Zero secret / raw path leakage across serialized output
        raw_out = res_all.output
        for forbidden in (
            "DEEPSEEK_API_KEY",
            "sk-live-secret-token-xyz",
            "ghp-top-secret-abc",
            "secret_parent_dir",
            "super_secret_env_val",
            "secret_arg",
            "secret_url_tok",
            ".env",
        ):
            assert forbidden not in raw_out

        # Individual section filtering works cleanly
        for sec in ("state", "tools", "workspaces", "mcp", "worker", "budgets"):
            sub_res = await reg.execute("self_inspect", {"section": sec}, ctx)
            assert sub_res.ok is True
            sub_data = json.loads(sub_res.output)
            assert sub_data["section"] == sec
            assert sec in sub_data

        bad_res = await reg.execute("self_inspect", {"section": "nonexistent"}, ctx)
        assert bad_res.ok is False

        await brain.close()
    finally:
        mem.close()
