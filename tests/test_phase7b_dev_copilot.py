from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.dev_runner import (
    ALLOWED_EXECUTABLES,
    MAX_CHECK_OUTPUT_BYTES,
    load_dev_presets,
    register_dev_runner_tools,
)
from core.tools.dev_tools import register_dev_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.workspace import (
    WorkspaceAmbiguityError,
    WorkspaceManager,
    WorkspaceSecurityError,
    is_sensitive_path,
)
from plugins.rules.brain_chat import BrainChatRule

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _init_temp_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev Tester"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "test_app.py").write_text(
        "from app import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "app.py", "test_app.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(repo), check=True, capture_output=True)


def _json_bubble(bubble: str, mood: str = "copilot") -> str:
    return json.dumps(
        {
            "mood": mood,
            "delay_seconds": 0.1,
            "bubble": bubble,
            "follow_up_mode": "none",
            "memory_candidate": None,
            "actions": [],
            "lookup": None,
        }
    )


# ---------------------------------------------------------------------------
# 1. Strict Workspace Jail & Secret Blocking
# ---------------------------------------------------------------------------


def test_workspace_jail_traversal_absolute_symlink_and_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "repo"
    outside = tmp_path / "outside.txt"
    outside.write_text("top-secret-outside", encoding="utf-8")
    ws_root.mkdir()
    (ws_root / "src").mkdir()
    (ws_root / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")

    # Secret files inside workspace
    secret_rel_paths = [
        ".env",
        ".env.local",
        "certs/server.key",
        "certs/ca.pem",
        "config/my_secret.json",
        "auth/api_token.txt",
        "auth/credentials.json",
        "ssh/id_rsa",
        "AppData/Google/Chrome/User Data/Default/Login Data",
    ]
    for rel in secret_rel_paths:
        p = ws_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("SECRET_VALUE=12345", encoding="utf-8")
        assert is_sensitive_path(p) is True

    mgr = WorkspaceManager({"demo": str(ws_root)}, default_workspace="demo", unrestricted=False)

    # Valid path resolves cleanly
    alias, root, resolved = mgr.resolve_safe_path("demo", "src/main.py")
    assert alias == "demo"
    assert root == ws_root.resolve()
    assert resolved == (ws_root / "src" / "main.py").resolve()

    # Traversal and absolute escapes blocked
    for bad in ("../outside.txt", "src/../../outside.txt", str(outside), "/etc/passwd", "src\x00.py"):
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", bad, must_exist=False)

    # All sensitive paths blocked
    for rel in secret_rel_paths:
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", rel, must_exist=True)

    # Symlink escape blocked (real symlink if permitted, else deterministic Path.resolve mock)
    link_path = ws_root / "escape_link.txt"
    symlink_created = False
    try:
        os.symlink(outside, link_path)
        symlink_created = True
    except OSError:
        symlink_created = False

    if symlink_created:
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", "escape_link.txt", must_exist=False)
    else:
        orig_resolve = Path.resolve

        def _fake_resolve(self: Path, strict: bool = False) -> Path:
            if self.name == "escape_link.txt":
                return outside.resolve()
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", _fake_resolve)
        with pytest.raises(WorkspaceSecurityError):
            mgr.resolve_safe_path("demo", "escape_link.txt", must_exist=False)


# ---------------------------------------------------------------------------
# 2. Workspace Resolution & 0-Token Commands
# ---------------------------------------------------------------------------


async def test_workspace_resolution_ambiguity_and_zero_token_shortcuts(tmp_path: Path) -> None:
    alpha = tmp_path / "AlphaProj"
    beta = tmp_path / "BetaProj"
    alpha_sub = tmp_path / "AlphaProj"  # same folder name? use distinct folder matching title
    alpha.mkdir()
    beta.mkdir()
    del alpha_sub

    mgr = WorkspaceManager(
        {"alpha": str(alpha), "beta": str(beta)},
        default_workspace="alpha",
    )
    state = CompanionState()

    # Default when no matching window title
    state.record_window_transition(process="code.exe", title="notes.md - VS Code")
    ws, err = mgr.resolve_active_workspace(state)
    assert ws == "alpha"
    assert err is None

    # Unambiguous title match
    state.record_window_transition(process="code.exe", title="server.py - BetaProj - Visual Studio Code")
    ws, err = mgr.resolve_active_workspace(state)
    assert ws == "beta"
    assert err is None

    # Ambiguous title match -> asks for disambiguation
    state.record_window_transition(process="code.exe", title="AlphaProj vs BetaProj diff")
    ws, err = mgr.resolve_active_workspace(state)
    assert ws is None
    assert err is not None and "Ambiguous" in err

    # 0-token "workspaces" & "workspace beta" commands in BrainChatRule
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state.attach(bus)
    rule_inst = BrainChatRule()
    replies: list[Event] = []
    bus.subscribe("chat.assistant.reply", lambda ev: replies.append(ev))
    ctx = PluginContext(
        bus=bus,
        config={},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.ws"),
        state=state,
        workspace_manager=mgr,
    )
    await rule_inst.start(ctx)
    unsub = bus.subscribe("user.quick_reply", rule_inst.on_event, priority=Priority.HIGH)
    try:
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "workspaces", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert "alpha" in replies[-1].payload["text"]
        assert "beta" in replies[-1].payload["text"]

        await bus.publish(Event(topic="user.quick_reply", payload={"text": "workspace beta", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert state.active_workspace_override == "beta"
        assert "beta" in replies[-1].payload["text"]

        ws_after, err_after = mgr.resolve_active_workspace(state)
        assert ws_after == "beta" and err_after is None
    finally:
        unsub()
        await rule_inst.stop()
        state.detach()


# ---------------------------------------------------------------------------
# 3. Read-Only Dev Inspection Tools on Real Temp Git Repo
# ---------------------------------------------------------------------------


async def test_dev_inspection_tools_on_real_git_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "myrepo"
    _init_temp_git_repo(repo)
    (repo / ".env").write_text("API_SECRET=should_never_leak\n", encoding="utf-8")
    (repo / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    # modified comment\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "staged.py").write_text("X = 42\n", encoding="utf-8")
    subprocess.run(["git", "add", "staged.py"], cwd=str(repo), check=True, capture_output=True)

    # Big file for 200-line clamp test
    (repo / "big.py").write_text("\n".join(f"line_{i} = {i}" for i in range(1, 320)), encoding="utf-8")

    # Log file with traceback
    log_dir = repo / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text(
        "INFO boot\nTraceback (most recent call last):\n  File \"app.py\", line 2\nValueError: bad input\n",
        encoding="utf-8",
    )

    mgr = WorkspaceManager({"myrepo": str(repo)}, default_workspace="myrepo")
    reg = ToolRegistry()
    register_dev_tools(reg)
    t_ctx = ToolContext(workspace_manager=mgr)

    # 1. dev_git_status_diff (unstaged & staged; excludes .env)
    r_diff = await reg.execute("dev_git_status_diff", {"workspace": "myrepo", "path": None, "staged": False, "max_lines": 200}, t_ctx)
    assert r_diff.ok is True
    diff_data = json.loads(r_diff.output)
    assert "modified comment" in diff_data["diff"]
    assert "should_never_leak" not in r_diff.output
    assert ".env" not in diff_data["status"]

    r_staged = await reg.execute("dev_git_status_diff", {"workspace": "myrepo", "path": None, "staged": True, "max_lines": 200}, t_ctx)
    assert "X = 42" in json.loads(r_staged.output)["diff"]

    # 2. dev_git_log
    r_log = await reg.execute("dev_git_log", {"workspace": "myrepo", "limit": 5, "path": None}, t_ctx)
    assert r_log.ok is True
    assert any("initial commit" in c for c in json.loads(r_log.output)["commits"])

    # 3. dev_read_file_slice (200-line clamp & secret block)
    r_slice = await reg.execute(
        "dev_read_file_slice",
        {"workspace": "myrepo", "rel_path": "big.py", "start_line": 1, "end_line": 300},
        t_ctx,
    )
    slice_data = json.loads(r_slice.output)
    assert slice_data["ok"] is True
    assert slice_data["end_line"] == 200
    assert "   1 | line_1 = 1" in slice_data["content"]

    r_secret = await reg.execute(
        "dev_read_file_slice",
        {"workspace": "myrepo", "rel_path": ".env", "start_line": 1, "end_line": 20},
        t_ctx,
    )
    # v3 God-Mode: default WorkspaceManager(unrestricted=True) allows reading .env
    assert r_secret.ok is True

    # 4. dev_search_code (pure Python fallback skips .env and .git)
    monkeypatch.setattr("core.tools.dev_tools.shutil.which", lambda _cmd: None)
    r_search = await reg.execute(
        "dev_search_code",
        {"workspace": "myrepo", "query": "API_SECRET", "glob": None, "max_hits": 20},
        t_ctx,
    )
    assert json.loads(r_search.output)["count"] == 0

    r_search_ok = await reg.execute(
        "dev_search_code",
        {"workspace": "myrepo", "query": "modified comment", "glob": "*.py", "max_hits": 20},
        t_ctx,
    )
    hits = json.loads(r_search_ok.output)["hits"]
    assert len(hits) == 1
    assert hits[0]["path"] == "app.py"

    # 5. dev_tail_logs (auto-discovers newest log under logs/*.log & highlights traceback)
    r_log_tail = await reg.execute("dev_tail_logs", {"workspace": "myrepo", "rel_path": None, "lines": 50}, t_ctx)
    tail_data = json.loads(r_log_tail.output)
    assert tail_data["ok"] is True
    assert tail_data["rel_path"] == "logs/app.log"
    assert any("Traceback" in h for h in tail_data["error_highlights"])
    assert any("ValueError" in h for h in tail_data["error_highlights"])


# ---------------------------------------------------------------------------
# 4. Guarded Verification Runner (shell=False, Metacharacters, Approval, Cap)
# ---------------------------------------------------------------------------


async def test_dev_runner_shell_false_metacharacters_approval_and_caps(tmp_path: Path) -> None:
    repo = tmp_path / "runner_repo"
    _init_temp_git_repo(repo)
    (repo / "bad_syntax.py").write_text("def broken(:\n", encoding="utf-8")

    mgr = WorkspaceManager({"runner_repo": str(repo)}, default_workspace="runner_repo")
    reg = ToolRegistry()
    presets = register_dev_runner_tools(reg, {})
    assert presets["pytest"].auto_approve is False
    assert presets["python_syntax"].auto_approve is True
    assert "cmd.exe" not in ALLOWED_EXECUTABLES
    assert "powershell.exe" not in ALLOWED_EXECUTABLES

    # Dynamic tiering: pytest -> APPROVAL_REQUIRED, python_syntax -> READ_ONLY
    assert reg.resolve_tier("dev_run_check", {"preset": "pytest"}) == ToolTier.APPROVAL_REQUIRED
    assert reg.resolve_tier("dev_run_check", {"preset": "python_syntax"}) == ToolTier.READ_ONLY
    assert reg.resolve_tier("dev_run_check", {"preset": "git_diff_stat"}) == ToolTier.READ_ONLY

    # Malicious shell preset ignored by load_dev_presets
    bad_presets = load_dev_presets(
        {"agent": {"dev_checks": {"evil": {"command": ["powershell.exe", "-c", "whoami"], "read_only": True, "auto_approve": True}}}}
    )
    assert "evil" not in bad_presets

    t_ctx = ToolContext(workspace_manager=mgr)

    # Unapproved pytest denied
    res_denied = await reg.execute("dev_run_check", {"workspace": "runner_repo", "preset": "pytest", "target": "test_app.py"}, t_ctx, approved=False)
    assert res_denied.denied is True

    # Metacharacter injection rejected even when approved
    for bad_target in ("test_app.py; whoami", "test_app.py && dir", "test_app.py | cat", "--collect-only", "../outside.py"):
        res_bad = await reg.execute("dev_run_check", {"workspace": "runner_repo", "preset": "pytest", "target": bad_target}, t_ctx, approved=True)
        assert res_bad.ok is False

    # Approved pytest passes cleanly
    res_pass = await reg.execute("dev_run_check", {"workspace": "runner_repo", "preset": "pytest", "target": "test_app.py::test_add"}, t_ctx, approved=True)
    pass_data = json.loads(res_pass.output)
    assert pass_data["ok"] is True
    assert pass_data["exit_code"] == 0

    # Auto-approved python_syntax catches SyntaxError cleanly
    res_syn = await reg.execute("dev_run_check", {"workspace": "runner_repo", "preset": "python_syntax", "target": "bad_syntax.py"}, t_ctx)
    syn_data = json.loads(res_syn.output)
    assert syn_data["ok"] is False
    assert syn_data["exit_code"] != 0
    assert "SyntaxError" in syn_data["stderr_tail"] or "SyntaxError" in syn_data["failed_summary"]


# ---------------------------------------------------------------------------
# 5. Smart Escalation, Dev-Over-Vision Prompt, and Thinking Effort Bump
# ---------------------------------------------------------------------------


async def test_thinking_effort_bump_on_stuck_and_dev_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_7B_KEY", "sk-7b-test")
    assert "dev_git_status_diff" in STATIC_SYSTEM_PROMPT
    assert "prefer zero-vision dev_* inspection tools" in STATIC_SYSTEM_PROMPT

    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["agent"]["workspaces"]["default_workspace"] == "desktop_friend"
    assert cfg["agent"]["dev_checks"]["pytest"]["auto_approve"] is False
    assert cfg["agent"]["dev_checks"]["python_syntax"]["auto_approve"] is True

    repo = tmp_path / "ws_bump"
    _init_temp_git_repo(repo)
    mgr = WorkspaceManager({"ws_bump": str(repo)}, default_workspace="ws_bump")
    reg = ToolRegistry()
    register_dev_tools(reg)

    seen_efforts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_efforts.append(str(body.get("reasoning_effort", "")))
        user_msg = body["messages"][-1]["content"] if body["messages"][-1]["role"] == "user" else ""
        tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
        if "check git status" in str(user_msg) and not tool_msgs:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_dev_1",
                                        "type": "function",
                                        "function": {
                                            "name": "dev_git_log",
                                            "arguments": '{"workspace": "ws_bump", "limit": 3, "path": null}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": _json_bubble("Checked repo.", "copilot")}}]})

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.record_window_transition(process="code.exe", title="app.py - ws_bump - Visual Studio Code")
    mem = MemoryStore(db_path=tmp_path / "m7b.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_7B_KEY"},
        agent_config={"debug_reasoning_effort": "medium"},
        transport=httpx.MockTransport(_handler),
    )
    rule_inst = BrainChatRule()
    await rule_inst.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.7b.bump"),
            state=state,
            memory=mem,
            brain=brain,
            tools=reg,
            workspace_manager=mgr,
        )
    )
    unsub = bus.subscribe("user.quick_reply", rule_inst.on_event, priority=Priority.HIGH)
    try:
        # 1. Normal banter -> reasoning_effort="none"
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "hey whats up", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        if rule_inst._active_task:
            await rule_inst._active_task
        assert seen_efforts[-1] == "none"

        # 2. Dev tool execution mid-loop bumps subsequent hop to "medium"
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "check git status", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        if rule_inst._active_task:
            await rule_inst._active_task
        assert seen_efforts[-2:] == ["none", "medium"]

        # 3. Stuck coding turn starts immediately at "medium"
        state.update_work_assessment(
            label="stuck",
            confidence=0.9,
            friction_score=0.9,
            avoidance_score=0.0,
            reasons=["idle on same file"],
        )
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "still failing on that bug", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        if rule_inst._active_task:
            await rule_inst._active_task
        assert seen_efforts[-1] == "medium"

        # 4. Back to flowing casual banter -> reverts to "none"
        state.update_work_assessment(
            label="flowing",
            confidence=0.0,
            friction_score=0.0,
            avoidance_score=0.0,
            reasons=[],
        )
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "nice, coffee break", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        if rule_inst._active_task:
            await rule_inst._active_task
        assert seen_efforts[-1] == "none"
    finally:
        unsub()
        await rule_inst.stop()
        state.detach()
        await brain.close()
        mem.close()
