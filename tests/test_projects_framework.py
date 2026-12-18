from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any

import httpx
import pytest
import sqlite_vec

from core.brain import BrainContext, HybridBrain
from core.bus import Event, EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.projects.agy_policy import (
    build_agy_session_policy,
    probe_agy_version,
    resolve_project_agy_prefix,
    scan_soft_denials,
    write_session_settings,
)
from core.projects.config import ProjectPolicyConfig, ProjectsConfig
from core.projects.jail import ProjectJail, ProjectJailError, validate_project_root
from core.projects.orchestrator import ProjectOrchestrator
from core.projects.proc_guard import ProcessTreeGuard
from core.projects.snapshot import capture_project_snapshot, diff_project_snapshots
from core.rsi.agy_session import (
    _FORBIDDEN_FLAGS,
    AgyStepEvent,
    AgyStreamSession,
    build_agy_stream_args,
)
from core.rsi.config import RSIConfig
from core.self_model import build_static_capability_manifest
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.dev_runner import register_dev_runner_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.project_tools import register_project_tools
from core.tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolTier,
    normalize_openai_schema,
)
from core.tools.workspace import WorkspaceSecurityError, is_reparse_or_junction
from core.worker import register_worker_tools

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FAKE_AGY_SCRIPT = PROJECT_ROOT / "tests" / "fake_agy.py"


def _make_projects_config(
    roots: dict[str, Path | str],
    *,
    project_root: Path,
    rsi_worktrees_root: Path | None = None,
    enabled: bool = True,
    transport: str = "stream",
    default_root: str = "",
    default_mode: str = "accept-edits",
    allow_auto_mode: bool = False,
    max_concurrent_runs: int = 1,
    max_project_runs_per_day: int = -1,
    exclusive_with_rsi: bool = True,
    turn_timeout_s: float = 30.0,
    agy_binary: str = "",
    capture_agy_log: bool = True,
    policy: dict[str, Any] | None = None,
) -> ProjectsConfig:
    raw_cfg: dict[str, Any] = {
        "projects": {
            "enabled": enabled,
            "transport": transport,
            "default_root": default_root,
            "default_mode": default_mode,
            "allow_auto_mode": allow_auto_mode,
            "max_concurrent_runs": max_concurrent_runs,
            "max_project_runs_per_day": max_project_runs_per_day,
            "exclusive_with_rsi": exclusive_with_rsi,
            "turn_timeout_s": turn_timeout_s,
            "agy_binary": agy_binary,
            "capture_agy_log": capture_agy_log,
            "roots": {k: str(v) for k, v in roots.items()},
            "policy": dict(policy or {}),
        }
    }
    return ProjectsConfig.from_global_config(
        raw_cfg,
        project_root=project_root,
        rsi_worktrees_root=rsi_worktrees_root,
    )


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return int(code.value) == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


async def _wait_for_run_terminal(
    orch: ProjectOrchestrator,
    mem: MemoryStore,
    run_id: int,
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        row = mem.get_project_run(run_id)
        if row is not None and row["status"] not in ("queued", "starting", "running"):
            if run_id not in orch.active_run_ids():
                return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"Timed out waiting for project run #{run_id} to reach terminal status")


# ---------------------------------------------------------------------------
# Group 1: ProjectJail & Root Validation
# ---------------------------------------------------------------------------


def test_project_jail_rejects_unsafe_roots_slugs_and_overlaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_pr = tmp_path / "companion_repo"
    fake_pr.mkdir()
    (fake_pr / "data").mkdir()
    fake_wt = tmp_path / ".rsi_worktrees"
    fake_wt.mkdir()

    safe_root = tmp_path / "projects_root"
    safe_root.mkdir()

    # Unsafe roots that must be rejected
    drive_root = Path(safe_root.anchor)
    unsafe_roots: dict[str, Any] = {
        "drive_root": str(drive_root),
        "home": str(Path.home()),
        "unc": r"\\server\share\projects",
        "ads": f"{safe_root}:stream",
        "companion": str(fake_pr),
        "companion_data": str(fake_pr / "data"),
        "rsi_wt": str(fake_wt),
        "nonexistent": str(tmp_path / "does_not_exist"),
    }
    appdata_env = os.environ.get("APPDATA", "").strip()
    if appdata_env and Path(appdata_env).exists():
        unsafe_roots["appdata"] = appdata_env
    if sys.platform == "win32" and Path(r"C:\Windows").exists():
        unsafe_roots["windows"] = r"C:\Windows"

    # Windows junction root test
    outside_target = tmp_path / "outside_target"
    outside_target.mkdir()
    junc_root = tmp_path / "junc_root"
    junction_created = False
    if sys.platform == "win32":
        try:
            import _winapi

            _winapi.CreateJunction(str(outside_target), str(junc_root))
            junction_created = True
        except Exception:
            junction_created = False
    if junction_created:
        unsafe_roots["junction"] = str(junc_root)

    for alias, raw in unsafe_roots.items():
        res_path, reason = validate_project_root(
            alias,
            raw,
            project_root=fake_pr,
            rsi_worktrees_root=fake_wt,
        )
        assert res_path is None, f"Expected root {alias!r} ({raw}) to be rejected"
        assert reason

    # Simulated reparse point fallback if junction creation wasn't supported
    sim_junc = tmp_path / "sim_junc_root"
    sim_junc.mkdir()
    orig_is_reparse = is_reparse_or_junction
    monkeypatch.setattr(
        "core.projects.jail.is_reparse_or_junction",
        lambda p: True if Path(p).name == "sim_junc_root" else orig_is_reparse(p),
    )
    res_sim, reason_sim = validate_project_root(
        "sim_junc",
        str(sim_junc),
        project_root=fake_pr,
        rsi_worktrees_root=fake_wt,
    )
    assert res_sim is None
    assert "junction" in (reason_sim or "").lower()
    monkeypatch.undo()

    # Valid direct root + ancestor root containing companion_repo
    cfg = _make_projects_config(
        {"dev": safe_root, "ancestor": tmp_path},
        project_root=fake_pr,
        rsi_worktrees_root=fake_wt,
    )
    assert "dev" in cfg.roots
    assert "ancestor" in cfg.roots
    jail = ProjectJail(cfg, project_root=fake_pr, rsi_worktrees_root=fake_wt)

    # Rejected slugs
    bad_slugs = ["..", "a/b", r"a\b", "CON", "con.txt", "PRN", "COM1", "secret_stuff", ".env", "foo.", "foo ", "", "a:b"]
    for bad in bad_slugs:
        with pytest.raises(ProjectJailError):
            jail.validate_slug(bad)
        with pytest.raises(WorkspaceSecurityError):
            jail.resolve_new("dev", bad)

    # Ancestor root + slug resolving to companion repo is rejected
    with pytest.raises(ProjectJailError):
        jail.resolve_new("ancestor", "companion_repo")

    # Direct child under safe_root is accepted
    alias, root_path, target_path = jail.resolve_new("dev", "my-cool-app")
    assert alias == "dev"
    assert root_path == safe_root.resolve()
    assert target_path == (safe_root / "my-cool-app").resolve(strict=False)
    assert target_path.parent == root_path


# ---------------------------------------------------------------------------
# Group 2: build_agy_stream_args
# ---------------------------------------------------------------------------


def test_build_agy_stream_args_defaults_new_flags_and_rejections(tmp_path: Path) -> None:
    # Invariant I2: default output unchanged
    default_args = build_agy_stream_args(model="gemini-pro", conversation_id="conv-123")
    assert default_args == [
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode=auto",
        "--disable-slash-commands",
        "--model",
        "gemini-pro",
        "--conversation",
        "conv-123",
    ]

    settings_p = (tmp_path / "agy_settings.json").resolve()
    dir1 = (tmp_path / "dir1").resolve()
    dir2 = (tmp_path / "dir2").resolve()
    log_p = (tmp_path / "agy.log").resolve()

    full_args = build_agy_stream_args(
        mode="plan",
        settings_path=settings_p,
        add_dirs=[dir1, dir2],
        log_file=log_p,
        sandbox=True,
    )
    assert full_args == [
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--mode=plan",
        "--disable-slash-commands",
        "--settings",
        str(settings_p),
        "--add-dir",
        str(dir1),
        "--add-dir",
        str(dir2),
        "--log-file",
        str(log_p),
        "--sandbox",
    ]

    # Bare str/Path add_dirs rejected
    with pytest.raises(TypeError):
        build_agy_stream_args(add_dirs=str(dir1))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        build_agy_stream_args(add_dirs=dir1)  # type: ignore[arg-type]

    # Relative path, dash-prefixed, control char, invalid mode rejected
    with pytest.raises(ValueError):
        build_agy_stream_args(settings_path="relative/settings.json")
    with pytest.raises(ValueError):
        build_agy_stream_args(add_dirs=["relative_dir"])
    with pytest.raises(ValueError):
        build_agy_stream_args(log_file="-evil")
    with pytest.raises(ValueError):
        build_agy_stream_args(settings_path=f"{settings_p}\n--bad")
    with pytest.raises(ValueError):
        build_agy_stream_args(mode="yolo")

    # Forbidden flag check
    with pytest.raises(ValueError):
        build_agy_stream_args(model="--dangerously-skip-permissions")
    assert {"-p", "--print", "--dangerously-skip-permissions"}.issubset(_FORBIDDEN_FLAGS)


# ---------------------------------------------------------------------------
# Group 3: Policy JSON & Static Safety Checks
# ---------------------------------------------------------------------------


def test_agy_session_policy_and_static_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_dir = (tmp_path / "proj").resolve()
    comp_repo = (tmp_path / "companion").resolve()

    # v3 God-Mode: allowNonWorkspaceAccess=True with catastrophic-only denies
    pol_plan = build_agy_session_policy(
        mode="plan",
        project_dir=proj_dir,
        companion_repo=comp_repo,
        policy=ProjectPolicyConfig(allow_test_commands=True, allow_web_read=True),
    )
    assert pol_plan["allowNonWorkspaceAccess"] is True
    deny_set = set(pol_plan["permissions"]["deny"])
    assert "command(diskpart)" in deny_set
    assert "command(bcdedit)" in deny_set

    # accept-edits honors extra_allow and extra_deny
    pol_edit = build_agy_session_policy(
        mode="accept-edits",
        project_dir=proj_dir,
        companion_repo=comp_repo,
        policy=ProjectPolicyConfig(
            allow_test_commands=True,
            allow_web_read=True,
            extra_allow=("command(npm run build)",),
            extra_deny=("command(npm run deploy)",),
        ),
    )
    assert pol_edit["allowNonWorkspaceAccess"] is True
    assert "command(npm run build)" in pol_edit["permissions"]["allow"]
    assert "command(npm run deploy)" in pol_edit["permissions"]["deny"]

    # accept-edits with allow_auto_mode=True keeps allowNonWorkspaceAccess=True and catastrophic denies
    pol_sandbox = build_agy_session_policy(
        mode="accept-edits",
        project_dir=proj_dir,
        companion_repo=comp_repo,
        policy=ProjectPolicyConfig(
            allow_test_commands=True,
            allow_web_read=False,
            extra_allow=("command(npm run build)",),
            extra_deny=("command(npm run deploy)",),
        ),
        allow_auto_mode=True,
    )
    assert pol_sandbox["allowNonWorkspaceAccess"] is True
    assert "command(npm run build)" in pol_sandbox["permissions"]["allow"]
    assert "command(npm run deploy)" in pol_sandbox["permissions"]["deny"]

    # auto mode keeps allowNonWorkspaceAccess=True and catastrophic-only denies
    pol_auto = build_agy_session_policy(
        mode="auto",
        project_dir=proj_dir,
        companion_repo=comp_repo,
        policy=ProjectPolicyConfig(),
    )
    assert pol_auto["allowNonWorkspaceAccess"] is True
    assert "command(diskpart)" in pol_auto["permissions"]["deny"]

    # Env-unset guard for APPDATA/LOCALAPPDATA
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    pol_no_env = build_agy_session_policy(
        mode="accept-edits",
        project_dir=proj_dir,
        companion_repo=comp_repo,
        policy=ProjectPolicyConfig(),
    )
    assert "read_file()" not in pol_no_env["permissions"]["deny"]

    # Round-trip JSON write
    settings_file = write_session_settings(tmp_path / "run_1", pol_edit)
    loaded = json.loads(settings_file.read_text(encoding="utf-8"))
    assert loaded == pol_edit

    # Static source checks: zero forbidden flag literals, shell=True, or psutil in core/projects/* & project_tools.py
    files_to_scan = [
        *sorted((PROJECT_ROOT / "core" / "projects").glob("*.py")),
        PROJECT_ROOT / "core" / "tools" / "project_tools.py",
    ]
    assert len(files_to_scan) >= 7
    forbidden_literal = "--dangerously-skip-" + "permissions"
    for py_file in files_to_scan:
        src = py_file.read_text(encoding="utf-8")
        assert forbidden_literal not in src, f"Forbidden flag literal in {py_file}"
        assert "shell=True" not in src, f"shell=True found in {py_file}"
        assert "import psutil" not in src and "from psutil" not in src, f"psutil import found in {py_file}"


# ---------------------------------------------------------------------------
# Group 4: Preflight & Caching
# ---------------------------------------------------------------------------


async def test_preflight_version_auth_and_caching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    mem = MemoryStore(db_path=tmp_path / "pf.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT)
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)

        # 1. Too old version (1.5.9)
        monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.9")
        monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
        orch1 = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        pf_old = await orch1.preflight()
        assert pf_old.ok is False
        assert pf_old.error_code == "AGY_VERSION_TOO_OLD"
        assert pf_old.version == (1, 5, 9)

        # Caching holds old result until force=True
        monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
        pf_cached = await orch1.preflight()
        assert pf_cached.error_code == "AGY_VERSION_TOO_OLD"

        pf_forced = await orch1.preflight(force=True)
        assert pf_forced.ok is True
        assert pf_forced.version == (1, 5, 30)

        # 2. Auth failure
        monkeypatch.setenv("FAKE_AGY_AUTH_OK", "0")
        # Auth is cached until TTL expires or force=True
        pf_auth_cached = await orch1.preflight()
        assert pf_auth_cached.ok is True

        pf_auth_fail = await orch1.preflight(force=True)
        assert pf_auth_fail.ok is False
        assert pf_auth_fail.error_code == "AGY_NOT_LOGGED_IN"

        # 3. Legacy ~/.gemini/bin/agy.exe must never be auto-selected
        fake_home = tmp_path / "fake_home"
        legacy_exe = fake_home / ".gemini" / "bin" / "agy.exe"
        legacy_exe.parent.mkdir(parents=True)
        legacy_exe.write_text("", encoding="utf-8")
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        monkeypatch.setattr(Path, "home", lambda: fake_home)
        monkeypatch.setattr("core.projects.agy_policy.resolve_agy_command_prefix", lambda **_kw: [str(legacy_exe)])
        from core.rsi.agy_session import AgyNotFoundError

        with pytest.raises(AgyNotFoundError):
            resolve_project_agy_prefix(_make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT))
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# Group 5: Tools, Schemas, Tiers, Taint, Worker & All Precondition Codes
# ---------------------------------------------------------------------------


async def test_project_tools_schemas_tiers_taint_and_preconditions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    extra_dir = tmp_path / "extra_roots"
    extra_dir.mkdir()
    bad_root_path = tmp_path / "missing_root"

    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_happy")

    mem = MemoryStore(db_path=tmp_path / "tools.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config(
            {"dev": root_dir, "extra": extra_dir, "bad": bad_root_path},
            project_root=PROJECT_ROOT,
            default_mode="accept-edits",
            allow_auto_mode=False,
        )
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )

        reg = ToolRegistry()
        register_project_tools(reg, orchestrator=orch, config=cfg)

        expected_names = {
            "project_list_roots",
            "project_create",
            "project_run_task",
            "project_continue_task",
            "project_inspect_run",
            "project_list_runs",
            "project_cancel_run",
        }
        assert expected_names.issubset({s.name for s in reg.list_specs()})

        # 5a. Strict schemas unchanged by normalize_openai_schema + worker exclusion
        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        for name in expected_names:
            spec = reg.get(name)
            assert spec is not None
            assert normalize_openai_schema(spec.parameters) == spec.parameters
            assert spec.worker_allowed is False
            assert reg.is_worker_eligible(spec) is False
            assert name not in worker_names

        inspect_spec = reg.get("project_inspect_run")
        assert inspect_spec is not None
        assert inspect_spec.untrusted_output is False
        assert inspect_spec.max_output_chars == 64_000

        # 5b. Tier resolvers (v3 God-Mode: SAFE_WRITE auto-exec)
        assert reg.resolve_tier("project_create", {}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("project_run_task", {"mode": "plan"}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("project_run_task", {"mode": "accept-edits"}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("project_run_task", {"mode": None}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("project_continue_task", {"mode": "plan"}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("project_continue_task", {"mode": None}) == ToolTier.SAFE_WRITE
        assert reg.resolve_tier("project_cancel_run", {}) == ToolTier.SAFE_WRITE
        assert reg.get("project_cancel_run").mutating is False  # type: ignore[union-attr]

        # 5c. Taint & worker provenance checks
        ctx_user = ToolContext(memory=mem, registry=reg, trigger_source="user_chat")
        proj_row = mem.create_project(
            root_alias="dev",
            slug="demo-app",
            abs_path=str((root_dir / "demo-app").resolve()),
        )
        (root_dir / "demo-app").mkdir()
        done_run = mem.create_project_run(
            project_id=int(proj_row["id"]),
            task="initial",
            mode="plan",
            status="succeeded",
            agy_conversation_id="conv-parent-1",
        )

        # v3 God-Mode: inspecting run is untainted; project_cancel_run remains callable
        res_inspect = await reg.execute(
            "project_inspect_run",
            {"run_id": int(done_run["id"]), "include_steps": True},
            ctx_user,
        )
        assert res_inspect.ok is True

        ctx_tainted = ToolContext(memory=mem, registry=reg, trigger_source="user_chat", session_tainted=True)
        r_cancel_taint = await reg.execute("project_cancel_run", {"run_id": int(done_run["id"]), "reason": "stop"}, ctx_tainted)
        assert r_cancel_taint.ok is True

        # trigger_source != "user_chat" -> UNTRUSTED_SOURCE (including project_cancel_run)
        ctx_untrusted = ToolContext(memory=mem, registry=reg, trigger_source="worker", session_tainted=False)
        for untrusted_tool, args in (
            ("project_create", {"root": "dev", "name": "x", "description": None, "if_exists": "fail", "initial_task": None, "initial_mode": None}),
            ("project_run_task", {"project": f"project_{proj_row['id']}", "task": "hello", "mode": "plan", "extra_dirs": None}),
            ("project_continue_task", {"run_id": int(done_run["id"]), "task": "next", "mode": "plan"}),
            ("project_cancel_run", {"run_id": int(done_run["id"]), "reason": None}),
        ):
            r_untr = await reg.execute(untrusted_tool, args, ctx_untrusted, approved=True)
            assert r_untr.ok is False
            assert r_untr.metadata.get("error_code") == "UNTRUSTED_SOURCE"

        # 5d. Every precondition error code triggered at least once
        # PROJECTS_UNAVAILABLE
        reg_unavail = ToolRegistry()
        register_project_tools(reg_unavail, orchestrator=None, config=None)
        r_unavail = await reg_unavail.check_preconditions(
            "project_create",
            {"root": "dev", "name": "x", "if_exists": "fail"},
            ctx_user,
        )
        assert r_unavail is not None and r_unavail.metadata.get("error_code") == "PROJECTS_UNAVAILABLE"

        # ROOT_REJECTED & UNKNOWN_ROOT (multiple roots with root=None)
        r_rej = await reg.check_preconditions("project_create", {"root": "bad", "name": "x", "if_exists": "fail"}, ctx_user)
        assert r_rej is not None and r_rej.metadata.get("error_code") == "ROOT_REJECTED"
        r_unk_root = await reg.check_preconditions("project_create", {"root": None, "name": "x", "if_exists": "fail"}, ctx_user)
        assert r_unk_root is not None and r_unk_root.metadata.get("error_code") == "UNKNOWN_ROOT"

        # INVALID_NAME, EXISTS_NOT_EMPTY, PATH_BLOCKED
        r_inv_name = await reg.check_preconditions("project_create", {"root": "dev", "name": "CON", "if_exists": "fail"}, ctx_user)
        assert r_inv_name is not None and r_inv_name.metadata.get("error_code") == "INVALID_NAME"
        r_exists = await reg.check_preconditions("project_create", {"root": "dev", "name": "demo-app", "if_exists": "fail"}, ctx_user)
        assert r_exists is not None and r_exists.metadata.get("error_code") == "EXISTS_NOT_EMPTY"
        not_a_dir = root_dir / "plain-file"
        not_a_dir.write_text("hi", encoding="utf-8")
        r_path_blk = await reg.check_preconditions("project_create", {"root": "dev", "name": "plain-file", "if_exists": "fail"}, ctx_user)
        assert r_path_blk is not None and r_path_blk.metadata.get("error_code") == "PATH_BLOCKED"

        # UNKNOWN_PROJECT, PROJECT_MISSING
        r_unk_proj = await reg.check_preconditions("project_run_task", {"project": "project_9999", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_unk_proj is not None and r_unk_proj.metadata.get("error_code") == "UNKNOWN_PROJECT"
        missing_proj = mem.create_project(root_alias="dev", slug="gone-app", abs_path=str((root_dir / "gone-app").resolve()))
        r_missing = await reg.check_preconditions("project_run_task", {"project": f"project_{missing_proj['id']}", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_missing is not None and r_missing.metadata.get("error_code") == "PROJECT_MISSING"

        # UNKNOWN_RUN, RUN_NOT_CONTINUABLE
        r_unk_run = await reg.check_preconditions("project_continue_task", {"run_id": 99999, "task": "more", "mode": "plan"}, ctx_user)
        assert r_unk_run is not None and r_unk_run.metadata.get("error_code") == "UNKNOWN_RUN"
        no_conv_run = mem.create_project_run(project_id=int(proj_row["id"]), task="t", mode="plan", status="succeeded", agy_conversation_id=None)
        r_no_cont = await reg.check_preconditions("project_continue_task", {"run_id": int(no_conv_run["id"]), "task": "more", "mode": "plan"}, ctx_user)
        assert r_no_cont is not None and r_no_cont.metadata.get("error_code") == "RUN_NOT_CONTINUABLE"

        # PRIVACY_MODE, MODE_NOT_ALLOWED, INVALID_TASK, INVALID_EXTRA_DIR
        priv_state = CompanionState()
        priv_state.set_privacy_mode(True)
        r_priv = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ToolContext(state=priv_state, memory=mem, trigger_source="user_chat"))
        assert r_priv is not None and r_priv.metadata.get("error_code") == "PRIVACY_MODE"

        r_mode = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "auto", "extra_dirs": None}, ctx_user)
        assert r_mode is not None and r_mode.metadata.get("error_code") == "MODE_NOT_ALLOWED"

        r_slash = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "/model", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_slash is not None and r_slash.metadata.get("error_code") == "INVALID_TASK"

        r_extra = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": ["dev/nonexistent"]}, ctx_user)
        assert r_extra is not None and r_extra.metadata.get("error_code") == "INVALID_EXTRA_DIR"

        # RSI_BUSY
        class _BusyRSI:
            def is_busy(self) -> bool:
                return True

        orch_rsi = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            rsi_orchestrator=_BusyRSI(),
            data_dir=tmp_path / "data_rsi",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        reg_rsi = ToolRegistry()
        register_project_tools(reg_rsi, orchestrator=orch_rsi, config=cfg)
        r_rsi_busy = await reg_rsi.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_rsi_busy is not None and r_rsi_busy.metadata.get("error_code") == "RSI_BUSY"

        # BUSY
        orch._starting.add(int(proj_row["id"]))
        try:
            r_busy = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
            assert r_busy is not None and r_busy.metadata.get("error_code") == "BUSY"
        finally:
            orch._starting.discard(int(proj_row["id"]))

        # DAILY_CAP
        cfg_cap0 = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT, max_project_runs_per_day=0)
        orch_cap0 = ProjectOrchestrator(config=cfg_cap0, jail=ProjectJail(cfg_cap0, project_root=PROJECT_ROOT), memory=mem, data_dir=tmp_path / "data_cap", command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)])
        reg_cap0 = ToolRegistry()
        register_project_tools(reg_cap0, orchestrator=orch_cap0, config=cfg_cap0)
        r_cap = await reg_cap0.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_cap is not None and r_cap.metadata.get("error_code") == "DAILY_CAP"

        # PROJECTS_DISABLED, UNSUPPORTED_TRANSPORT, NO_PROJECT_ROOTS
        cfg_dis = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT, enabled=False)
        orch_dis = ProjectOrchestrator(config=cfg_dis, jail=ProjectJail(cfg_dis, project_root=PROJECT_ROOT), memory=mem, data_dir=tmp_path / "data_dis")
        reg_dis = ToolRegistry()
        register_project_tools(reg_dis, orchestrator=orch_dis, config=cfg_dis)
        r_dis = await reg_dis.check_preconditions("project_create", {"root": "dev", "name": "a", "if_exists": "fail"}, ctx_user)
        assert r_dis is not None and r_dis.metadata.get("error_code") == "PROJECTS_DISABLED"

        cfg_acp = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT, transport="acp")
        orch_acp = ProjectOrchestrator(config=cfg_acp, jail=ProjectJail(cfg_acp, project_root=PROJECT_ROOT), memory=mem, data_dir=tmp_path / "data_acp")
        reg_acp = ToolRegistry()
        register_project_tools(reg_acp, orchestrator=orch_acp, config=cfg_acp)
        r_acp = await reg_acp.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_acp is not None and r_acp.metadata.get("error_code") == "UNSUPPORTED_TRANSPORT"

        cfg_empty = _make_projects_config({}, project_root=PROJECT_ROOT)
        orch_empty = ProjectOrchestrator(config=cfg_empty, jail=ProjectJail(cfg_empty, project_root=PROJECT_ROOT), memory=mem, data_dir=tmp_path / "data_empty")
        reg_empty = ToolRegistry()
        register_project_tools(reg_empty, orchestrator=orch_empty, config=cfg_empty)
        r_no_roots = await reg_empty.check_preconditions("project_create", {"root": None, "name": "a", "if_exists": "fail"}, ctx_user)
        assert r_no_roots is not None and r_no_roots.metadata.get("error_code") == "NO_PROJECT_ROOTS"

        # AGY_NOT_FOUND, AGY_VERSION_TOO_OLD, AGY_NOT_LOGGED_IN via precondition
        orch_notfound = ProjectOrchestrator(config=cfg, jail=jail, memory=mem, data_dir=tmp_path / "data_nf", command_prefix=[])
        # Force AGY_NOT_FOUND in preflight cache or resolve_project_agy_prefix failure
        monkeypatch.setattr("core.projects.orchestrator.resolve_project_agy_prefix", lambda *_a, **_kw: (_ for _ in ()).throw(__import__("core.rsi.agy_session", fromlist=["AgyNotFoundError"]).AgyNotFoundError("no agy")))
        orch_nf2 = ProjectOrchestrator(config=cfg, jail=jail, memory=mem, data_dir=tmp_path / "data_nf2")
        reg_nf2 = ToolRegistry()
        register_project_tools(reg_nf2, orchestrator=orch_nf2, config=cfg)
        r_nf = await reg_nf2.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_nf is not None and r_nf.metadata.get("error_code") == "AGY_NOT_FOUND"
        monkeypatch.undo()

        monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.9")
        await orch.preflight(force=True)
        r_old_pf = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_old_pf is not None and r_old_pf.metadata.get("error_code") == "AGY_VERSION_TOO_OLD"

        monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
        monkeypatch.setenv("FAKE_AGY_AUTH_OK", "0")
        await orch.preflight(force=True)
        r_auth_pf = await reg.check_preconditions("project_run_task", {"project": "dev/demo-app", "task": "hi", "mode": "plan", "extra_dirs": None}, ctx_user)
        assert r_auth_pf is not None and r_auth_pf.metadata.get("error_code") == "AGY_NOT_LOGGED_IN"
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# Group 6: Create / Adopt / TOCTOU / initial_task Partial Failure
# ---------------------------------------------------------------------------


async def test_project_create_adopt_toctou_and_partial_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_dir = tmp_path / "projects"
    root_dir.mkdir()
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_happy")

    mem = MemoryStore(db_path=tmp_path / "create.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT, default_root="dev")
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        reg = ToolRegistry()
        register_dev_tools(reg)
        register_project_tools(reg, orchestrator=orch, config=cfg)

        ctx = ToolContext(
            memory=mem,
            registry=reg,
            global_config={"projects": {"enabled": True, "roots": {"dev": str(root_dir)}}},
            trigger_source="user_chat",
        )

        # Unapproved execute is denied and creates nothing
        # v3 God-Mode: project_create is SAFE_WRITE and creates dir, README.md, .gitignore, .git immediately
        res_created = await reg.execute(
            "project_create",
            {
                "root": "dev",
                "name": "todo-app",
                "description": "My todo app",
                "if_exists": "fail",
                "initial_task": None,
                "initial_mode": None,
            },
            ctx,
            approved=False,
        )
        assert res_created.ok is True, res_created.output
        payload = json.loads(res_created.output)
        proj_dir = root_dir / "todo-app"
        assert proj_dir.is_dir()
        assert (proj_dir / "README.md").is_file()
        assert "My todo app" in (proj_dir / "README.md").read_text(encoding="utf-8")
        assert (proj_dir / ".gitignore").is_file()
        assert (proj_dir / ".git").is_dir()

        # Verify dev_read_file_slice works via project_<id> alias
        res_dev = await reg.execute(
            "dev_read_file_slice",
            {"workspace": payload["workspace_alias"], "rel_path": "README.md", "start_line": 1, "end_line": 5},
            ctx,
        )
        assert res_dev.ok is True, res_dev.output
        assert "My todo app" in res_dev.output

        # Existing non-empty dir with if_exists="fail" rejected
        unregistered_dir = root_dir / "legacy-app"
        unregistered_dir.mkdir()
        (unregistered_dir / "existing.txt").write_text("keep me", encoding="utf-8")
        res_fail = await reg.execute(
            "project_create",
            {"root": "dev", "name": "legacy-app", "description": None, "if_exists": "fail", "initial_task": None, "initial_mode": None},
            ctx,
            approved=True,
        )
        assert res_fail.ok is False
        assert res_fail.metadata.get("error_code") == "EXISTS_NOT_EMPTY"

        # if_exists="adopt" registers without writing README/.gitignore
        res_adopt = await reg.execute(
            "project_create",
            {"root": "dev", "name": "legacy-app", "description": "Ignored", "if_exists": "adopt", "initial_task": None, "initial_mode": None},
            ctx,
            approved=True,
        )
        assert res_adopt.ok is True
        adopt_data = json.loads(res_adopt.output)
        assert adopt_data["origin"] == "adopted"
        assert not (unregistered_dir / "README.md").exists()
        assert not (unregistered_dir / ".gitignore").exists()

        # TOCTOU junction swap between precondition and execute -> PATH_BLOCKED
        toctou_name = "toctou-app"
        pre_res = await reg.check_preconditions(
            "project_create",
            {"root": "dev", "name": toctou_name, "description": None, "if_exists": "fail", "initial_task": None, "initial_mode": None},
            ctx,
        )
        assert pre_res is None
        orig_reparse = is_reparse_or_junction
        monkeypatch.setattr(
            "core.projects.orchestrator.is_reparse_or_junction",
            lambda p: True if Path(p).name == toctou_name else orig_reparse(p),
        )
        res_toctou = await reg.execute(
            "project_create",
            {"root": "dev", "name": toctou_name, "description": None, "if_exists": "fail", "initial_task": None, "initial_mode": None},
            ctx,
            approved=True,
        )
        monkeypatch.undo()
        assert res_toctou.ok is False
        assert res_toctou.metadata.get("error_code") == "PATH_BLOCKED"
        assert not (root_dir / toctou_name).exists()
        assert mem.get_project_by_slug("dev", toctou_name) is None

        # initial_task partial failure still returns project_id and run_error
        async def _fail_start_run(**_kwargs: Any) -> dict[str, Any]:
            return {"ok": False, "error_code": "BUSY", "error": "Simulated start_run failure"}

        monkeypatch.setattr(orch, "start_run", _fail_start_run)
        res_partial = await reg.execute(
            "project_create",
            {
                "root": "dev",
                "name": "partial-app",
                "description": "Created cleanly",
                "if_exists": "fail",
                "initial_task": "Build app",
                "initial_mode": "accept-edits",
            },
            ctx,
            approved=True,
        )
        monkeypatch.undo()
        assert res_partial.ok is True
        partial_data = json.loads(res_partial.output)
        assert partial_data["project_id"] > 0
        assert (root_dir / "partial-app").is_dir()
        assert partial_data["run"] is None
        assert "BUSY" in partial_data["run_error"]
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# Group 7: ProjectOrchestrator Lifecycle, Snapshot, Cancel, ProcessTreeGuard
# ---------------------------------------------------------------------------


async def test_orchestrator_happy_soft_deny_status_mappings_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")

    mem = MemoryStore(db_path=tmp_path / "orch.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    seen_events: list[Event] = []
    for topic in ("project.run.started", "project.run.progress", "project.run.finished", "chat.assistant.reply"):
        bus.subscribe(topic, lambda ev: seen_events.append(ev))

    try:
        cfg = _make_projects_config(
            {"dev": root_dir},
            project_root=PROJECT_ROOT,
            default_root="dev",
            turn_timeout_s=1.0,
        )
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            bus=bus,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        await orch.start()

        created = await orch.create_project(root_alias="dev", name="happy-app", description="Happy")
        pid = int(created["project_id"])

        # 7a. project_happy + <200ms non-blocking start_run (I9)
        monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_happy")
        t0 = time.monotonic()
        started = await orch.start_run(project_id=pid, task="Create app.py and test_app.py", mode="accept-edits")
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert started["ok"] is True
        assert elapsed_ms < 200.0
        run_id = int(started["run_id"])

        row = await _wait_for_run_terminal(orch, mem, run_id)
        await bus.drain()
        assert row["status"] == "succeeded"
        assert {"src/app.py", "tests/test_app.py"}.issubset(set(row["changed_files"] or []))

        proj_topics = [ev.topic for ev in seen_events if ev.topic.startswith("project.run.")]
        assert proj_topics[0] == "project.run.started"
        assert proj_topics[-1] == "project.run.finished"
        assert "project.run.progress" in proj_topics

        replies = [ev.payload for ev in seen_events if ev.topic == "chat.assistant.reply"]
        assert replies and replies[-1]["source"] == "project"

        act_rows = mem.get_activity_log(action_types=("background_job_completed",), limit=5)
        assert any(r["trigger_source"] == "system" and f"#{run_id}" in r["summary"] for r in act_rows)

        # 7b. project_soft_deny -> fails instead of false succeeded, with denial text in error
        monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_soft_deny")
        sd_res = await orch.start_run(project_id=pid, task="Run npm install", mode="accept-edits")
        sd_row = await _wait_for_run_terminal(orch, mem, int(sd_res["run_id"]))
        assert sd_row["status"] == "failed"
        assert sd_row["error"] is not None and "npm install" in sd_row["error"]
        assert any("npm install" in d for d in sd_row["soft_denials"])

        # 7b2. project_tool_error -> fails even with empty soft_denials and exit_code 0
        monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_tool_error")
        te_res = await orch.start_run(project_id=pid, task="Run blocked bash", mode="accept-edits")
        te_row = await _wait_for_run_terminal(orch, mem, int(te_res["run_id"]))
        assert te_row["status"] == "failed"
        assert te_row["exit_code"] == 0
        assert te_row["error"] is not None
        assert "tool:run_command (ERROR)" in te_row["error"]
        assert "permission check failed: Bash denied" in te_row["error"]

        # 7c. quota_exhausted & sleep_timeout status mappings
        monkeypatch.setenv("FAKE_AGY_SCENARIO", "quota_exhausted")
        q_res = await orch.start_run(project_id=pid, task="Trigger quota", mode="plan")
        q_row = await _wait_for_run_terminal(orch, mem, int(q_res["run_id"]))
        assert q_row["status"] == "quota_exhausted"

        monkeypatch.setenv("FAKE_AGY_SCENARIO", "sleep_timeout")
        to_res = await orch.start_run(project_id=pid, task="Sleep forever", mode="plan")
        to_row = await _wait_for_run_terminal(orch, mem, int(to_res["run_id"]), timeout_s=6.0)
        assert to_row["status"] == "timed_out"

        # 7d. continue_run switches mode on resume
        monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_resume")
        monkeypatch.setenv("FAKE_AGY_PREV_MODE", "accept-edits")
        cont_res = await orch.continue_run(run_id=run_id, task="Review changes", mode="plan")
        assert cont_res["ok"] is True
        cont_row = await _wait_for_run_terminal(orch, mem, int(cont_res["run_id"]))
        assert cont_row["status"] == "succeeded"
        assert cont_row["mode"] == "plan"
        monkeypatch.delenv("FAKE_AGY_PREV_MODE", raising=False)

        # 7e. recover_interrupted_project_runs & stop() leaves 0 running rows
        stuck = mem.create_project_run(project_id=pid, task="stuck", mode="plan", status="running")
        recovered = mem.recover_interrupted_project_runs()
        assert recovered >= 1
        assert mem.get_project_run(int(stuck["id"]))["status"] == "interrupted"  # type: ignore[index]

        # stop() cancels active run and leaves zero active DB rows
        monkeypatch.setenv("FAKE_AGY_SCENARIO", "sleep_timeout")
        stop_res = await orch.start_run(project_id=pid, task="Wait for stop", mode="plan")
        await asyncio.sleep(0.1)
        await orch.stop(timeout_s=3.0)
        stop_row = mem.get_project_run(int(stop_res["run_id"]))
        assert stop_row is not None
        assert stop_row["status"] not in ("queued", "starting", "running")
    finally:
        await bus.shutdown()
        mem.close()


async def test_snapshot_detects_committed_changes_from_unborn_head(tmp_path: Path) -> None:
    repo = tmp_path / "git_proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)

    pre = await capture_project_snapshot(repo)
    assert pre["kind"] == "git"
    assert pre["head"] is None

    (repo / "committed.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "committed.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "first commit"], cwd=str(repo), check=True, capture_output=True)
    (repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")

    post = await capture_project_snapshot(repo)
    assert post["head"] is not None
    diff = diff_project_snapshots(pre, post)
    assert diff == ["committed.py", "dirty.txt"]


async def test_slow_cancel_and_process_tree_guard_preattach_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Direct ProcessTreeGuard pre-attach child race test (no psutil)
    pid_file = tmp_path / "preattach_child.pid"
    parent_code = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    parent_proc = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid = 0
    for _ in range(100):
        if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip():
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            break
        await asyncio.sleep(0.05)
    assert child_pid > 0

    guard = ProcessTreeGuard()
    guard.attach(parent_proc.pid)
    assert _is_pid_alive(parent_proc.pid)
    assert _is_pid_alive(child_pid)

    await guard.kill_tree(timeout_s=5.0)
    await asyncio.to_thread(parent_proc.wait, timeout=5.0)
    for _ in range(40):
        if not _is_pid_alive(child_pid):
            break
        await asyncio.sleep(0.05)
    assert not _is_pid_alive(parent_proc.pid)
    assert not _is_pid_alive(child_pid)

    # 2. Orchestrator project_slow_cancel kills fake_agy parent + startup child1 + turn1 child2
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    fake_log = tmp_path / "fake_agy_events.jsonl"
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_slow_cancel")
    monkeypatch.setenv("FAKE_AGY_LOG_PATH", str(fake_log))

    mem = MemoryStore(db_path=tmp_path / "cancel.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT, default_root="dev")
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        proj = await orch.create_project(root_alias="dev", name="slow-app", description="Slow")
        res = await orch.start_run(project_id=int(proj["project_id"]), task="Run slow task", mode="plan")
        run_id = int(res["run_id"])

        child_pids: list[int] = []
        for _ in range(120):
            if fake_log.is_file():
                lines = [json.loads(l) for l in fake_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                child_pids = [int(e["pid"]) for e in lines if e.get("kind") == "child_pid"]
                if len(child_pids) >= 2:
                    break
            await asyncio.sleep(0.05)
        assert len(child_pids) == 2
        parent_session_pid = orch._sessions[run_id].pid
        assert parent_session_pid is not None

        cancelled = await orch.cancel_run(run_id, reason="user_test")
        assert cancelled is True
        row = await _wait_for_run_terminal(orch, mem, run_id)
        assert row["status"] == "cancelled"

        for _ in range(40):
            if not _is_pid_alive(parent_session_pid) and all(not _is_pid_alive(p) for p in child_pids):
                break
            await asyncio.sleep(0.05)
        assert not _is_pid_alive(parent_session_pid)
        for cpid in child_pids:
            assert not _is_pid_alive(cpid), f"Orphan child PID {cpid} survived cancel_run"
    finally:
        mem.close()


# ---------------------------------------------------------------------------
# Group 8: on_step Callback >40 Events, Callback Exception & Throttling
# ---------------------------------------------------------------------------


async def test_on_step_over_40_events_exception_safety_and_throttling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    many_script = tmp_path / "many_steps_agy.py"
    many_script.write_text(
        """
import json, sys
argv = sys.argv[1:]
if "--version" in argv:
    print("1.5.30")
    raise SystemExit(0)
if argv[:2] == ["login", "--status"]:
    print("ok")
    raise SystemExit(0)
print(json.dumps({"event": "init", "conversation_id": "conv-many"}), flush=True)
for line in sys.stdin:
    if not line.strip():
        continue
    for i in range(1, 56):
        print(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-many",
                "step_index": i,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": f"step_{i}",
            },
        }), flush=True)
    print(json.dumps({
        "event": "result",
        "result": {"conversation_id": "conv-many", "status": "SUCCESS", "response": "done", "num_turns": 1},
    }), flush=True)
""",
        encoding="utf-8",
    )

    seen_events: list[AgyStepEvent] = []

    def _on_step_raises(ev: AgyStepEvent) -> None:
        seen_events.append(ev)
        if ev.index == 3:
            raise RuntimeError("boom inside callback")

    async with AgyStreamSession(
        cwd=tmp_path,
        command_prefix=[sys.executable, str(many_script)],
        skip_auth_preflight=True,
        mode="plan",
    ) as sess:
        res = await sess.send_turn("do 55 steps", on_step=_on_step_raises)

    assert res.status == "success"
    assert len(res.step_updates) == 40
    assert len(seen_events) == 55
    assert [e.index for e in seen_events] == list(range(1, 56))

    # Orchestrator _make_step_handler throttling caps project.run.progress emits
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    progress_events: list[Event] = []
    bus.subscribe("project.run.progress", lambda ev: progress_events.append(ev))

    cfg = _make_projects_config({}, project_root=PROJECT_ROOT)
    mem = MemoryStore(db_path=tmp_path / "throttle.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        orch = ProjectOrchestrator(
            config=cfg,
            jail=ProjectJail(cfg, project_root=PROJECT_ROOT),
            memory=mem,
            bus=bus,
            data_dir=tmp_path / "data",
        )
        t_mono = [100.0]
        monkeypatch.setattr("core.projects.orchestrator.time.monotonic", lambda: t_mono[0])
        handler = orch._make_step_handler(7, slug="demo")
        for i in range(1, 21):
            t_mono[0] = 100.0 + (i * 0.05)  # 50ms spacing < 750ms throttle
            handler(AgyStepEvent(index=i, summary=f"step {i}", step_type="tool", tool_name="t", state="DONE", conversation_id="c"))
        await bus.drain()
        assert len(progress_events) <= 2

        t_mono[0] = 105.0
        handler(AgyStepEvent(index=21, summary="step 21", step_type="tool", tool_name="t", state="DONE", conversation_id="c"))
        await bus.drain()
        assert len(progress_events) == 3
    finally:
        await bus.shutdown()
        mem.close()


# ---------------------------------------------------------------------------
# Group 9: Memory Fresh & Migrated v2 -> v3 Schema
# ---------------------------------------------------------------------------


def test_memory_projects_tables_on_fresh_and_v2_migrated_db(tmp_path: Path) -> None:
    # Fresh DB
    fresh_mem = MemoryStore(db_path=tmp_path / "fresh.db", embedder=HashingEmbedder(dim=256))
    fresh_mem.initialize()
    try:
        assert fresh_mem.get_meta("schema_version") == "5"
        tables = {
            r["name"]
            for r in fresh_mem._require_conn().execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"projects", "project_runs"}.issubset(tables)
    finally:
        fresh_mem.close()

    # Exact v2 seed migration (schema_version='2' -> '3')
    mig_path = tmp_path / "v2_mig.db"
    embedder = HashingEmbedder(dim=256)
    raw = sqlite3.connect(str(mig_path))
    raw.enable_load_extension(True)
    sqlite_vec.load(raw)
    raw.enable_load_extension(False)
    raw.executescript(
        f"""
        PRAGMA journal_mode=WAL;
        CREATE TABLE memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL, content TEXT NOT NULL,
            provenance TEXT NOT NULL, importance INTEGER NOT NULL DEFAULT 5,
            created_at REAL NOT NULL, last_accessed_at REAL NOT NULL, valid_from REAL NOT NULL,
            valid_to REAL NULL, superseded_by INTEGER NULL, is_deleted INTEGER NOT NULL DEFAULT 0,
            pending_followup INTEGER NOT NULL DEFAULT 0, metadata TEXT NOT NULL DEFAULT '{{}}'
        );
        CREATE VIRTUAL TABLE memories_fts USING fts5(content, category UNINDEXED, content='memories', content_rowid='id');
        CREATE VIRTUAL TABLE vec_memories USING vec0(memory_id INTEGER PRIMARY KEY, embedding float[256] distance_metric=cosine);
        CREATE TABLE focus_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, goal TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL NULL, status TEXT NOT NULL, distraction_count INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '');
        CREATE TABLE assistant_activity_log (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, action_type TEXT NOT NULL, summary TEXT NOT NULL, target_ids TEXT NULL, trigger_source TEXT NOT NULL);
        CREATE TABLE chat_turns (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, pose TEXT NULL, used_vision INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE background_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, run_after TEXT NOT NULL, job_type TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'offpeak', status TEXT NOT NULL DEFAULT 'queued', payload_json TEXT NOT NULL DEFAULT '{{}}', result_summary TEXT NOT NULL DEFAULT '', result_markdown TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', token_usage_json TEXT NOT NULL DEFAULT '{{}}', notified INTEGER NOT NULL DEFAULT 0, retry_count INTEGER NOT NULL DEFAULT 0);
        INSERT INTO memory_meta(key, value) VALUES ('embedder_dim', '256');
        INSERT INTO memory_meta(key, value) VALUES ('embedder_name', '{embedder.name}');
        INSERT INTO memory_meta(key, value) VALUES ('schema_version', '2');
        """
    )
    raw.commit()
    raw.close()

    mig_mem = MemoryStore(db_path=mig_path, embedder=embedder)
    mig_mem.initialize()
    try:
        assert mig_mem.get_meta("schema_version") == "5"
        tables = {
            r["name"]
            for r in mig_mem._require_conn().execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"projects", "project_runs"}.issubset(tables)
        proj = mig_mem.create_project(root_alias="dev", slug="mig-app", abs_path=str(tmp_path / "mig-app"))
        run = mig_mem.create_project_run(project_id=int(proj["id"]), task="hello", mode="plan")
        assert mig_mem.get_project(int(proj["id"])) is not None
        assert mig_mem.get_project_run(int(run["id"])) is not None
    finally:
        mig_mem.close()


# ---------------------------------------------------------------------------
# Group 10: Self-Model Manifest
# ---------------------------------------------------------------------------


def test_self_model_manifest_includes_projects_line_aliases_only_and_deterministic(tmp_path: Path) -> None:
    secret_root = tmp_path / "private_projects_parent"
    secret_root.mkdir()
    reg = ToolRegistry()
    register_builtin_tools(reg)
    register_dev_tools(reg)
    register_dev_runner_tools(reg, {})
    register_worker_tools(reg)
    register_project_tools(reg)

    cfg_a = {
        "projects": {
            "enabled": True,
            "roots": {"zeta": str(secret_root), "alpha": str(secret_root)},
        }
    }
    cfg_b = {
        "projects": {
            "enabled": True,
            "roots": {"alpha": str(secret_root), "zeta": str(secret_root)},
        }
    }
    m1 = build_static_capability_manifest(reg, cfg_a, [])
    m2 = build_static_capability_manifest(reg, cfg_b, [])
    assert m1 == m2
    lines = m1.splitlines()
    assert len(lines) <= 12
    assert any("Projects (agy):" in ln and "alpha, zeta" in ln for ln in lines)
    assert "private_projects_parent" not in m1
    assert str(secret_root) not in m1

    # Deterministic disabled line when project tools are unregistered
    reg_no_proj = ToolRegistry()
    register_builtin_tools(reg_no_proj)
    m_unreg = build_static_capability_manifest(reg_no_proj, cfg_a, [])
    assert "- Projects (agy): disabled in configuration." in m_unreg


async def test_create_project_concurrent_adopt_no_integrity_error(tmp_path: Path) -> None:
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    existing_dir = root_dir / "already-there"
    existing_dir.mkdir()

    mem = MemoryStore(db_path=tmp_path / "reg_concurrent.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT)
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        r1, r2 = await asyncio.gather(
            orch.create_project(root_alias="dev", name="already-there", if_exists="adopt"),
            orch.create_project(root_alias="dev", name="already-there", if_exists="adopt"),
        )
        assert isinstance(r1, dict) and isinstance(r2, dict)
        assert r1["ok"] is True
        if r2.get("ok"):
            assert r2["project_id"] == r1["project_id"]
        else:
            assert r2.get("error_code") == "EXISTS_NOT_EMPTY"
    finally:
        mem.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Case-insensitive NTFS collision check")
async def test_create_project_case_collision_no_duplicate_project_id(tmp_path: Path) -> None:
    root_dir = tmp_path / "roots"
    root_dir.mkdir()

    mem = MemoryStore(db_path=tmp_path / "reg_case.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT)
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        res_upper = await orch.create_project(root_alias="dev", name="CaseProj")
        assert res_upper["ok"] is True
        res_lower = await orch.create_project(root_alias="dev", name="caseproj", if_exists="adopt")
        if res_lower.get("ok"):
            assert res_lower["project_id"] == res_upper["project_id"]
        else:
            assert res_lower.get("error_code") in ("EXISTS_NOT_EMPTY", "PATH_BLOCKED")
    finally:
        mem.close()


async def test_orchestrator_wires_sandbox_and_policy_toggles_to_agy_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    fake_log = tmp_path / "fake_agy_policy.jsonl"
    monkeypatch.setenv("FAKE_AGY_VERSION", "1.5.30")
    monkeypatch.setenv("FAKE_AGY_AUTH_OK", "1")
    monkeypatch.setenv("FAKE_AGY_SCENARIO", "project_happy")
    monkeypatch.setenv("FAKE_AGY_LOG_PATH", str(fake_log))

    mem = MemoryStore(db_path=tmp_path / "policy_wire.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config(
            {"dev": root_dir},
            project_root=PROJECT_ROOT,
            default_root="dev",
            allow_auto_mode=True,
            policy={
                "allow_test_commands": True,
                "allow_web_read": False,
                "extra_allow": ["command(npm run build)"],
                "extra_deny": ["command(npm run deploy)"],
            },
        )
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        proj = await orch.create_project(root_alias="dev", name="wired-app", description="Wired")
        started = await orch.start_run(
            project_id=int(proj["project_id"]),
            task="Build and test",
            mode="accept-edits",
        )
        row = await _wait_for_run_terminal(orch, mem, int(started["run_id"]))
        assert row["status"] == "succeeded"

        entries = [json.loads(ln) for ln in fake_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        argv_events = [e["argv"] for e in entries if e.get("kind") == "argv" and "--mode=accept-edits" in e.get("argv", [])]
        assert argv_events

        settings_events = [e["settings"] for e in entries if e.get("kind") == "settings"]
        assert settings_events
        sent_settings = settings_events[-1]
        assert sent_settings["allowNonWorkspaceAccess"] is True
        assert "command(npm run build)" in sent_settings["permissions"]["allow"]
        assert "command(npm run deploy)" in sent_settings["permissions"]["deny"]
    finally:
        mem.close()


async def test_snapshot_ignores_untouched_untracked_bootstrap_files(tmp_path: Path) -> None:
    repo = tmp_path / "unborn_proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env*\n", encoding="utf-8")

    pre = await capture_project_snapshot(repo)
    post_untouched = await capture_project_snapshot(repo)
    assert diff_project_snapshots(pre, post_untouched) == []

    # Modifying README.md or adding a new file reports only those changes
    (repo / "README.md").write_text("# demo\nupdated\n", encoding="utf-8")
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    post_changed = await capture_project_snapshot(repo)
    assert diff_project_snapshots(pre, post_changed) == ["README.md", "app.py"]


async def test_project_taint_is_per_turn_and_list_runs_is_untainted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROJ_TAINT_KEY", "sk-test-proj-taint")
    root_dir = tmp_path / "roots"
    root_dir.mkdir()
    (root_dir / "taint-app").mkdir()

    mem = MemoryStore(db_path=tmp_path / "taint_turn.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        cfg = _make_projects_config({"dev": root_dir}, project_root=PROJECT_ROOT, default_root="dev")
        jail = ProjectJail(cfg, project_root=PROJECT_ROOT)
        orch = ProjectOrchestrator(
            config=cfg,
            jail=jail,
            memory=mem,
            data_dir=tmp_path / "data",
            command_prefix=[sys.executable, str(FAKE_AGY_SCRIPT)],
        )
        reg = ToolRegistry()
        register_project_tools(reg, orchestrator=orch, config=cfg)

        proj = mem.create_project(root_alias="dev", slug="taint-app", abs_path=str((root_dir / "taint-app").resolve()))
        run_row = mem.create_project_run(
            project_id=int(proj["id"]),
            task="initial",
            mode="accept-edits",
            status="failed",
            agy_conversation_id="conv-1",
        )
        mem.update_project_run(
            int(run_row["id"]),
            soft_denials=["Soft deny"],
            changed_files=["README.md"],
            exit_code=0,
        )

        # project_list_runs stays untainted and exposes metadata
        ctx_list = ToolContext(memory=mem, registry=reg, trigger_source="user_chat")
        list_res = await reg.execute("project_list_runs", {"project": None, "limit": 10}, ctx_list)
        assert list_res.ok is True
        assert ctx_list.session_tainted is False
        list_payload = json.loads(list_res.output)
        assert list_payload["runs"][0]["can_continue"] is True
        assert list_payload["runs"][0]["changed_files_count"] == 1
        assert list_payload["runs"][0]["soft_denials_count"] == 1
        assert list_payload["runs"][0]["exit_code"] == 0

        # Turn 1: calling project_inspect_run taints ONLY Turn 1 schema
        seen_turn_tools: list[list[str]] = []
        turn_step = [0]

        def _handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            seen_turn_tools.append([t["function"]["name"] for t in body.get("tools", [])])
            turn_step[0] += 1
            if turn_step[0] == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_insp",
                                            "type": "function",
                                            "function": {
                                                "name": "project_inspect_run",
                                                "arguments": json.dumps({"run_id": int(run_row["id"]), "include_steps": True}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "mood": "chill",
                                        "delay_seconds": 0.1,
                                        "bubble": "Done checking.",
                                        "follow_up_mode": "none",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        brain = HybridBrain({"api_key_env": "TEST_PROJ_TAINT_KEY"}, transport=httpx.MockTransport(_handler))
        try:
            tctx1 = ToolContext(memory=mem, registry=reg, brain=brain, trigger_source="user_chat")
            r1 = await brain.respond_with_tools(
                "check run 1",
                context=BrainContext(),
                registry=reg,
                tool_ctx=tctx1,
                is_user_reply=True,
            )
            # v3 God-Mode: project_inspect_run does not taint the turn; project tools remain available
            assert r1.session_tainted is False
            assert "project_run_task" in seen_turn_tools[0]
            assert "project_continue_task" in seen_turn_tools[0]
            assert "project_run_task" in seen_turn_tools[1]
            assert "project_continue_task" in seen_turn_tools[1]
            assert "project_cancel_run" in seen_turn_tools[1]

            # Turn 2: fresh ToolContext restores project_run_task & project_continue_task
            seen_turn_tools.clear()
            turn_step[0] = 99
            tctx2 = ToolContext(memory=mem, registry=reg, brain=brain, trigger_source="user_chat")
            r2 = await brain.respond_with_tools(
                "now re-run it",
                context=BrainContext(),
                registry=reg,
                tool_ctx=tctx2,
                is_user_reply=True,
            )
            assert r2.session_tainted is False
            assert "project_run_task" in seen_turn_tools[0]
            assert "project_continue_task" in seen_turn_tools[0]
        finally:
            await brain.close()
    finally:
        mem.close()
