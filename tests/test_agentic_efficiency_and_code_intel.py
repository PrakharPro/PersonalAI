from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

import httpx
import pytest

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.bus import Event, EventBus
from core.subagents import SubagentManager, register_subagent_tools
from core.tools.code_intel_tools import register_code_intel_tools
from core.tools.fs_tools import register_fs_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.todo_tools import TodoStore, register_todo_tools


async def test_brain_parallel_readonly_tools_and_midturn_compaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_AGENTIC_KEY", "sk-agentic-test")
    reg = ToolRegistry()
    call_times: list[tuple[str, float, float]] = []

    async def _slow_ro(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        t0 = time.monotonic()
        await asyncio.sleep(0.12)
        t1 = time.monotonic()
        tag = str(args.get("tag", ""))
        call_times.append((tag, t0, t1))
        return ToolResult(ok=True, output=json.dumps({"tag": tag, "blob": "X" * 100}), summary=f"ro {tag}")

    reg.register(
        ToolSpec(
            name="slow_ro_probe",
            description="Read-only probe",
            parameters={"type": "object", "properties": {"tag": {"type": "string"}}},
            tier=ToolTier.READ_ONLY,
            handler=_slow_ro,
            mutating=False,
        )
    )

    turn = [0]

    def _handler(_req: httpx.Request) -> httpx.Response:
        turn[0] += 1
        if turn[0] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {"id": "c1", "type": "function", "function": {"name": "slow_ro_probe", "arguments": '{"tag":"a"}'}},
                                    {"id": "c2", "type": "function", "function": {"name": "slow_ro_probe", "arguments": '{"tag":"b"}'}},
                                    {"id": "c3", "type": "function", "function": {"name": "slow_ro_probe", "arguments": '{"tag":"c"}'}},
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"bubble": "All 3 done.", "mood": "chill"})}}]},
        )

    prompt_before = STATIC_SYSTEM_PROMPT
    brain = HybridBrain({"api_key_env": "TEST_AGENTIC_KEY"}, transport=httpx.MockTransport(_handler))
    try:
        t_start = time.monotonic()
        res = await brain.respond_with_tools(
            "run 3 probes",
            context=BrainContext(),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
            is_user_reply=True,
        )
        elapsed = time.monotonic() - t_start
        assert res.bubble == "All 3 done."
        assert len(call_times) == 3
        # 3 x 0.12s in parallel should finish well under sequential 0.36s
        assert elapsed < 0.30, f"Expected parallel read-only tool execution, took {elapsed:.3f}s"
        assert STATIC_SYSTEM_PROMPT == prompt_before

        # Mid-turn context compaction & spillover
        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "go"},
        ]
        for i in range(6):
            msgs.append({"role": "tool", "tool_call_id": f"tc_{i}", "content": f"BIG_OUTPUT_{i}_" + ("Z" * 8000)})
        compacted = brain._compact_stale_tool_messages(msgs, max_total_tool_chars=12000, keep_recent_tool_msgs=2, spillover_dir=tmp_path / "spill")
        assert compacted >= 1
        # Oldest tool messages compacted with spillover reference; newest 2 kept intact
        assert "compacted" in msgs[2]["content"].lower() or "spillover" in msgs[2]["content"].lower()
        assert "BIG_OUTPUT_5_" in msgs[-1]["content"]
        assert any((tmp_path / "spill").glob("*.txt"))
    finally:
        await brain.close()


async def test_fs_multi_edit_and_fs_apply_patch_with_syntax_rollback(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_fs_tools(reg)
    target = tmp_path / "sample.py"
    target.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")
    ctx = ToolContext()

    # Valid atomic multi-edit
    res_ok = await reg.execute(
        "fs_multi_edit",
        {
            "path": str(target),
            "edits": [
                {"target": "alpha = 1", "replacement": "alpha = 10"},
                {"target": "gamma = 3", "replacement": "gamma = 30"},
            ],
        },
        ctx,
        approved=True,
    )
    assert res_ok.ok is True
    assert target.read_text(encoding="utf-8") == "alpha = 10\nbeta = 2\ngamma = 30\n"

    # Atomic rollback: if any hunk fails validation, zero hunks are written
    res_bad = await reg.execute(
        "fs_multi_edit",
        {
            "path": str(target),
            "edits": [
                {"target": "beta = 2", "replacement": "beta = 999"},
                {"target": "NONEXISTENT_SENTINEL", "replacement": "nope"},
            ],
        },
        ctx,
        approved=True,
    )
    assert res_bad.ok is False
    assert target.read_text(encoding="utf-8") == "alpha = 10\nbeta = 2\ngamma = 30\n"

    # Unified diff patch via fs_apply_patch
    patch_text = (
        "--- a/sample.py\n"
        "+++ b/sample.py\n"
        "@@ -1,3 +1,3 @@\n"
        " alpha = 10\n"
        "-beta = 2\n"
        "+beta = 20\n"
        " gamma = 30\n"
    )
    res_patch = await reg.execute("fs_apply_patch", {"path": str(target), "patch": patch_text}, ctx, approved=True)
    assert res_patch.ok is True
    assert target.read_text(encoding="utf-8") == "alpha = 10\nbeta = 20\ngamma = 30\n"


async def test_code_intel_todo_and_subagent_fanout_wait(tmp_path: Path) -> None:
    # Prepare small Python module + test
    (tmp_path / "calc.py").write_text(
        "class Adder:\n    def add(self, x: int, y: int) -> int:\n        return x + y\n\n"
        "def helper() -> int:\n    return Adder().add(1, 2)\n",
        encoding="utf-8",
    )
    (tmp_path / "test_calc.py").write_text(
        "from calc import helper\ndef test_helper():\n    assert helper() == 3\n",
        encoding="utf-8",
    )

    reg = ToolRegistry()
    register_code_intel_tools(reg)
    register_todo_tools(reg)
    register_subagent_tools(reg)

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    todo_events: list[Event] = []
    bus.subscribe("agent.todos.updated", lambda ev: todo_events.append(ev))

    ctx = ToolContext(bus=bus, thread_id="thread_ci")

    # 1. code_search
    s_res = await reg.execute("code_search", {"pattern": "def helper", "path": str(tmp_path)}, ctx)
    assert s_res.ok is True
    s_data = json.loads(s_res.output)
    assert s_data["count"] >= 1
    assert any("calc.py" in str(m.get("rel_path") or m.get("file") or "") for m in s_data["hits"])

    # 2. code_symbols (outline + definition + references)
    sym_out = await reg.execute("code_symbols", {"mode": "outline", "path": str(tmp_path / "calc.py")}, ctx)
    assert sym_out.ok is True
    names = [item["name"] for item in json.loads(sym_out.output)["symbols"]]
    assert "Adder" in names and "helper" in names

    sym_def = await reg.execute("code_symbols", {"mode": "definition", "symbol": "helper", "path": str(tmp_path)}, ctx)
    assert sym_def.ok is True
    assert json.loads(sym_def.output)["count"] >= 1

    # 3. code_diagnostics
    diag_res = await reg.execute(
        "code_diagnostics",
        {"paths": [str(tmp_path / "calc.py")], "run_tests": True, "test_targets": [str(tmp_path / "test_calc.py")]},
        ctx,
    )
    assert diag_res.ok is True
    diag_data = json.loads(diag_res.output)
    assert diag_data["ok"] is True

    # 4. todo_manage
    t_res = await reg.execute(
        "todo_manage",
        {
            "action": "set",
            "items": [
                {"id": "1", "title": "Inspect code", "status": "completed"},
                {"id": "2", "title": "Run tests", "status": "in_progress"},
            ],
        },
        ctx,
    )
    assert t_res.ok is True
    await bus.drain()
    assert len(todo_events) == 1
    assert len(todo_events[0].payload["items"]) == 2

    # 5. subagent_fanout + subagent_wait (zero-polling Event wakeup)
    mgr = SubagentManager()

    async def _fast_brain_respond(*_a: Any, **_kw: Any) -> Any:
        await asyncio.sleep(0.03)
        return type("_Resp", (), {"bubble": "subagent done", "tool_calls_executed": 1, "provider": "deepseek", "model": "deepseek-chat", "error": None})()

    stub_brain = type("_StubBrain", (), {"respond_with_tools": _fast_brain_respond})()
    sub_ctx = ToolContext(bus=bus, brain=stub_brain, registry=reg, state=type("_S", (), {"subagent_manager": mgr})(), thread_id="thread_ci")
    fan = await reg.execute(
        "subagent_fanout",
        {
            "tasks": [
                {"role": "Researcher A", "task": "Check A"},
                {"role": "Researcher B", "task": "Check B"},
            ]
        },
        sub_ctx,
    )
    assert fan.ok is True
    fan_data = json.loads(fan.output)
    run_ids = [r["id"] for r in fan_data["subagents"]]
    assert len(run_ids) == 2
    assert all(r["status"] == "completed" for r in fan_data["subagents"])

    waited = await reg.execute("subagent_wait", {"subagent_ids": run_ids, "timeout_s": 5.0}, sub_ctx)
    assert waited.ok is True
    w_data = json.loads(waited.output)
    assert all(r["status"] == "completed" for r in w_data["subagents"])
    await mgr.shutdown()
