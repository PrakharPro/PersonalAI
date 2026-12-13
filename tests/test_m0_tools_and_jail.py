from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any

import pytest

from core.memory import HashingEmbedder, MemoryStore
from core.self_model import build_static_capability_manifest
from core.state import CompanionState
from core.tools.approval import sanitize_arguments_preview
from core.tools.builtins import _VALID_SELF_INSPECT_SECTIONS, register_builtin_tools
from core.tools.dev_runner import register_dev_runner_tools
from core.tools.dev_tools import _python_search_code, _run_exec, register_dev_tools
from core.tools.mcp_client import MCPClientManager, MCPServerConfig
from core.tools.project_tools import register_project_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.rsi_tools import register_rsi_tools
from core.tools.workspace import (
    WorkspaceManager,
    WorkspaceSecurityError,
    build_sanitized_subprocess_env,
    is_reparse_or_junction,
    is_sensitive_path,
)
from core.worker import BackgroundWorker, register_worker_tools


def _build_full_registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_dev_runner_tools(reg, {})
    register_worker_tools(reg)
    register_rsi_tools(reg)
    register_project_tools(reg)
    return reg


# ---------------------------------------------------------------------------
# 1. ToolTier.SAFE_WRITE, Worker Exclusion & Session Taint Latch
# ---------------------------------------------------------------------------


def test_safe_write_tier_labels_and_worker_exclusion() -> None:
    assert ToolTier.SAFE_WRITE.value == "SAFE_WRITE"
    reg = _build_full_registry()

    expected_safe_write = (
        "memory_add",
        "memory_forget",
        "memory_supersede",
        "memory_restore",
        "contract_manage",
        "queue_job",
        "cancel_job",
        "rsi_start_upgrade",
        "rsi_reject_run",
    )
    for name in expected_safe_write:
        spec = reg.get(name)
        assert spec is not None, f"Missing tool {name}"
        assert spec.tier == ToolTier.SAFE_WRITE
        assert spec.mutating is True
        assert spec.worker_allowed is False
        assert reg.is_worker_eligible(spec) is False

    # Strictly preserved APPROVAL_REQUIRED gates
    for name in ("memory_clear_category", "rsi_merge_run", "project_create"):
        spec = reg.get(name)
        assert spec is not None
        assert spec.tier == ToolTier.APPROVAL_REQUIRED
        assert reg.is_worker_eligible(spec) is False

    # Defensive project_cancel_run: SAFE_WRITE, mutating=False, excluded from worker
    cancel_spec = reg.get("project_cancel_run")
    assert cancel_spec is not None
    assert cancel_spec.tier == ToolTier.SAFE_WRITE
    assert cancel_spec.mutating is False
    assert cancel_spec.worker_allowed is False
    assert reg.is_worker_eligible(cancel_spec) is False

    # Dynamic tier_resolver project tools: excluded from worker
    for name in ("project_run_task", "project_continue_task"):
        spec = reg.get(name)
        assert spec is not None
        assert spec.mutating is True
        assert spec.worker_allowed is False
        assert reg.is_worker_eligible(spec) is False

    # screen_peek carries untrusted_output=True
    peek_spec = reg.get("screen_peek")
    assert peek_spec is not None
    assert peek_spec.untrusted_output is True

    # Even a synthetic SAFE_WRITE tool with worker_allowed=True & mutating=False is excluded from worker
    synthetic = ToolSpec(
        name="synthetic_safe_write",
        description="Synthetic",
        parameters={"type": "object", "properties": {}},
        tier=ToolTier.SAFE_WRITE,
        handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
        mutating=False,
        worker_allowed=True,
    )
    reg.register(synthetic)
    assert reg.is_worker_eligible(synthetic) is False

    worker_tool_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
    for name in (
        *expected_safe_write,
        "synthetic_safe_write",
        "memory_clear_category",
        "rsi_merge_run",
        "screen_peek",
        "project_list_roots",
        "project_create",
        "project_run_task",
        "project_continue_task",
        "project_inspect_run",
        "project_list_runs",
        "project_cancel_run",
    ):
        assert name not in worker_tool_names


async def test_session_tainted_blocks_mutating_tools_but_allows_reads(tmp_path: Path) -> None:
    reg = _build_full_registry()
    mem = MemoryStore(db_path=tmp_path / "taint.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        tainted_ctx = ToolContext(
            memory=mem,
            registry=reg,
            trigger_source="user_chat",
            session_tainted=True,
        )

        # SAFE_WRITE mutating tool blocked on tainted turn
        res_add = await reg.execute(
            "memory_add",
            {"category": "preferences", "content": "Injected pref", "importance": 5},
            tainted_ctx,
        )
        assert res_add.ok is False
        assert res_add.denied is True
        assert "tainted_turn_mutation_blocked" in res_add.output
        assert res_add.metadata.get("reason") == "tainted_turn_mutation_blocked"
        assert mem.count_active_memories() == 0

        # APPROVAL_REQUIRED mutating tool also blocked on tainted turn even with approved=True
        res_clear = await reg.execute(
            "memory_clear_category",
            {"category": "all"},
            tainted_ctx,
            approved=True,
        )
        assert res_clear.ok is False
        assert res_clear.denied is True
        assert res_clear.metadata.get("reason") == "tainted_turn_mutation_blocked"

        # Worker scope still rejects SAFE_WRITE cleanly
        untainted_ctx = ToolContext(memory=mem, registry=reg, trigger_source="worker", session_tainted=False)
        res_worker = await reg.execute(
            "memory_add",
            {"category": "preferences", "content": "Worker pref", "importance": 5},
            untainted_ctx,
            scope="worker",
        )
        assert res_worker.ok is False
        assert res_worker.denied is True

        # Read-only non-mutating tool still works when session_tainted=True
        res_list = await reg.execute("memory_list", {}, tainted_ctx)
        assert res_list.ok is True
        assert res_list.denied is False
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 2. self_inspect Enrichments & self_model.py
# ---------------------------------------------------------------------------


async def test_self_inspect_plugins_rsi_mcp_worker_tools_and_state(tmp_path: Path) -> None:
    assert "plugins" in _VALID_SELF_INSPECT_SECTIONS
    assert "rsi" in _VALID_SELF_INSPECT_SECTIONS

    reg = _build_full_registry()
    reg.register(
        ToolSpec(
            name="mcp__browser__read_page",
            description="Read page",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="{}"),
            worker_allowed=False,
            source="mcp:browser",
            untrusted_output=True,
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
                "auto_diagnose_offpeak": True,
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
            session_tainted=True,
        )

        # Tools section distinguishes READ_ONLY, SAFE_WRITE, APPROVAL_REQUIRED, dynamic_tier_notes
        res_tools = await reg.execute("self_inspect", {"section": "tools"}, ctx)
        assert res_tools.ok is True
        tools_data = json.loads(res_tools.output)["tools"]
        assert "memory_add" in tools_data["SAFE_WRITE"]["names"]
        assert "rsi_start_upgrade" in tools_data["SAFE_WRITE"]["names"]
        assert "rsi_merge_run" in tools_data["APPROVAL_REQUIRED"]["names"]
        assert "dev_run_check" in tools_data["dynamic_tier_notes"]
        assert "SAFE_WRITE" in tools_data["dynamic_tier_notes"]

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
        assert "sense.broken: failed to load" in p_data["load_errors"]

        # RSI section
        res_rsi = await reg.execute("self_inspect", {"section": "rsi"}, ctx)
        assert res_rsi.ok is True
        rsi_data = json.loads(res_rsi.output)["rsi"]
        assert rsi_data["enabled"] is True
        assert rsi_data["auto_diagnose_offpeak"] is True
        assert rsi_data["caps"]["max_rsi_runs_per_day"] == 2
        assert len(rsi_data["recent_runs"]) == 1
        assert rsi_data["recent_runs"][0]["slug"] == "fix-test"

        # Enriched MCP, Worker, State in section="all"
        res_all = await reg.execute("self_inspect", {"section": "all"}, ctx)
        assert res_all.ok is True
        all_data = json.loads(res_all.output)
        assert all_data["state"]["session_tainted"] is True
        assert all_data["state"]["mood"] == "copilot"
        assert all_data["state"]["active_props"] == ["notebook"]
        assert all_data["mcp"]["total_cached_tools"] == 1
        assert all_data["mcp"]["servers"][0]["read_only_tool_count"] == 1
        assert all_data["worker"]["max_worker_jobs_per_day"] == 9
        assert "memory_add" not in all_data["worker"]["eligible_tool_names"]
        assert "secret_arg" not in res_all.output
        assert "super_secret" not in res_all.output

        # self_model capability manifest reflects SAFE_WRITE cleanly
        manifest = build_static_capability_manifest(reg, global_cfg, loaded_plugins)
        assert "safe-write" in manifest
        assert "read-only" in manifest
        assert "approval-required" in manifest
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# 3. Path Jail Hardening (UNC, Device Namespace, ADS, Junctions, TOCTOU, Secrets)
# ---------------------------------------------------------------------------


def test_path_jail_blocks_unc_device_ads_toctou_and_expanded_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
    (ws_root / "src").mkdir()
    (ws_root / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")

    mgr = WorkspaceManager({"demo": str(ws_root)}, default_workspace="demo")

    # UNC, Win32 device namespace, ADS, NUL, traversal
    blocked_inputs = [
        "src\x00.py",
        "\\\\server\\share\\file.txt",
        "//server/share/file.txt",
        "\\\\?\\C:\\Windows\\System32\\cmd.exe",
        "\\\\.\\PhysicalDrive0",
        "//?/C:/Windows/win.ini",
        "src/main.py:Zone.Identifier",
        "notes.txt:secret:$DATA",
        ":stream",
        "C:\\Windows\\win.ini",
        "../outside/secret.txt",
        "src/../../outside/secret.txt",
    ]
    for bad in blocked_inputs:
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", bad, must_exist=False)

    # Expanded _SENSITIVE_NAME_PATTERNS & .git/config
    secret_rel_paths = [
        "certs/client.pfx",
        "certs/bundle.p12",
        "certs/trust.jks",
        "certs/app.keystore",
        "vault/passwords.kdbx",
        "vpn/office.ovpn",
        "keys/deploy.ppk",
        "keys/master.age",
        ".git/config",
        ".git-credentials",
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".dockercfg",
        "k8s/kubeconfig.yaml",
        "infra/terraform.tfstate",
        "config/appsettings.Production.json",
        "gcp/my_service_account.json",
        "ssh/my_private_key.pem",
        "ssh/id_dsa",
        "ssh/id_ecdsa.pub",
        "auth/google_oauth_client.json",
    ]
    for rel in secret_rel_paths:
        assert is_sensitive_path(rel) is True, f"Expected sensitive: {rel}"
        target = ws_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("sensitive", encoding="utf-8")
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", rel, must_exist=True)

    # Real Windows NTFS junction if available, plus simulated FILE_ATTRIBUTE_REPARSE_POINT
    junc_dir = ws_root / "junc_out"
    junction_created = False
    if sys.platform == "win32":
        try:
            import _winapi

            _winapi.CreateJunction(str(outside), str(junc_dir))
            junction_created = True
        except Exception:
            junction_created = False

    if junction_created:
        assert is_reparse_or_junction(junc_dir) is True
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", "junc_out/secret.txt", must_exist=False)
        hits = _python_search_code(ws_root, "TOP_SECRET", glob_pat=None, max_hits=10)
        assert hits == []

    # Simulated FILE_ATTRIBUTE_REPARSE_POINT (0x0400) escaping root
    sim_dir = ws_root / "sim_reparse"
    sim_dir.mkdir()
    (sim_dir / "leak.txt").write_text("TOP_SECRET", encoding="utf-8")

    orig_lstat = os.lstat
    orig_resolve = Path.resolve

    class _FakeStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = base.st_mode
            self.st_ino = base.st_ino
            self.st_dev = base.st_dev
            self.st_file_attributes = int(getattr(base, "st_file_attributes", 0)) | 0x0400

    def _fake_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        res = orig_lstat(path, *args, **kwargs)
        if Path(path).name == "sim_reparse":
            return _FakeStat(res)  # type: ignore[return-value]
        return res

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "sim_reparse":
            return outside
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    with pytest.raises(WorkspaceSecurityError):
        mgr.resolve_safe_path("demo", "sim_reparse/leak.txt", must_exist=False)
    assert _python_search_code(ws_root, "TOP_SECRET", glob_pat=None, max_hits=10) == []


def test_path_jail_toctou_swap_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "ws_toctou"
    ws_root.mkdir()
    target = ws_root / "note.txt"
    target.write_text("hello\n", encoding="utf-8")
    mgr = WorkspaceManager({"demo": str(ws_root)}, default_workspace="demo")

    orig_fstat = os.fstat

    class _SwappedStat:
        def __init__(self, base: os.stat_result) -> None:
            self._base = base
            self.st_dev = base.st_dev
            self.st_ino = base.st_ino + 99999

        def __getattr__(self, name: str) -> Any:
            return getattr(self._base, name)

    def _fake_fstat(fd: int) -> Any:
        return _SwappedStat(orig_fstat(fd))

    monkeypatch.setattr(os, "fstat", _fake_fstat)
    with pytest.raises(WorkspaceSecurityError, match="TOCTOU"):
        mgr.resolve_safe_path("demo", "note.txt", must_exist=True)


# ---------------------------------------------------------------------------
# 4. Env Scrubbing & Secret Preview Redaction
# ---------------------------------------------------------------------------


def test_build_sanitized_subprocess_env_and_approval_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-live-1234567890")
    monkeypatch.setenv("DESKTOP_FRIEND_WEBHOOK_TOKEN", "wh-tok-999")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_abcdefgh123456")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-xyz")
    monkeypatch.setenv("DB_PASSWORD", "hunter2")
    monkeypatch.setenv("API_CREDENTIAL_BLOB", "cred-1")
    monkeypatch.setenv("OAUTH_CLIENT", "oauth-val")
    monkeypatch.setenv("SESSION_COOKIE", "cookie-val")
    monkeypatch.setenv("USER_SESSION_ID", "sess-val")
    monkeypatch.setenv("DF_TEST_SAFE_FLAG", "visible_ok")

    env = build_sanitized_subprocess_env({"EXTRA_SAFE": "1"})
    for forbidden in (
        "DEEPSEEK_API_KEY",
        "DESKTOP_FRIEND_WEBHOOK_TOKEN",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "DB_PASSWORD",
        "API_CREDENTIAL_BLOB",
        "OAUTH_CLIENT",
        "SESSION_COOKIE",
        "USER_SESSION_ID",
    ):
        assert forbidden not in env
    assert env["DF_TEST_SAFE_FLAG"] == "visible_ok"
    assert env["EXTRA_SAFE"] == "1"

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
    assert "gho_1234567890abcdef" not in preview
    assert "AIzaSyD1234567890abcdef" not in preview
    assert "sk-1234567890abcdef" not in preview
    assert "[redacted]" in preview


async def test_dev_tools_and_dev_runner_scrub_subprocess_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-live-must-not-leak-999")
    monkeypatch.setenv("DESKTOP_FRIEND_WEBHOOK_TOKEN", "wh-secret-must-not-leak-999")

    repo = tmp_path / "env_repo"
    repo.mkdir()
    (repo / "check_env.py").write_text("print('syntax_ok')\n", encoding="utf-8")

    # dev_tools._run_exec
    rc, out, _err, timed_out = await _run_exec(
        [
            sys.executable,
            "-c",
            "import os; print('KEY=' + os.environ.get('DEEPSEEK_API_KEY', 'MISSING')); "
            "print('TOK=' + os.environ.get('DESKTOP_FRIEND_WEBHOOK_TOKEN', 'MISSING'))",
        ],
        cwd=repo,
    )
    assert timed_out is False
    assert rc == 0
    assert "KEY=MISSING" in out
    assert "TOK=MISSING" in out

    # dev_runner dev_run_check
    mgr = WorkspaceManager({"env_repo": str(repo)}, default_workspace="env_repo")
    reg = ToolRegistry()
    register_dev_runner_tools(
        reg,
        {
            "agent": {
                "dev_checks": {
                    "env_probe": {
                        "command": [
                            sys.executable,
                            "-c",
                            "import os; print('DS=' + os.environ.get('DEEPSEEK_API_KEY', 'MISSING')); "
                            "print('WH=' + os.environ.get('DESKTOP_FRIEND_WEBHOOK_TOKEN', 'MISSING'))",
                        ],
                        "supports_target": False,
                        "read_only": True,
                        "auto_approve": True,
                    }
                }
            }
        },
    )
    res = await reg.execute("dev_run_check", {"workspace": "env_repo", "preset": "env_probe"}, ToolContext(workspace_manager=mgr))
    assert res.ok is True
    data = json.loads(res.output)
    assert "DS=MISSING" in data["stdout_tail"]
    assert "WH=MISSING" in data["stdout_tail"]
