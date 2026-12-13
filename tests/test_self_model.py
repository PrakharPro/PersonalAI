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


# ---------------------------------------------------------------------------
# 3. Auto-Discovery, Projects, PC Awareness, and Capabilities Catalog
# ---------------------------------------------------------------------------


def test_capability_manifest_auto_discovers_pc_projects_tools_and_plugins(
    tmp_path: Path,
) -> None:
    from core.loader import PluginSpec, _LoadedPlugin
    from core.tools.pc_awareness import register_pc_awareness_tools
    from core.tools.project_tools import register_project_tools

    pc_dir = tmp_path / "private_pc_parent" / "docs"
    pc_dir.mkdir(parents=True)
    proj_parent = tmp_path / "private_proj_parent"
    proj_parent.mkdir(parents=True)

    reg = _full_registry({})
    register_pc_awareness_tools(reg)
    register_project_tools(reg)
    reg.register(
        ToolSpec(
            name="calendar_upcoming",
            description="Read upcoming events.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            source="calendar_ext",
        )
    )

    loaded_plugins = {
        "rule.brain_chat": _LoadedPlugin(
            spec=PluginSpec(kind="rule", name="brain_chat", target=object(), description="Chat router")
        ),
        "rule.inner_life": _LoadedPlugin(
            spec=PluginSpec(kind="rule", name="inner_life", target=object(), description="Circadian props")
        ),
        "rule.custom_tracker": _LoadedPlugin(
            spec=PluginSpec(kind="rule", name="custom_tracker", target=object(), description="Tracks focus milestones")
        ),
    }

    cfg_unconfigured: dict[str, Any] = {
        "memory": {"enabled": True},
        "projects": {"enabled": True},
    }
    m_unconf = build_static_capability_manifest(reg, cfg_unconfigured, loaded_plugins)
    lines_unconf = m_unconf.splitlines()
    assert 8 <= len(lines_unconf) <= 12
    assert "rsi_runs, projects, project_runs" in m_unconf
    assert "app usage (pc_usage_summary) ready; pc_* folder browsing installed but no [agent.pc_roots]" in m_unconf
    assert "project_* tools, Approval Cards, and live progress/Cancel UI are installed" in m_unconf
    assert "calendar_ext" in m_unconf
    assert "inner_life" in m_unconf
    assert "custom_tracker (Tracks focus milestones)" in m_unconf
    assert "brain_chat" not in m_unconf

    cfg_configured: dict[str, Any] = {
        "memory": {"enabled": True},
        "agent": {"pc_roots": {"docs": str(pc_dir)}},
        "projects": {"enabled": True, "roots": {"dev": str(proj_parent)}},
    }
    m_conf_a = build_static_capability_manifest(reg, cfg_configured, loaded_plugins)
    m_conf_b = build_static_capability_manifest(reg, cfg_configured, list(reversed(list(loaded_plugins.keys()))))
    # Deterministic on label names when built from mapping vs iterable
    assert len(m_conf_a.splitlines()) <= 12
    assert len(m_conf_b.splitlines()) <= 12
    assert m_conf_a == build_static_capability_manifest(reg, cfg_configured, dict(reversed(list(loaded_plugins.items()))))
    assert "in [agent.pc_roots] (docs)" in m_conf_a
    assert "create/adopt folders only under configured project roots (dev)" in m_conf_a
    assert "private_pc_parent" not in m_conf_a
    assert "private_proj_parent" not in m_conf_a
    assert ".env" not in m_conf_a


async def test_self_inspect_projects_pc_awareness_and_capabilities_catalog(
    tmp_path: Path,
) -> None:
    from core.loader import PluginSpec, _LoadedPlugin
    from core.projects.config import ProjectsConfig
    from core.tools.pc_awareness import register_pc_awareness_tools
    from core.tools.project_tools import register_project_tools

    pc_ok = tmp_path / "private_pc_root" / "notes"
    pc_ok.mkdir(parents=True)
    proj_ok = tmp_path / "private_projects_root"
    proj_ok.mkdir(parents=True)

    global_cfg: dict[str, Any] = {
        "agent": {
            "workspaces": {"default_workspace": "repo", "repo": str(tmp_path)},
            "pc_roots": {
                "notes": str(pc_ok),
                "bad_unc": r"\\server\private_share\pc_path",
            },
        },
        "projects": {
            "enabled": True,
            "roots": {
                "dev": str(proj_ok),
                "bad_proj": r"C:\Windows\System32\private_proj_bad",
            },
            "default_root": "dev",
            "default_mode": "accept-edits",
            "allow_auto_mode": False,
        },
        "rsi": {"enabled": True},
        "worker": {"enabled": True},
    }

    reg = _full_registry(global_cfg)
    register_pc_awareness_tools(reg)
    register_project_tools(reg)
    reg.register(
        ToolSpec(
            name="custom_ping",
            description="Ping custom extension and inspect .env safety scrubbing.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            source="custom_ext",
        )
    )

    mem = MemoryStore(db_path=tmp_path / "caps.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        proj_abs = proj_ok / "demo-app"
        proj_abs.mkdir()
        proj_row = mem.create_project(
            root_alias="dev",
            slug="demo-app",
            abs_path=str(proj_abs),
            description="Demo",
        )
        run_row = mem.create_project_run(
            project_id=int(proj_row["id"]),
            task="Add unit tests",
            mode="plan",
            transport="stream",
            status="running",
            now=datetime.now(timezone.utc),
        )

        class _StubProjectOrch:
            config = ProjectsConfig.from_global_config(global_cfg)

            def is_busy(self, project_id: int | None = None) -> bool:
                return True

            def active_run_ids(self) -> tuple[int, ...]:
                return (int(run_row["id"]),)

        loaded_plugins = {
            "sense.win32_window": _LoadedPlugin(
                spec=PluginSpec(kind="sense", name="win32_window", target=object(), description="Window hook")
            ),
            "rule.app_usage_tracker": _LoadedPlugin(
                spec=PluginSpec(
                    kind="rule",
                    name="app_usage_tracker",
                    target=object(),
                    description="Title-free usage rollup",
                )
            ),
        }

        ctx = ToolContext(
            state=CompanionState(),
            memory=mem,
            global_config=global_cfg,
            workspace_manager=WorkspaceManager.from_global_config(global_cfg),
            registry=reg,
            project_orchestrator=_StubProjectOrch(),
            loaded_plugins=loaded_plugins,
        )

        # 1. Projects section
        res_proj = await reg.execute("self_inspect", {"section": "projects"}, ctx)
        assert res_proj.ok is True
        proj_data = json.loads(res_proj.output)["projects"]
        assert proj_data["status"] == "ready"
        assert proj_data["configured_roots"] == ["dev"]
        assert proj_data["rejected_roots"] == ["bad_proj"]
        assert proj_data["orchestrator_available"] is True
        assert proj_data["is_busy"] is True
        assert proj_data["active_run_ids"] == [int(run_row["id"])]
        assert proj_data["used_today"] >= 1
        assert proj_data["registered_projects"][0]["workspace_alias"] == f"project_{proj_row['id']}"
        assert "abs_path" not in proj_data["registered_projects"][0]
        assert proj_data["recent_runs"][0]["id"] == int(run_row["id"])

        # 2. PC awareness section
        res_pc = await reg.execute("self_inspect", {"section": "pc_awareness"}, ctx)
        assert res_pc.ok is True
        pc_data = json.loads(res_pc.output)["pc_awareness"]
        assert pc_data["status"] == "ready"
        assert pc_data["configured_pc_roots"] == ["notes"]
        assert pc_data["rejected_pc_roots"] == ["bad_unc"]
        assert pc_data["app_usage_tracker_loaded"] is True

        # 3. Tools & plugins enrichments
        res_tools = await reg.execute("self_inspect", {"section": "tools"}, ctx)
        tools_data = json.loads(res_tools.output)["tools"]
        assert "projects" in tools_data["by_source"]
        assert "pc_awareness" in tools_data["by_source"]
        assert "custom_ext" in tools_data["by_source"]
        assert any(p["name"] == "pytest" for p in tools_data["dev_check_presets"])
        assert "plan" in tools_data["dynamic_tier_notes"]["project_run_task"]

        res_plugins = await reg.execute("self_inspect", {"section": "plugins"}, ctx)
        plugins_data = json.loads(res_plugins.output)["plugins"]
        assert plugins_data["descriptions"]["sense.win32_window"] == "Window hook"
        assert plugins_data["descriptions"]["rule.app_usage_tracker"] == "Title-free usage rollup"

        # 4. Capabilities section + full section="all" hygiene
        res_caps = await reg.execute("self_inspect", {"section": "capabilities"}, ctx)
        assert res_caps.ok is True
        caps_data = json.loads(res_caps.output)["capabilities"]
        assert caps_data["subsystems"]["projects_agy"]["status"] == "ready"
        assert caps_data["subsystems"]["pc_awareness"]["status"] == "ready"
        assert "custom_ext" in caps_data["tool_groups"]
        assert "/projects" in caps_data["chat_shortcuts"]
        assert "honesty_contract" in caps_data

        res_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert res_all.ok is True
        all_data = json.loads(res_all.output)
        for sec in ("capabilities", "projects", "pc_awareness", "tools", "plugins"):
            assert sec in all_data
        for forbidden in (
            "private_pc_root",
            "private_projects_root",
            "private_share",
            "private_proj_bad",
            "System32",
            ".env",
        ):
            assert forbidden not in res_all.output
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 4. Phase E4: Affective Self-Model Digest, self_inspect(section='affect') & Introspection
# ---------------------------------------------------------------------------


async def test_e4_affective_self_digest_self_inspect_affect_and_introspection_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import httpx
    from core.bus import Event, EventBus, Priority
    from core.dialogue import DialogueEngine
    from core.gate import InterruptionGate
    from core.loader import PluginContext
    from core.self_model import build_affective_self_digest
    from core.tools.builtins import _VALID_SELF_INSPECT_SECTIONS
    from plugins.rules.brain_chat import BrainChatRule, is_affective_introspection_intent

    assert "affect" in _VALID_SELF_INSPECT_SECTIONS

    # 1. Intent detector precision & recall
    for positive in (
        "How have you been feeling lately?",
        "Did I annoy you yesterday?",
        "Are you mad at me?",
        "Why were you so clipped just now?",
        "How has living on my desktop felt this month?",
        "Are you acting out a mood variable right now?",
    ):
        assert is_affective_introspection_intent(positive) is True, positive

    for negative in (
        "Write a Python regex for ISO-8601 dates",
        "Fix line 42 in core/affect.py",
        "Run pytest on tests/test_self_model.py",
        "Check git status",
    ):
        assert is_affective_introspection_intent(negative) is False, negative

    mem = MemoryStore(db_path=tmp_path / "e4_self_affect.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    state = CompanionState()
    state.affect_engine.add_autobiographical_belief(
        "Late-night silence during a build usually means deep focus, not irritation with me.",
        provenance="assistant_inferred",
    )
    mem.upsert_episodic_diary(
        diary_date="2026-12-12",
        entry_text="I stayed steady while we untangled that async bug and felt relieved when the tests turned green.",
        highlights=["Async bug solved"],
        valence=0.58,
        arousal=0.44,
        unresolved_tension=0.12,
        self_belief_delta=["Late-night silence during a build usually means deep focus, not irritation with me."],
    )
    mem.create_open_loop(
        topic="Yesterday's abrupt close",
        context_summary="Laptop shut mid-sentence",
        source_type="affective_residue",
        source_trust="assistant_inferred",
        priority=6,
        unresolved_tension=0.55,
        subvocal_seed="Check in lightly without assuming the worst.",
    )

    reg = _full_registry({})
    ctx = ToolContext(state=state, memory=mem, registry=reg)

    try:
        # 2. Direct digest & self_inspect(section="affect") + section="all"
        digest = build_affective_self_digest(state=state, memory=mem)
        assert len(digest["autobiographical_beliefs"]) == 1
        assert len(digest["recent_diary"]) == 1
        assert digest["recent_diary"][0]["diary_date"] == "2026-12-12"
        assert len(digest["active_open_loops"]) == 1
        assert "affect_summary" in digest["relational_baseline"]

        res_aff = await reg.execute("self_inspect", {"section": "affect"}, ctx)
        assert res_aff.ok is True
        aff_payload = json.loads(res_aff.output)
        assert aff_payload["section"] == "affect"
        assert aff_payload["affect"]["autobiographical_beliefs"] == digest["autobiographical_beliefs"]
        assert aff_payload["affect"]["recent_diary"][0]["entry_text"].startswith("I stayed steady")
        assert ".env" not in res_aff.output

        res_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert res_all.ok is True
        assert "affect" in json.loads(res_all.output)

        # Static capability manifest line budget preserved (8..12 lines)
        manifest_lines = [ln for ln in build_static_capability_manifest(reg, {}, []).splitlines() if ln.strip()]
        assert 8 <= len(manifest_lines) <= 12

        # 3. End-to-end BrainChatRule introspection wiring + Prefix KV-Cache Invariance
        monkeypatch.setenv("TEST_E4_INTRO_KEY", "sk-e4-intro")
        seen_requests: list[dict[str, Any]] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            seen_requests.append(body)
            reply = {
                "subvocal": "Checking my own recent notes before answering straight.",
                "mood": "chill",
                "delay_seconds": 0.4,
                "bubble": "Pretty steady—felt good getting that async bug across the line.",
                "follow_up_mode": "none",
                "memory_candidate": None,
                "actions": [],
                "lookup": None,
            }
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(reply)}}]},
                request=req,
            )

        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        state.attach(bus)
        dialogue = DialogueEngine.from_file(Path(__file__).resolve().parents[1] / "data" / "dialogue_pool.json")
        gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, config={"debounce_window_s": 0.0, "silence_floor_s": 0.0})
        await gate.start()
        brain = HybridBrain(
            {"api_key_env": "TEST_E4_INTRO_KEY", "deepseek_retry_429_attempts": 0},
            transport=httpx.MockTransport(_handler),
        )
        rule = BrainChatRule()
        import logging
        pctx = PluginContext(
            bus=bus,
            state=state,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.e4.self_model"),
            gate=gate,
            dialogue=dialogue,
            memory=mem,
            brain=brain,
            tools=reg,
        )
        await rule.start(pctx)
        unsub = bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH)
        try:
            # Turn 1: Routine non-introspective message
            await bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={"text": "Write a Python regex for dates", "provenance": "user_explicit"},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
            await bus.drain()
            if rule._active_task is not None:
                await asyncio.wait_for(rule._active_task, timeout=3.0)

            # Turn 2: Affective introspection meta-question
            await bus.publish(
                Event(
                    topic="user.quick_reply",
                    payload={"text": "How have you been feeling lately?", "provenance": "user_explicit"},
                    source="avatar_ws",
                    priority=Priority.HIGH,
                )
            )
            await bus.drain()
            if rule._active_task is not None:
                await asyncio.wait_for(rule._active_task, timeout=3.0)

            assert len(seen_requests) == 2
            sys0 = seen_requests[0]["messages"][0]["content"]
            sys1 = seen_requests[1]["messages"][0]["content"]
            # Invariant 1: messages[0] SHA-256 is 100% invariant across routine and introspective turns
            assert hashlib.sha256(sys0.encode("utf-8")).hexdigest() == hashlib.sha256(sys1.encode("utf-8")).hexdigest()
            assert "[AFFECTIVE SELF-MODEL & CONSOLIDATED JOURNAL]" not in sys1

            user_msg_routine = seen_requests[0]["messages"][-1]["content"]
            user_msg_intro = seen_requests[1]["messages"][-1]["content"]
            assert "[AFFECTIVE SELF-MODEL & CONSOLIDATED JOURNAL]" not in user_msg_routine
            assert "[AFFECTIVE SELF-MODEL & CONSOLIDATED JOURNAL]" in user_msg_intro
            assert "Late-night silence during a build usually means deep focus" in user_msg_intro
            assert "I stayed steady while we untangled that async bug" in user_msg_intro
        finally:
            unsub()
            await rule.stop()
            await gate.stop()
            state.detach()
            await brain.close()
            await bus.shutdown()
    finally:
        mem.close()
