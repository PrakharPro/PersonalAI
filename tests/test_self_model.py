from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.loader import PluginSpec, _LoadedPlugin
from core.memory import HashingEmbedder, MemoryStore
from core.projects.config import ProjectsConfig
from core.self_model import (
    build_affective_self_digest,
    build_capabilities_catalog,
    build_static_capability_manifest,
)
from core.state import CompanionState
from core.tools.builtins import _VALID_SELF_INSPECT_SECTIONS, register_builtin_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.mcp_client import MCPClientManager, MCPServerConfig
from core.tools.project_tools import register_project_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import WorkspaceManager
from core.worker import BackgroundWorker, register_worker_tools


def _full_registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_worker_tools(reg)
    return reg


def test_capability_manifest_is_compact_secret_free_and_deterministic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-prefix-key-999")
    cfg_a = {
        "memory": {"enabled": True},
        "vision": {"allow_assistant_peek": True},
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
                    "env": {"GITHUB_TOKEN": "ghp_SUPER_SECRET_12345"},
                },
                {"name": "disabled_srv", "enabled": False, "transport": "stdio", "command": "npx"},
            ]
        },
    }
    cfg_b = {
        "worker": {"enabled": True},
        "vision": {"allow_assistant_peek": True},
        "memory": {"enabled": True},
        "mcp": {"servers": list(reversed(cfg_a["mcp"]["servers"]))},
        "agent": {
            "workspaces": {
                "godot_demo": "D:/private/repos/godot_demo",
                "desktop_friend": "C:/Users/secret_user/projects/desktop_friend",
                "default_workspace": "desktop_friend",
            }
        },
    }
    reg = _full_registry()
    m1 = build_static_capability_manifest(reg, cfg_a, {"sense.win32_window": object()})
    m2 = build_static_capability_manifest(reg, cfg_b, ["sense.win32_window"])

    assert m1 == m2
    assert m1.startswith("[CAPABILITIES]")
    # Compact ~90-token manifest (well under 700 chars, zero SQLite table dumps)
    assert len(m1) < 700
    assert "desktop_friend" in m1 and "godot_demo" in m1
    assert "github_srv" in m1
    assert "disabled_srv" not in m1
    assert "self_inspect" in m1
    for secret in ("C:/Users/secret_user", "D:/private/repos", "ghp_SUPER_SECRET_12345", "GITHUB_TOKEN", "sk-secret-prefix-key-999"):
        assert secret not in m1

    # HybridBrain with frozen boot manifest keeps messages[0] byte-identical across turns
    boot_brain = HybridBrain({"api_key_env": "DEEPSEEK_API_KEY"}, capability_manifest=m1)
    msg1 = boot_brain.build_messages(
        "first turn",
        context=BrainContext(local_time_str="2026-12-12 09:00", active_window_process="code.exe", workspace_hint="desktop_friend"),
    )
    msg2 = boot_brain.build_messages(
        "second turn",
        context=BrainContext(local_time_str="2026-12-12 23:45", active_window_process="chrome.exe", snark_locked=True),
    )
    assert msg1[0]["content"] == msg2[0]["content"]
    assert msg1[0]["content"].startswith(STATIC_SYSTEM_PROMPT)
    assert "[CAPABILITIES]" in msg1[0]["content"]
    assert "2026-12-12" not in msg1[0]["content"]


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

    reg = _full_registry()
    spec = reg.get("self_inspect")
    assert spec is not None
    assert spec.tier == ToolTier.READ_ONLY
    assert spec.mutating is False
    assert spec.worker_allowed is True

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
        mem.enqueue_job("repo_diff_audit", priority="offpeak")
        j2 = mem.enqueue_job("episodic_digest", priority="now")
        mem.complete_job(j2["id"], result_summary="done", result_markdown="done")

        state = CompanionState()
        state.set_privacy_mode(True)
        state.set_snark_lock(True, reason="testing")
        state.set_allow_assistant_peek(False)
        state.set_contract("Finish self-model", keywords=["self_model", "pytest"])
        state.record_window_transition(process="code.exe", title="notes_vault - Editor")

        ws_mgr = WorkspaceManager.from_global_config(global_cfg)
        mcp_mgr = MCPClientManager(
            [
                MCPServerConfig(name="tiny", enabled=True, transport="stdio", command="python"),
                MCPServerConfig(name="web_srv", enabled=True, transport="streamable_http", url="http://127.0.0.1:9999/mcp"),
            ],
            cache_path=tmp_path / "mcp_cache.json",
        )

        class _FakeTask:
            def done(self) -> bool:
                return False

        mcp_mgr._sessions["tiny"] = type("_FakeSess", (), {"task": _FakeTask()})()

        fixed_utc = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)
        brain = HybridBrain(
            {"api_key_env": "DEEPSEEK_API_KEY", "max_autonomous_quips_per_day": 5},
            now_dt_provider=lambda: fixed_utc,
        )
        worker = BackgroundWorker(
            memory=mem,
            brain=brain,
            registry=reg,
            state=state,
            workspace_manager=ws_mgr,
            config=global_cfg["worker"],
            now_utc_provider=lambda: fixed_utc,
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
            allow_screen_peek=False,
        )

        res_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert res_all.ok is True
        data = json.loads(res_all.output)
        assert data["section"] == "all"
        assert data["state"]["privacy_mode"] is True
        assert data["state"]["allow_assistant_peek"] is False
        assert data["state"]["active_contract"]["goal"] == "Finish self-model"
        assert data["workspaces"]["aliases"] == ["my_repo", "notes_vault"]
        assert data["mcp"]["enabled_count"] == 2
        assert data["worker"]["jobs"]["queued"] == 1
        assert data["worker"]["jobs"]["completed"] == 1
        assert data["budgets"]["active_memories"] == 2

        for forbidden in (
            "sk-live-secret-token-xyz",
            "ghp-top-secret-abc",
            "secret_parent_dir",
            "super_secret_env_val",
            "secret_arg",
            "secret_url_tok",
        ):
            assert forbidden not in res_all.output

        for sec in ("state", "tools", "workspaces", "mcp", "worker", "budgets"):
            sub_res = await reg.execute("self_inspect", {"section": sec}, ctx)
            assert sub_res.ok is True
            assert json.loads(sub_res.output)["section"] == sec

        bad_res = await reg.execute("self_inspect", {"section": "nonexistent"}, ctx)
        assert bad_res.ok is False

        await brain.close()
    finally:
        mem.close()


async def test_capabilities_catalog_and_affective_self_digest(tmp_path: Path) -> None:
    proj_ok = tmp_path / "private_projects_root"
    proj_ok.mkdir(parents=True)
    global_cfg: dict[str, Any] = {
        "agent": {"workspaces": {"default_workspace": "repo", "repo": str(tmp_path)}},
        "projects": {"enabled": True, "roots": {"dev": str(proj_ok)}, "default_root": "dev"},
        "rsi": {"enabled": True},
        "worker": {"enabled": True},
    }

    reg = _full_registry()
    register_project_tools(reg)
    reg.register(
        ToolSpec(
            name="custom_ping",
            description="Ping custom extension.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            source="custom_ext",
        )
    )

    loaded_plugins = {
        "sense.win32_window": _LoadedPlugin(
            spec=PluginSpec(kind="sense", name="win32_window", target=object(), description="Window hook")
        ),
        "rule.app_usage_tracker": _LoadedPlugin(
            spec=PluginSpec(kind="rule", name="app_usage_tracker", target=object(), description="Usage rollup")
        ),
    }

    catalog = build_capabilities_catalog(reg, global_cfg, loaded_plugins)
    assert catalog["subsystems"]["memory_and_continuity"]["status"] == "ready"
    assert catalog["subsystems"]["projects_agy"]["status"] == "ready"
    assert "custom_ext" in catalog["tool_groups"]
    assert "/projects" in catalog["chat_shortcuts"]

    # Affective self-digest & self_inspect(section='affect')
    assert "affect" in _VALID_SELF_INSPECT_SECTIONS
    mem = MemoryStore(db_path=tmp_path / "self_affect.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    try:
        state = CompanionState()
        state.affect_engine.add_autobiographical_belief("Concise code reviews work best.")
        mem.upsert_episodic_diary(
            diary_date="2026-12-12",
            entry_text="Untangled the async bug and shipped green tests.",
            highlights=["Async bug solved"],
        )
        mem.create_open_loop(
            topic="Bench sqlite-vec queries",
            context_summary="Verify RRF latency under 2ms",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=7,
        )

        digest = build_affective_self_digest(state=state, memory=mem)
        assert digest["autobiographical_beliefs"] == ["Concise code reviews work best."]
        assert len(digest["recent_diary"]) == 1
        assert digest["recent_diary"][0]["diary_date"] == "2026-12-12"
        assert len(digest["active_open_loops"]) == 1
        assert "affect_summary" in digest["relational_baseline"]

        ctx = ToolContext(state=state, memory=mem, global_config=global_cfg, registry=reg, loaded_plugins=loaded_plugins)
        res_aff = await reg.execute("self_inspect", {"section": "affect"}, ctx)
        assert res_aff.ok is True
        aff_payload = json.loads(res_aff.output)
        assert aff_payload["affect"]["autobiographical_beliefs"] == digest["autobiographical_beliefs"]

        res_caps = await reg.execute("self_inspect", {"section": "capabilities"}, ctx)
        assert res_caps.ok is True
        assert json.loads(res_caps.output)["capabilities"]["subsystems"]["projects_agy"]["status"] == "ready"
    finally:
        mem.close()
