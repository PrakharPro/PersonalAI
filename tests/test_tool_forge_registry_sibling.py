from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from core.tool_forge import (
    ToolForge,
    get_tool_forge as facade_get_tool_forge,
    register_forge_tools as facade_register_forge_tools,
)
from core.tools.forge_registry_sibling import (
    ensure_forge_registered,
    get_tool_forge,
    hot_register_forged_tool,
    register_forge_tools,
)
from core.tools.registry import ToolContext, ToolRegistry


def test_hot_register_forged_tool_sync_async_and_errors(tmp_path: Path) -> None:
    async def _run() -> None:
        reg = ToolRegistry()
        recorded: list[tuple[str, bool, float]] = []

        sync_path = tmp_path / "adder.py"
        sync_path.write_text(
            "def run(args, ctx):\n    return {'sum': int(args['a']) + int(args['b'])}\n",
            encoding="utf-8",
        )
        assert hot_register_forged_tool(
            reg,
            "adder",
            {"name": "forged_adder", "description": "Adds two integers", "tier": "READ_ONLY"},
            sync_path,
            on_invocation=lambda slug, ok, ms: recorded.append((slug, ok, ms)),
        )
        ctx = ToolContext(registry=reg)
        r1 = await reg.execute("forged_adder", {"a": 2, "b": 3}, ctx)
        r2 = await reg.execute("forged_adder", {"a": 10, "b": 25}, ctx)
        assert r1.ok and json.loads(r1.output)["sum"] == 5
        assert r2.ok and json.loads(r2.output)["sum"] == 35

        async_path = tmp_path / "shouter.py"
        async_path.write_text(
            "async def run(args, ctx):\n    return str(args['text']).upper()\n",
            encoding="utf-8",
        )
        assert hot_register_forged_tool(
            reg,
            "shouter",
            {"name": "forged_shouter", "description": "Uppercases text", "tier": "READ_ONLY"},
            async_path,
            on_invocation=lambda slug, ok, ms: recorded.append((slug, ok, ms)),
        )
        r3 = await reg.execute("forged_shouter", {"text": "kiri"}, ctx)
        assert r3.ok and json.loads(r3.output)["result"] == "KIRI"

        boom_path = tmp_path / "boom.py"
        boom_path.write_text(
            "def run(args, ctx):\n    raise ValueError('kaboom')\n",
            encoding="utf-8",
        )
        assert hot_register_forged_tool(
            reg,
            "boom",
            {"name": "forged_boom", "description": "Raises", "tier": "READ_ONLY"},
            boom_path,
            on_invocation=lambda slug, ok, ms: recorded.append((slug, ok, ms)),
        )
        r4 = await reg.execute("forged_boom", {}, ctx)
        assert not r4.ok and "kaboom" in r4.output

        assert len(recorded) == 4
        assert [(s, ok) for s, ok, _ in recorded] == [
            ("adder", True),
            ("adder", True),
            ("shouter", True),
            ("boom", False),
        ]
        assert not hot_register_forged_tool(
            reg,
            "missing",
            {"name": "forged_missing"},
            tmp_path / "does_not_exist.py",
        )

    asyncio.run(_run())


def test_ensure_forge_registered_idempotent(tmp_path: Path) -> None:
    reg = ToolRegistry()
    forge = ToolForge(reg, forged_dir=tmp_path / "forged")
    assert reg.get("forge_tool") is None

    res1 = ensure_forge_registered(forge, reg)
    assert res1 is forge
    assert reg.get("forge_tool") is not None
    assert reg.get("forge_manage") is not None

    res2 = ensure_forge_registered(forge, reg)
    assert res2 is forge
    assert forge.ensure_registered(reg) is forge


def test_register_forge_tools_crud_via_sibling_and_facade(tmp_path: Path) -> None:
    async def _run() -> None:
        reg = ToolRegistry()
        forge = ToolForge(reg, forged_dir=tmp_path / "forged_tools")
        bound = register_forge_tools(reg, forge)
        assert bound is forge
        ctx = ToolContext(registry=reg)

        r_forge = await reg.execute(
            "forge_tool",
            {
                "name": "word_count",
                "description": "Count words in text.",
                "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                "code": "def run(args, ctx):\n    return {'count': len(str(args['text']).split())}\n",
                "test_code": "assert run({'text': 'a b c'}, None)['count'] == 3\n",
                "tier": "READ_ONLY",
            },
            ctx,
        )
        assert r_forge.ok, r_forge.output
        assert reg.get("forged_word_count") is not None

        r_list = await reg.execute("forge_manage", {"action": "list"}, ctx)
        assert r_list.ok and json.loads(r_list.output)["count"] == 1

        r_insp = await reg.execute("forge_manage", {"action": "inspect", "name": "word_count"}, ctx)
        assert r_insp.ok and "def run" in json.loads(r_insp.output)["tool"]["code"]

        r_test = await reg.execute("forge_manage", {"action": "test", "name": "word_count"}, ctx)
        assert r_test.ok

        r_off = await reg.execute("forge_manage", {"action": "toggle", "name": "word_count", "enabled": False}, ctx)
        assert r_off.ok and reg.get("forged_word_count") is None

        r_on = await reg.execute("forge_manage", {"action": "toggle", "name": "word_count", "enabled": True}, ctx)
        assert r_on.ok and reg.get("forged_word_count") is not None

        r_bad = await reg.execute("forge_manage", {"action": "nope"}, ctx)
        assert not r_bad.ok

        r_del = await reg.execute("forge_manage", {"action": "delete", "name": "word_count"}, ctx)
        assert r_del.ok and reg.get("forged_word_count") is None

        reg2 = ToolRegistry()
        forge2 = ToolForge(reg2, forged_dir=tmp_path / "forged_facade")
        assert facade_register_forge_tools(reg2, forge2) is forge2
        assert reg2.get("forge_tool") is not None

    asyncio.run(_run())


def test_get_tool_forge_singleton_parity() -> None:
    f1 = facade_get_tool_forge()
    f2 = get_tool_forge()
    assert f1 is f2
    assert isinstance(f1, ToolForge)
