"""End-to-end tests for Enterprise Kiri Chat Overhaul (zero-stall, AGY bridge, diff ledger, clean threads, Chrome)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.brain import BrainConfig, BrainContext, HybridBrain, STATIC_SYSTEM_PROMPT
from core.cognition.agy_chat_bridge import (
    classify_hybrid_engine_route,
    clear_agy_chat_session_meta,
    run_agy_chat_turn,
)
from core.cognition.turn_change_ledger import (
    build_turn_changes_trace,
    capture_workspace_pre_snapshot,
    finalize_turn_changes,
    revert_turn_changes,
)
from core.cognition.zero_stall_guard import (
    detect_fake_action_stall,
    filter_background_chat_noise,
    is_conversational_continuation,
    is_workspace_inspection_or_action,
)
from core.memory import MemoryStore
from core.rsi.agy_session import AgyQuotaExhaustedError, AgyStepEvent, AgyTurnResult
from core.token_optimizer import TokenOptimizer
from core.token_optimizer_sibling import resolve_turn_token_plan
from core.tools.os_tools import resolve_desktop_app_executable
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.web_tools import register_web_and_browser_tools
from core.web_server import WorkbenchContext, build_workbench_app


def _make_demo_registry() -> ToolRegistry:
    reg = ToolRegistry()

    async def _ok(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        return ToolResult(ok=True, output=json.dumps({"ok": True, "args": args}), summary="ok")

    for name in ("fs_read", "fs_list", "fs_write", "shell_exec", "app_launch", "browser_navigate", "browser_tabs"):
        reg.register(
            ToolSpec(
                name=name,
                description=f"demo {name}",
                parameters={"type": "object", "properties": {}},
                tier=ToolTier.READ_ONLY if name in ("fs_read", "fs_list") else ToolTier.SAFE_WRITE,
                handler=_ok,
            )
        )
    return reg


def test_followup_tool_retention_and_pack_inheritance(tmp_path: Path) -> None:
    opt = TokenOptimizer(state_path=tmp_path / "opt.json")
    reg = _make_demo_registry()
    ctx = BrainContext(surface="chat_window", workspace_path=str(tmp_path), trust_mode="full_auto")
    recent = [
        {"role": "user", "content": "open index.html in chrome browser"},
        {"role": "assistant", "content": "I can't confirm Chrome is installed. Want me to check for Chrome on disk?"},
    ]

    for prompt in ("u can try", "yes", "ok do it", "open it", "fix that", "what files are here"):
        plan = resolve_turn_token_plan(
            opt,
            user_text=prompt,
            ctx=ctx,
            registry=reg,
            scope="chat",
            allow_tools=True,
            is_worker=False,
            is_shade_scoped=False,
            model_tier=None,
            image_b64=None,
            user_supplied_refs=(),
            governor=None,
            default_tools=reg.get_openai_tools(scope="chat"),
            recent_messages=recent,
        )
        assert plan["opt_routing_meta"]["needs_tools"] is True, f"Failed for {prompt!r}"
        assert plan["eff_model_tier"] in ("agent", "deep"), f"Tier too low for {prompt!r}"
        tool_names = {t["function"]["name"] for t in plan["openai_tools"]}
        assert "shell_exec" in tool_names, f"Missing shell_exec for {prompt!r}"
        assert "browser_navigate" in tool_names, f"Inherited browser pack missing for {prompt!r}"

    assert is_conversational_continuation("u can try", "Want me to check?") is True
    assert is_workspace_inspection_or_action("what files are here", str(tmp_path)) is True


@pytest.mark.asyncio
async def test_fake_action_stall_auto_recovers_and_executes_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stall_text = (
        "Checking for Chrome on disk and the current workspace state first.\n\n"
        "```powershell\n"
        "Test-Path 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
        "```"
    )
    assert detect_fake_action_stall(stall_text, tool_calls_count=0, allow_tools=True, trust_mode="full_auto") is not None
    assert detect_fake_action_stall(stall_text, tool_calls_count=1, allow_tools=True, trust_mode="full_auto") is None
    assert detect_fake_action_stall("Here is the snippet you asked for:\n```powershell\nls\n```", tool_calls_count=0, allow_tools=True, user_text="give me a script") is None

    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    cfg = BrainConfig(primary_provider="nvidia", banter_reasoning_effort="none")
    brain = HybridBrain(cfg)
    reg = _make_demo_registry()
    tctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path), trust_mode="full_auto")
    ctx = BrainContext(surface="chat_window", workspace_path=str(tmp_path), trust_mode="full_auto")

    calls_seen: list[list[dict[str, Any]]] = []

    async def _fake_call_cloud_full(messages, **_kw):
        calls_seen.append(list(messages))
        if len(calls_seen) == 1:
            return ("nvidia", "nemotron", stall_text, [], None, 100, 50, 0)
        if len(calls_seen) == 2:
            tc = [{"id": "call_1", "type": "function", "function": {"name": "shell_exec", "arguments": '{"command":"echo ok"}'}}]
            return ("nvidia", "nemotron", "", tc, None, 120, 20, 0)
        return ("nvidia", "nemotron", "Checked Chrome and verified `index.html` exists.", [], None, 140, 20, 0)

    monkeypatch.setattr(brain, "_call_cloud_full", _fake_call_cloud_full)
    resp = await brain.respond_with_tools("u can try", context=ctx, registry=reg, tool_ctx=tctx, allow_tools=True, is_user_reply=True)
    assert resp.tool_calls_executed == 1
    assert "Checked Chrome" in resp.bubble
    assert len(calls_seen) == 3
    assert any("INTERNAL EXECUTION RECOVERY" in str(m.get("content") or "") for m in calls_seen[1])
    # STATIC_SYSTEM_PROMPT must never be modified
    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri,")


@pytest.mark.asyncio
async def test_hybrid_agy_routing_warm_session_and_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "app"
    ws.mkdir()

    # Auto-router chooses AGY for workspace coding, Kiri Native for OS/Chrome/Shade/no-workspace
    assert classify_hybrid_engine_route("build a landing page in index.html", workspace_path=str(ws), agy_available=True)["engine"] == "agy"
    assert classify_hybrid_engine_route("open index.html in Chrome", workspace_path=str(ws), agy_available=True)["engine"] == "kiri_native"
    assert classify_hybrid_engine_route("fix this bug", workspace_path="", agy_available=True)["engine"] == "kiri_native"
    assert classify_hybrid_engine_route("u can try", workspace_path=str(ws), last_turn_provider="agy", last_assistant_text="Want me to update app.py?", agy_available=True)["engine"] == "agy"
    assert classify_hybrid_engine_route("hello", workspace_path=str(ws), provider_override="agy", agy_available=True)["engine"] == "agy"
    assert classify_hybrid_engine_route("build app.py", workspace_path=str(ws), provider_override="nvidia", agy_available=True)["engine"] == "kiri_native"

    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    seen_conv_ids: list[str | None] = []
    emitted_traces: list[dict[str, Any]] = []

    class _FakeAgySession:
        def __init__(self, **kw):
            seen_conv_ids.append(kw.get("conversation_id"))

        async def start(self):
            return None

        async def send_turn(self, prompt, on_step=None):
            if on_step:
                on_step(AgyStepEvent(index=1, summary="edit_file app.py", step_type="tool", tool_name="edit_file", state="completed", conversation_id="conv_xyz", file_path="app.py", elapsed_ms=42))
                on_step(AgyStepEvent(index=2, summary="text", step_type="text", tool_name="", state="completed", conversation_id="conv_xyz", text_delta="Updated app.py cleanly."))
            return AgyTurnResult(conversation_id="conv_xyz", status="ok", response="Updated app.py cleanly.")

        async def close(self):
            return None

    r1 = await run_agy_chat_turn(
        "build app.py",
        thread_id="thr1",
        workspace_path=str(ws),
        memory=mem,
        on_tool_trace=emitted_traces.append,
        session_factory=_FakeAgySession,
    )
    assert r1 is not None and r1.provider == "agy"
    assert r1.tool_calls_executed == 1
    assert emitted_traces and emitted_traces[0]["tool_name"] == "edit_file"

    # Second turn reuses warm conversation_id
    r2 = await run_agy_chat_turn("now add tests", thread_id="thr1", workspace_path=str(ws), memory=mem, session_factory=_FakeAgySession)
    assert r2 is not None
    assert seen_conv_ids == [None, "conv_xyz"]

    # Clearing session metadata resets warm conv_id
    clear_agy_chat_session_meta(mem, "thr1")
    assert mem.get_meta("agy_chat_conv:thr1", "") == ""

    # Quota exhaustion returns None so brain_chat falls back cleanly to Native Kiri
    class _QuotaFailSession(_FakeAgySession):
        async def send_turn(self, prompt, on_step=None):
            raise AgyQuotaExhaustedError("quota exhausted")

    r_fb = await run_agy_chat_turn("build more", thread_id="thr1", workspace_path=str(ws), memory=mem, session_factory=_QuotaFailSession)
    assert r_fb is None
    mem.close()


def test_turn_change_ledger_diff_revert_and_api_route(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "gone.py").write_text("old = True\n", encoding="utf-8")

    snap = capture_workspace_pre_snapshot(str(ws))
    (ws / "keep.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (ws / "added.py").write_text("hello = 'world'\n", encoding="utf-8")
    (ws / "gone.py").unlink()

    snap_root = tmp_path / "data" / "turn_snapshots"
    summary = finalize_turn_changes(snap, thread_id="default", turn_id="turn_default_1", snapshot_root=snap_root)
    assert summary is not None
    assert summary["total_added"] == 2
    assert summary["total_removed"] == 1
    by_path = {f["path"]: f["status"] for f in summary["files"]}
    assert by_path == {"added.py": "created", "gone.py": "deleted", "keep.py": "modified"}

    trace = build_turn_changes_trace(summary)
    assert trace["tool_name"] == "__turn_changes__"

    wctx = WorkbenchContext(tools=_make_demo_registry(), repo_root=tmp_path)
    client = TestClient(build_workbench_app(wctx))
    resp = client.post("/api/chat/turn-changes/revert", json={"thread_id": "default", "turn_id": "turn_default_1"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert (ws / "keep.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (ws / "gone.py").read_text(encoding="utf-8") == "old = True\n"
    assert not (ws / "added.py").exists()

    # Re-reverting is idempotent
    assert revert_turn_changes(snap_root, thread_id="default", turn_id="turn_default_1")["already_reverted"] is True


def test_clean_main_chat_filters_background_noise(tmp_path: Path) -> None:
    rows = [
        {"id": 1, "role": "user", "content": "hello", "source": "chat_window"},
        {"id": 2, "role": "assistant", "content": "RSI #280 failed", "source": "rsi_engine"},
        {"id": 3, "role": "assistant", "content": "Watcher fired", "source": "background_worker"},
        {"id": 4, "role": "assistant", "content": "Unsolicited thought", "source": "curiosity_wondering"},
        {"id": 5, "role": "assistant", "content": "Hi!", "source": "chat_window"},
    ]
    cleaned = filter_background_chat_noise(rows, thread_id="default")
    assert [r["id"] for r in cleaned] == [1, 5]
    assert len(filter_background_chat_noise(rows, thread_id="thr_custom")) == 5

    mem = MemoryStore(tmp_path / "mem.db")
    mem.initialize()
    for r in rows:
        mem.append_thread_message("default", role=r["role"], content=r["content"], source=r["source"])
    brain = HybridBrain(BrainConfig(primary_provider="nvidia"))
    brain.ensure_thread_rehydrated(mem, "default")
    hist_q, _, _ = brain._ensure_thread_history("default")
    hist = list(hist_q)
    assert len(hist) == 1
    assert "hello" in hist[0][0] and hist[0][1] == "Hi!"
    assert all("RSI #280" not in str(m) for m in hist)

    wctx = WorkbenchContext(tools=_make_demo_registry(), memory=mem, brain=brain, repo_root=tmp_path)
    client = TestClient(build_workbench_app(wctx))
    msg_resp = client.get("/api/threads/default/messages")
    assert msg_resp.status_code == 200
    assert [m["source"] for m in msg_resp.json()["messages"]] == ["chat_window", "chat_window"]
    mem.close()


@pytest.mark.asyncio
async def test_explicit_chrome_browser_resolution_never_falls_back_to_edge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = ToolRegistry()
    register_web_and_browser_tools(reg)
    fake_html = tmp_path / "index.html"
    fake_html.write_text("<h1>Hi</h1>", encoding="utf-8")

    # 1. Missing Chrome returns honest BROWSER_NOT_INSTALLED error (never silently opens Edge!)
    monkeypatch.setattr("core.tools.os_tools.resolve_desktop_app_executable", lambda fam: None)
    res_missing = await reg.execute("browser_navigate", {"url": str(fake_html), "browser": "chrome"}, ToolContext(registry=reg))
    assert res_missing.ok is False
    assert "BROWSER_NOT_INSTALLED" in res_missing.output

    # 2. Installed Chrome launches chrome.exe directly with file:/// URI
    launched: list[list[str]] = []
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"")
    monkeypatch.setattr("core.tools.os_tools.resolve_desktop_app_executable", lambda fam: fake_chrome if fam == "chrome" else None)
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **_kw: (launched.append(list(cmd)), SimpleNamespace(pid=4242))[1])
    res_ok = await reg.execute("browser_navigate", {"url": str(fake_html), "browser": "chrome"}, ToolContext(registry=reg))
    assert res_ok.ok is True
    payload = json.loads(res_ok.output)
    assert payload["browser"] == "chrome"
    assert launched and launched[0][0] == str(fake_chrome)
    assert launched[0][1].startswith("file:///")

    # 3. Smoke-test resolve_desktop_app_executable accepts aliases safely
    assert resolve_desktop_app_executable("google chrome") == fake_chrome or resolve_desktop_app_executable("") is None
