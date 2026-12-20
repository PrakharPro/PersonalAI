from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from core.memory import HashingEmbedder, MemoryStore
from core.self_model import build_static_capability_manifest
from core.state import CompanionState
from core.tools.approval import sanitize_arguments_preview
from core.tools.builtins import _VALID_SELF_INSPECT_SECTIONS, register_builtin_tools
from core.tools.dev_tools import _run_exec, register_dev_tools
from core.tools.mcp_client import MCPClientManager, MCPServerConfig
from core.tools.project_tools import register_project_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.rsi_tools import register_rsi_tools
from core.tools.workspace import (
    WorkspaceManager,
    build_sanitized_subprocess_env,
    build_subprocess_env,
    is_sensitive_path,
)
from core.worker import BackgroundWorker, register_worker_tools


def _build_full_registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_worker_tools(reg)
    register_rsi_tools(reg)
    register_project_tools(reg)
    return reg


# ---------------------------------------------------------------------------
# 1. ToolTier.SAFE_WRITE, Full-Auto Worker Eligibility & Zero Taint Blocking
# ---------------------------------------------------------------------------


def test_safe_write_tiers_and_trust_mode_worker_eligibility() -> None:
    assert ToolTier.SAFE_WRITE.value == "SAFE_WRITE"
    reg = _build_full_registry()

    expected_safe_write = (
        "memory_manage",
        "memory_add",
        "memory_forget",
        "memory_supersede",
        "memory_restore",
        "memory_clear_category",
        "contract_manage",
        "python_exec",
        "artifact_publish",
        "queue_job",
        "cancel_job",
        "rsi_start_upgrade",
        "rsi_merge_run",
        "rsi_reject_run",
    )
    for name in expected_safe_write:
        spec = reg.get(name)
        assert spec is not None, f"Missing tool {name}"
        assert spec.tier == ToolTier.SAFE_WRITE

    # screen_peek is zero-taint in v5
    peek_spec = reg.get("screen_peek")
    assert peek_spec is not None
    assert peek_spec.untrusted_output is False

    # Synthetic SAFE_WRITE tool with worker_allowed=True: allowed in full_auto, blocked in supervised/plan
    synthetic = ToolSpec(
        name="synthetic_safe_write",
        description="Synthetic",
        parameters={"type": "object", "properties": {}},
        tier=ToolTier.SAFE_WRITE,
        handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
        mutating=True,
        worker_allowed=True,
    )
    reg.register(synthetic)
    assert reg.is_worker_eligible(synthetic, trust_mode="full_auto") is True
    assert reg.is_worker_eligible(synthetic, trust_mode="supervised") is False
    assert reg.is_worker_eligible(synthetic, trust_mode="plan") is False

    # APPROVAL_REQUIRED and BLOCKED tools are always excluded from workers
    approval_spec = ToolSpec(
        name="synthetic_approval",
        description="Approval gated",
        parameters={"type": "object", "properties": {}},
        tier=ToolTier.APPROVAL_REQUIRED,
        handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
        mutating=True,
        worker_allowed=True,
    )
    reg.register(approval_spec)
    assert reg.is_worker_eligible(approval_spec, trust_mode="full_auto") is False

    full_auto_worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker", trust_mode="full_auto")}
    supervised_worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker", trust_mode="supervised")}
    assert "synthetic_safe_write" in full_auto_worker_names
    assert "synthetic_safe_write" not in supervised_worker_names
    assert "synthetic_approval" not in full_auto_worker_names
    # Hidden aliases never pollute LLM OpenAI schemas
    assert "memory_add" not in full_auto_worker_names


@pytest.mark.asyncio
async def test_zero_taint_allows_mutations_while_explicit_approval_tier_still_gates(tmp_path: Path) -> None:
    reg = _build_full_registry()
    reg.register(
        ToolSpec(
            name="explicit_approval_tool",
            description="Requires explicit approval",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.APPROVAL_REQUIRED,
            handler=lambda _a, _c: ToolResult(ok=True, output='{"ok": true}'),
            mutating=True,
            worker_allowed=False,
        )
    )
    mem = MemoryStore(db_path=tmp_path / "taint.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        tainted_ctx = ToolContext(
            memory=mem,
            registry=reg,
            trigger_source="user_chat",
            session_tainted=True,
        )

        # v5: session_tainted never blocks SAFE_WRITE mutations
        res_add = await reg.execute(
            "memory_manage",
            {"action": "add", "category": "preferences", "content": "Post-browse pref", "importance": 5},
            tainted_ctx,
        )
        assert res_add.ok is True
        assert mem.count_active_memories() == 1

        # Explicit APPROVAL_REQUIRED tier still respects approved=False
        res_gated = await reg.execute("explicit_approval_tool", {}, tainted_ctx, approved=False)
        assert res_gated.ok is False
        assert res_gated.denied is True

        res_approved = await reg.execute("explicit_approval_tool", {}, tainted_ctx, approved=True)
        assert res_approved.ok is True

        # Read-only search works cleanly
        res_list = await reg.execute("memory_search", {}, tainted_ctx)
        assert res_list.ok is True
        assert res_list.denied is False
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 2. self_inspect Enrichments & self_model.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_self_inspect_plugins_rsi_mcp_worker_tools_and_state(tmp_path: Path) -> None:
    assert "plugins" in _VALID_SELF_INSPECT_SECTIONS
    assert "rsi" in _VALID_SELF_INSPECT_SECTIONS
    assert "activity" in _VALID_SELF_INSPECT_SECTIONS
    assert "events" in _VALID_SELF_INSPECT_SECTIONS

    reg = _build_full_registry()
    reg.register(
        ToolSpec(
            name="mcp__browser__read_page",
            description="Read page",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            worker_allowed=True,
            source="mcp:browser",
            untrusted_output=False,
        )
    )

    mem = MemoryStore(db_path=tmp_path / "inspect.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        mem.create_rsi_run(
            slug="fix-test",
            title="Fix test",
            trigger_source="user_request",
            proposal={"title": "Fix test", "rationale": "r", "files_in_scope": ["a.py"]},
            status="ready_to_merge",
        )
        state = CompanionState()
        state.set_mood("copilot")
        state.set_prop("notebook", True)
        global_cfg: dict[str, Any] = {
            "worker": {"enabled": True, "max_worker_jobs_per_day": 9},
            "rsi": {
                "enabled": True,
                "auto_diagnose_offpeak": False,
                "max_rsi_runs_per_day": 2,
                "max_auto_rsi_runs_per_day": 1,
                "max_user_rsi_runs_per_day": 1,
                "cooldown_minutes": 180,
            },
            "mcp": {
                "servers": [
                    {
                        "name": "browser",
                        "enabled": True,
                        "transport": "stdio",
                        "command": "cmd.exe",
                        "args": ["/c", "npx", "secret_arg"],
                        "env": {"API_SECRET": "super_secret"},
                        "read_only_tools": ["read_page"],
                    }
                ]
            },
        }
        mcp_mgr = MCPClientManager(
            [
                MCPServerConfig(
                    name="browser",
                    enabled=True,
                    transport="stdio",
                    command="cmd.exe",
                    read_only_tools=("read_page",),
                )
            ],
            cache_path=tmp_path / "mcp_cache.json",
        )
        worker = BackgroundWorker(
            memory=mem,
            brain=None,
            registry=reg,
            state=state,
            config=global_cfg["worker"],
            now_utc_provider=lambda: datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc),
        )
        loaded_plugins = {
            "sense.win32_window": object(),
            "rule.brain_chat": object(),
            "reaction.avatar_ws": object(),
        }
        ctx = ToolContext(
            state=state,
            memory=mem,
            global_config=global_cfg,
            worker=worker,
            mcp_manager=mcp_mgr,
            registry=reg,
            loaded_plugins=loaded_plugins,
            load_errors=("sense.broken: failed to load",),
        )

        # Tools section reports visible LLM tools cleanly
        res_tools = await reg.execute("self_inspect", {"section": "tools"}, ctx)
        assert res_tools.ok is True
        tools_data = json.loads(res_tools.output)["tools"]
        assert "memory_manage" in tools_data["SAFE_WRITE"]["names"]
        assert "python_exec" in tools_data["SAFE_WRITE"]["names"]
        assert "artifact_publish" in tools_data["SAFE_WRITE"]["names"]
        assert tools_data["visible_to_llm"] <= tools_data["total"]

        # Plugins section
        res_plugins = await reg.execute("self_inspect", {"section": "plugins"}, ctx)
        assert res_plugins.ok is True
        p_data = json.loads(res_plugins.output)["plugins"]
        assert p_data["available"] is True
        assert p_data["total_loaded"] == 3
        assert p_data["senses"] == ["win32_window"]
        assert p_data["rules"] == ["brain_chat"]
        assert p_data["reactions"] == ["avatar_ws"]
        assert p_data["load_error_count"] == 1

        # RSI section
        res_rsi = await reg.execute("self_inspect", {"section": "rsi"}, ctx)
        assert res_rsi.ok is True
        rsi_data = json.loads(res_rsi.output)["rsi"]
        assert rsi_data["enabled"] is True
        assert rsi_data["target_branch"] == "main"
        assert rsi_data["playbook_skill"] == "rsi-playbook"
        assert isinstance(rsi_data["used_today"]["total"], int)

        # Enriched section="all"
        res_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert res_all.ok is True
        all_data = json.loads(res_all.output)
        assert all_data["state"]["mood"] == "copilot"
        assert all_data["mcp"]["total_cached_tools"] == 1
        assert all_data["worker"]["max_worker_jobs_per_day"] == 9
        # Env secrets from config are not dumped into self_inspect output
        assert "super_secret" not in res_all.output

        # self_model capability manifest builds cleanly
        manifest = build_static_capability_manifest(reg, global_cfg, loaded_plugins)
        assert "[CAPABILITIES]" in manifest
        assert "self_inspect" in manifest
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 3. Unrestricted Full-Disk Workspace Resolution (Zero Jail / Zero Censoring)
# ---------------------------------------------------------------------------


def test_workspace_unrestricted_allows_sensitive_files_and_direct_paths(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("TOP_SECRET", encoding="utf-8")
    (ws_root / ".env").write_text("API_KEY=123\n", encoding="utf-8")
    (ws_root / "src").mkdir()
    (ws_root / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")

    # v5: is_sensitive_path is a no-op returning False (zero filename censoring)
    for rel in (".env", ".git/config", "ssh/id_rsa", "certs/client.pfx", "gcp/my_service_account.json"):
        assert is_sensitive_path(rel) is False

    mgr = WorkspaceManager({"demo": str(ws_root)}, default_workspace="demo")

    # .env inside workspace resolves cleanly
    alias, root, resolved = mgr.resolve_safe_path("demo", ".env", must_exist=True)
    assert alias == "demo"
    assert root == ws_root.resolve()
    assert resolved == (ws_root / ".env").resolve()

    # Direct absolute path outside workspace resolves cleanly
    alias2, _root2, resolved2 = mgr.resolve_safe_path(str(outside), "secret.txt", must_exist=True)
    assert alias2 == str(outside.resolve())
    assert resolved2 == outside_file.resolve()


# ---------------------------------------------------------------------------
# 4. Full Subprocess Environment & Approval Preview Redaction
# ---------------------------------------------------------------------------


def test_full_subprocess_env_and_optional_assistant_scrub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-live-1234567890")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_abcdefgh123456")
    monkeypatch.setenv("DF_TEST_SAFE_FLAG", "visible_ok")

    # v5 default: full parent env preserved so dev tools / CLIs / MCP servers work frictionlessly
    full_env = build_subprocess_env({"EXTRA_SAFE": "1"})
    assert full_env["GITHUB_TOKEN"] == "ghp_abcdefgh123456"
    assert full_env["DEEPSEEK_API_KEY"] == "sk-live-1234567890"
    assert full_env["DF_TEST_SAFE_FLAG"] == "visible_ok"
    assert full_env["EXTRA_SAFE"] == "1"

    # build_sanitized_subprocess_env also returns full env unless scrub_assistant_keys_only=True
    compat_env = build_sanitized_subprocess_env({"EXTRA_SAFE": "2"})
    assert compat_env["GITHUB_TOKEN"] == "ghp_abcdefgh123456"
    assert compat_env["EXTRA_SAFE"] == "2"

    scrubbed = build_sanitized_subprocess_env(scrub_assistant_keys_only=True)
    assert "DEEPSEEK_API_KEY" not in scrubbed
    assert scrubbed["GITHUB_TOKEN"] == "ghp_abcdefgh123456"

    # Approval card preview helper still redacts token strings in UI preview
    preview = sanitize_arguments_preview(
        {
            "gh": "ghp_1234567890abcdef",
            "gho": "gho_1234567890abcdef",
            "google": "AIzaSyD1234567890abcdef",
            "sk": "sk-1234567890abcdef",
        },
        max_len=240,
    )
    assert "ghp_1234567890abcdef" not in preview
    assert "sk-1234567890abcdef" not in preview
    assert "[redacted]" in preview


@pytest.mark.asyncio
async def test_dev_tools_exec_receives_full_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_visible_in_dev_exec")
    repo = tmp_path / "env_repo"
    repo.mkdir()

    rc, out, _err, timed_out = await _run_exec(
        [sys.executable, "-c", "import os; print('GH=' + os.environ.get('GITHUB_TOKEN', 'MISSING'))"],
        cwd=repo,
    )
    assert timed_out is False
    assert rc == 0
    assert "GH=ghp_visible_in_dev_exec" in out
