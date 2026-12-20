from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.snapshots import CheckpointManager, register_snapshot_tools
from core.tool_forge import ToolForge, register_forge_tools
from core.tools.registry import ToolContext, ToolRegistry


# ---------------------------------------------------------------------------
# 1. ToolForge: Forge, Verify, Hot-Load, Telemetry, Restart Persistence, CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_forge_lifecycle_verification_persistence_and_manage(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    forge_events: list[dict[str, Any]] = []
    bus.subscribe("forge.tool.updated", lambda ev: forge_events.append(dict(ev.payload)))

    forged_dir = tmp_path / "forged_tools"
    reg = ToolRegistry()
    forge = ToolForge(reg, forged_dir=forged_dir, bus=bus)
    register_forge_tools(reg, forge)
    ctx = ToolContext(registry=reg, bus=bus)

    # 1) Failing self-test MUST reject broken tool cleanly without registering it
    bad_res = forge.forge_tool(
        name="broken_math",
        description="Broken tool",
        parameters={"type": "object", "properties": {"n": {"type": "integer"}}},
        code="def run(args, ctx):\n    return {'value': args['n'] + 1}\n",
        test_code="assert run({'n': 2}, None)['value'] == 999\n",
    )
    assert bad_res["ok"] is False
    assert bad_res["stage"] == "test"
    assert reg.get("forged_broken_math") is None
    assert not (forged_dir / "broken_math.py").exists()

    # 2) Forge a valid tool via the `forge_tool` tool itself -> live immediately!
    good_code = (
        "async def run(args, ctx):\n"
        "    text = str(args.get('text') or '')\n"
        "    return {'ok': True, 'reversed': text[::-1], 'length': len(text)}\n"
    )
    good_test = "out = asyncio.run(run({'text': 'kiri'}, None))\nassert out['reversed'] == 'irik'\n"
    r_forge = await reg.execute(
        "forge_tool",
        {
            "name": "str_reverser",
            "description": "Reverse any string and return its length.",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            "code": good_code,
            "test_code": good_test,
            "tier": "READ_ONLY",
        },
        ctx,
    )
    assert r_forge.ok, r_forge.output
    assert reg.get("forged_str_reverser") is not None

    # 3) Execute forged tool live with ZERO restart and verify telemetry increments
    r_exec = await reg.execute("forged_str_reverser", {"text": "apex"}, ctx)
    assert r_exec.ok, r_exec.output
    assert json.loads(r_exec.output)["reversed"] == "xepa"

    insp = forge.get_tool("str_reverser")
    assert insp is not None
    assert insp["call_count"] == 1
    assert insp["error_count"] == 0
    assert "async def run" in insp["code"]

    # 4) Fresh ToolForge + ToolRegistry restart -> load_all() restores persisted forged tool
    reg2 = ToolRegistry()
    forge2 = ToolForge(reg2, forged_dir=forged_dir)
    loaded = forge2.load_all()
    assert "forged_str_reverser" in loaded["loaded"]
    r_exec2 = await reg2.execute("forged_str_reverser", {"text": "boot"}, ToolContext())
    assert r_exec2.ok and json.loads(r_exec2.output)["reversed"] == "toob"

    # 5) forge_manage: list, inspect, test, toggle off/on, delete
    assert json.loads((await reg.execute("forge_manage", {"action": "list"}, ctx)).output)["count"] == 1
    assert (await reg.execute("forge_manage", {"action": "test", "name": "str_reverser"}, ctx)).ok

    r_off = await reg.execute("forge_manage", {"action": "toggle", "name": "str_reverser", "enabled": False}, ctx)
    assert r_off.ok
    assert reg.get("forged_str_reverser") is None

    r_on = await reg.execute("forge_manage", {"action": "toggle", "name": "str_reverser", "enabled": True}, ctx)
    assert r_on.ok
    assert reg.get("forged_str_reverser") is not None

    r_del = await reg.execute("forge_manage", {"action": "delete", "name": "str_reverser"}, ctx)
    assert r_del.ok
    assert reg.get("forged_str_reverser") is None
    assert not (forged_dir / "str_reverser.py").exists()

    await bus.drain()
    assert len(forge_events) >= 3
    await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. CheckpointManager: Content-Addressed Snapshots, Diff, Time-Travel Restore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkpoint_manager_dedup_diff_restore_and_tool(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    cp_events: list[str] = []
    bus.subscribe("checkpoint.created", lambda _ev: cp_events.append("created"))
    bus.subscribe("checkpoint.restored", lambda _ev: cp_events.append("restored"))

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (ws / "keep.txt").write_text("original\n", encoding="utf-8")
    # Skipped dirs must never be snapshotted or wiped
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "pkg.js").write_text("ignored", encoding="utf-8")

    store_dir = tmp_path / "checkpoints"
    mgr = CheckpointManager(store_dir=store_dir, bus=bus)
    reg = ToolRegistry()
    register_snapshot_tools(reg, mgr)
    ctx = ToolContext(active_workspace_path=str(ws), bus=bus)

    # 1) Create initial checkpoint via tool
    r_c1 = await reg.execute("checkpoint_manage", {"action": "create", "label": "clean baseline"}, ctx)
    assert r_c1.ok, r_c1.output
    cp1 = json.loads(r_c1.output)["checkpoint"]
    assert cp1["file_count"] == 2
    assert cp1["new_blobs"] == 2

    # Second identical snapshot deduplicates 100% of blobs
    c2 = mgr.create_checkpoint(ws, label="dup baseline")
    assert c2["ok"] and c2["checkpoint"]["new_blobs"] == 0

    # 2) Mutate workspace: modify app.py, delete keep.txt, add extra.py
    (ws / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    (ws / "keep.txt").unlink()
    (ws / "extra.py").write_text("ADDED = True\n", encoding="utf-8")

    # 3) Diff checkpoint against current disk
    r_diff = await reg.execute("checkpoint_manage", {"action": "diff", "checkpoint_id": cp1["id"]}, ctx)
    assert r_diff.ok, r_diff.output
    diff_data = json.loads(r_diff.output)
    assert diff_data["added"] == ["extra.py"]
    assert diff_data["modified"] == ["app.py"]
    assert diff_data["deleted"] == ["keep.txt"]
    assert "-VALUE = 1" in diff_data["unified_diff"]
    assert "+VALUE = 999" in diff_data["unified_diff"]

    # 4) Time-travel restore with automatic pre_restore safety backup
    r_rest = await reg.execute(
        "checkpoint_manage",
        {"action": "restore", "checkpoint_id": cp1["id"], "create_safety_backup": True},
        ctx,
    )
    assert r_rest.ok, r_rest.output
    rest_data = json.loads(r_rest.output)
    assert rest_data["safety_checkpoint_id"]
    assert (ws / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (ws / "keep.txt").read_text(encoding="utf-8") == "original\n"
    assert not (ws / "extra.py").exists()
    assert (ws / "node_modules" / "pkg.js").exists()

    # 5) Can even travel forward again using the auto-created pre_restore safety checkpoint!
    r_fwd = mgr.restore_checkpoint(rest_data["safety_checkpoint_id"], create_safety_backup=False)
    assert r_fwd["ok"] is True
    assert (ws / "app.py").read_text(encoding="utf-8") == "VALUE = 999\n"
    assert (ws / "extra.py").is_file()

    # 6) List & delete
    r_list = await reg.execute("checkpoint_manage", {"action": "list", "workspace_path": str(ws)}, ctx)
    assert r_list.ok and json.loads(r_list.output)["count"] == 3
    r_del = await reg.execute("checkpoint_manage", {"action": "delete", "checkpoint_id": c2["checkpoint"]["id"]}, ctx)
    assert r_del.ok

    await bus.drain()
    assert "created" in cp_events and "restored" in cp_events
    await bus.shutdown()
