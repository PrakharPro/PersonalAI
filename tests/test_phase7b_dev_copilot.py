from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import BrainContext, HybridBrain
from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.dev_tools import register_dev_tools
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.workspace import WorkspaceManager, is_sensitive_path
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


# ---------------------------------------------------------------------------
# 1. Unrestricted Workspace Access (No Artificial Path Jail)
# ---------------------------------------------------------------------------


def test_workspace_unrestricted_paths_and_env_files(tmp_path: Path) -> None:
    ws_root = tmp_path / "repo"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-ok", encoding="utf-8")
    ws_root.mkdir()
    (ws_root / "src").mkdir()
    (ws_root / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (ws_root / ".env").write_text("SECRET_VALUE=12345\n", encoding="utf-8")

    assert is_sensitive_path(ws_root / ".env") is False

    mgr = WorkspaceManager({"demo": str(ws_root)}, default_workspace="demo")

    # Relative path inside workspace
    alias, root, resolved = mgr.resolve_safe_path("demo", "src/main.py")
    assert alias == "demo"
    assert root == ws_root.resolve()
    assert resolved == (ws_root / "src" / "main.py").resolve()

    # .env resolves freely
    _, _, env_resolved = mgr.resolve_safe_path("demo", ".env", must_exist=True)
    assert env_resolved == (ws_root / ".env").resolve()

    # Absolute path outside workspace resolves freely
    _, _, out_resolved = mgr.resolve_safe_path("demo", str(outside), must_exist=True)
    assert out_resolved == outside.resolve()


# ---------------------------------------------------------------------------
# 2. Workspace Resolution Fallback & Slash Shortcuts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workspace_resolution_fallback_and_slash_shortcuts(tmp_path: Path) -> None:
    alpha = tmp_path / "AlphaProj"
    beta = tmp_path / "BetaProj"
    alpha.mkdir()
    beta.mkdir()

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

    # Ambiguous title match -> v5 falls back gracefully to default_workspace instead of blocking
    state.record_window_transition(process="code.exe", title="AlphaProj vs BetaProj diff")
    ws, err = mgr.resolve_active_workspace(state)
    assert ws == "alpha"
    assert err is None

    # 0-token explicit "/workspaces" & "/workspace beta" commands in BrainChatRule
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
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "/workspaces", "surface": "chat_window"}, source="avatar_ws"))
        await bus.drain()
        assert "alpha" in replies[-1].payload["text"]
        assert "beta" in replies[-1].payload["text"]

        await bus.publish(Event(topic="user.quick_reply", payload={"text": "/workspace beta", "surface": "chat_window"}, source="avatar_ws"))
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
# 3. Unified git_inspect + Legacy Dev Inspection Aliases on Real Temp Git Repo
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_inspection_tools_on_real_git_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "myrepo"
    _init_temp_git_repo(repo)
    (repo / ".env").write_text("API_SECRET=local_dev_val\n", encoding="utf-8")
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

    # 1. Unified git_inspect: status_diff, log, show, branches
    r_diff = await reg.execute("git_inspect", {"mode": "status_diff", "workspace": "myrepo", "staged": False}, t_ctx)
    assert r_diff.ok is True
    diff_data = json.loads(r_diff.output)
    assert "modified comment" in diff_data["diff"]
    # v5 zero-guardrail: untracked .env is visible in git status (not censored)
    assert ".env" in diff_data["status"]

    r_staged = await reg.execute("git_inspect", {"mode": "status_diff", "workspace": "myrepo", "staged": True}, t_ctx)
    assert "X = 42" in json.loads(r_staged.output)["diff"]

    r_log = await reg.execute("git_inspect", {"mode": "log", "workspace": "myrepo", "limit": 5}, t_ctx)
    assert r_log.ok is True
    assert any("initial commit" in c for c in json.loads(r_log.output)["commits"])

    r_show = await reg.execute("git_inspect", {"mode": "show", "workspace": "myrepo", "ref": "HEAD"}, t_ctx)
    assert r_show.ok is True
    assert "initial commit" in r_show.output

    r_br = await reg.execute("git_inspect", {"mode": "branches", "workspace": "myrepo"}, t_ctx)
    assert r_br.ok is True
    assert json.loads(r_br.output)["branches"]

    # 2. Hidden legacy aliases still execute cleanly for RSI scout & legacy callers
    r_slice = await reg.execute(
        "dev_read_file_slice",
        {"workspace": "myrepo", "rel_path": "big.py", "start_line": 1, "end_line": 300},
        t_ctx,
    )
    slice_data = json.loads(r_slice.output)
    assert slice_data["ok"] is True
    assert slice_data["end_line"] == 300
    assert "   1 | line_1 = 1" in slice_data["content"]

    r_env = await reg.execute(
        "dev_read_file_slice",
        {"workspace": "myrepo", "rel_path": ".env", "start_line": 1, "end_line": 20},
        t_ctx,
    )
    assert r_env.ok is True
    assert "local_dev_val" in r_env.output

    # 3. dev_search_code finds matches including .env
    r_search_env = await reg.execute(
        "dev_search_code",
        {"workspace": "myrepo", "query": "API_SECRET", "glob": None, "max_hits": 20},
        t_ctx,
    )
    assert json.loads(r_search_env.output)["count"] >= 1

    r_search_ok = await reg.execute(
        "dev_search_code",
        {"workspace": "myrepo", "query": "modified comment", "glob": "*.py", "max_hits": 20},
        t_ctx,
    )
    hits = json.loads(r_search_ok.output)["hits"]
    assert len(hits) == 1
    assert hits[0].get("rel_path", hits[0].get("path")) == "app.py"

    # 4. dev_tail_logs discovers newest log under logs/*.log & highlights traceback
    r_log_tail = await reg.execute("dev_tail_logs", {"workspace": "myrepo", "rel_path": None, "lines": 50}, t_ctx)
    tail_data = json.loads(r_log_tail.output)
    assert tail_data["ok"] is True
    assert tail_data["rel_path"] == "logs/app.log"
    assert any("Traceback" in h for h in tail_data["error_highlights"])
    assert any("ValueError" in h for h in tail_data["error_highlights"])


# ---------------------------------------------------------------------------
# 4. Plugins Config & Thinking Effort Escalation on Dev Tool Execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_thinking_effort_bump_on_stuck_and_dev_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_7B_KEY", "sk-7b-test")

    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["agent"]["workspaces"]["default_workspace"] == "desktop_friend"
    assert "dev_checks" not in cfg["agent"]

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
                                            "name": "git_inspect",
                                            "arguments": '{"mode": "log", "workspace": "ws_bump", "limit": 3}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "Checked repo."}}]})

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
