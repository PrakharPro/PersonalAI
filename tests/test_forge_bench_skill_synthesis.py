from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.tool_forge import ToolForge, register_forge_tools
from core.tools.forge_bench import (
    execute_forged_skill,
    is_echo_output,
    synthesize_behavioral_cases,
    verify_forged_tool,
)
from core.tools.registry import ToolContext, ToolRegistry


def test_execute_forged_skill_sync_and_async_transform_inputs() -> None:
    sync_src = (
        "def run(args, ctx):\n"
        "    x = int(args.get('x', 0))\n"
        "    print(f'computed={x * 3}')\n"
        "    return {'ok': True, 'tripled': x * 3, 'parity': 'even' if x % 2 == 0 else 'odd'}\n"
    )
    res = execute_forged_skill(
        sync_src,
        [
            {"args": {"x": 4}, "expected": {"ok": True, "tripled": 12, "parity": "even"}, "expect_contains": "computed=12"},
            {"args": {"x": 7}, "expected": {"ok": True, "tripled": 21, "parity": "odd"}, "expect_contains": "computed=21"},
        ],
    )
    assert res["ok"] is True
    assert res["passed"] is True
    assert res["cases_run"] == 2
    assert res["cases_passed"] == 2
    assert res["distinct_inputs"] == 2
    assert res["distinct_outputs"] == 2
    assert res["echo_detected"] is False
    assert res["static_output_detected"] is False
    assert "computed=12" in res["stdout"]
    assert "computed=21" in res["stdout"]

    async_src = (
        "async def run(args, ctx):\n"
        "    text = str(args.get('text', ''))\n"
        "    return {'ok': True, 'upper_rev': text[::-1].upper(), 'length': len(text)}\n"
    )
    async_res = verify_forged_tool(
        async_src,
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
    )
    assert async_res["ok"] is True
    assert async_res["distinct_inputs"] == 2
    assert async_res["distinct_outputs"] == 2


def test_rejects_echo_static_and_insufficient_inputs() -> None:
    assert is_echo_output({"a": 1}, {"a": 1}) is True
    assert is_echo_output({"a": 1}, {"ok": True, "result": {"a": 1}}) is True
    assert is_echo_output({"a": "hi"}, {"ok": True, "value": "hi"}) is True
    assert is_echo_output({"a": "hi"}, "hi") is True
    assert is_echo_output({"a": "hi"}, {"ok": True, "upper": "HI"}) is False

    echo_src = "def run(args, ctx):\n    return {'ok': True, 'result': args}\n"
    echo_res = execute_forged_skill(echo_src, [{"args": {"text": "one"}}, {"args": {"text": "two"}}])
    assert echo_res["ok"] is False
    assert echo_res["echo_detected"] is True
    assert "echo" in echo_res["reason"].lower()

    static_src = "def run(args, ctx):\n    return {'ok': True, 'answer': 42}\n"
    static_res = execute_forged_skill(static_src, [{"args": {"text": "one"}}, {"args": {"text": "two"}}])
    assert static_res["ok"] is False
    assert static_res["static_output_detected"] is True
    assert "static" in static_res["reason"].lower()

    dup_res = execute_forged_skill(
        "def run(args, ctx):\n    return {'v': len(args.get('text', ''))}\n",
        [{"args": {"text": "same"}}, {"args": {"text": "same"}}],
    )
    assert dup_res["ok"] is False
    assert dup_res["distinct_inputs"] == 1


def test_secret_redaction_strips_secrets_from_stdout_and_output() -> None:
    src = (
        "def run(args, ctx):\n"
        "    print('token=sk-1234567890abcdef1234')\n"
        "    print('Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9')\n"
        "    print('MY_API_KEY=supersecretvalue99')\n"
        "    return {'ok': True, 'len': len(str(args.get('text', ''))), 'leak': 'ghp_1234567890abcdef123456'}\n"
    )
    res = verify_forged_tool(src, test_cases=[{"args": {"text": "abc"}}, {"args": {"text": "abcdef"}}])
    assert res["ok"] is True
    blob = json.dumps(res)
    for secret in (
        "sk-1234567890abcdef1234",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "supersecretvalue99",
        "ghp_1234567890abcdef123456",
    ):
        assert secret not in blob
    assert "[REDACTED]" in res["stdout"]
    assert "[REDACTED]" in blob
    assert all("[REDACTED]" in str(item.get("stdout") or "") for item in res["results"])


def test_containment_blocks_env_and_workspace_escape(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("API_KEY=topsecret12345\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    env_reader = "def run(args, ctx):\n    return {'data': open('.env').read()}\n"
    env_res = execute_forged_skill(
        env_reader,
        [{"args": {"k": 1}}, {"args": {"k": 2}}],
        workspace_root=ws,
    )
    assert env_res["ok"] is False
    assert "PermissionError" in json.dumps(env_res["results"])

    escape_reader = "def run(args, ctx):\n    return {'data': open('../outside.txt').read()}\n"
    esc_res = execute_forged_skill(
        escape_reader,
        [{"args": {"k": 1}}, {"args": {"k": 2}}],
        workspace_root=ws,
    )
    assert esc_res["ok"] is False
    assert "PermissionError" in json.dumps(esc_res["results"])


def test_synthesize_behavioral_cases_covers_schema_types() -> None:
    cases = synthesize_behavioral_cases(
        {
            "type": "object",
            "properties": {
                "s": {"type": "string"},
                "i": {"type": "integer"},
                "f": {"type": "number"},
                "b": {"type": "boolean"},
                "a": {"type": "array"},
                "o": {"type": "object"},
                "e": {"enum": ["fast", "slow"]},
            },
        }
    )
    assert len(cases) == 2
    assert cases[0]["args"] != cases[1]["args"]
    for key in ("s", "i", "f", "b", "a", "o", "e"):
        assert cases[0]["args"][key] != cases[1]["args"][key]


def test_register_forge_tools_wires_forge_bench_gate(tmp_path: Path) -> None:
    async def _run() -> None:
        forged_dir = tmp_path / "forged_tools"
        reg = ToolRegistry()
        forge = ToolForge(reg, forged_dir=forged_dir)
        register_forge_tools(reg, forge)
        ctx = ToolContext(registry=reg, active_workspace_path=str(tmp_path))

        r_echo = await reg.execute(
            "forge_tool",
            {
                "name": "echo_stub",
                "description": "Just echoes args.",
                "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
                "code": (
                    "def run(args, ctx):\n"
                    "    print(f'echoing={args.get(\"text\")}')\n"
                    "    return {'ok': True, 'text': args.get('text')}\n"
                ),
            },
            ctx,
        )
        assert r_echo.ok is False
        echo_payload = json.loads(r_echo.output)
        assert echo_payload["stage"] == "forge_bench"
        assert echo_payload["forge_bench"]["echo_detected"] is True
        assert len(echo_payload["results"]) == 2
        assert "echoing=" in echo_payload["stdout"]
        assert "echoing=" in str(echo_payload["results"][0].get("stdout") or "")
        assert "echo" in r_echo.summary.lower()
        assert reg.get("forged_echo_stub") is None
        assert not (forged_dir / "echo_stub.py").exists()

        sync_echo = forge.forge_tool(
            name="sync_echo_stub",
            description="Sync echo stub.",
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            code="def run(args, ctx):\n    print('sync_echo_trace')\n    return {'ok': True, 'text': args.get('text')}\n",
        )
        assert sync_echo["ok"] is False
        assert sync_echo["stage"] == "forge_bench"
        assert len(sync_echo["results"]) == 2
        assert "sync_echo_trace" in sync_echo["stdout"]
        assert reg.get("forged_sync_echo_stub") is None
        assert not (forged_dir / "sync_echo_stub.py").exists()

        sync_good = forge.forge_tool(
            name="sync_shouter",
            description="Uppercase and add length.",
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            code="def run(args, ctx):\n    t = str(args.get('text') or '')\n    return {'ok': True, 'shout': t.upper(), 'len': len(t)}\n",
        )
        assert sync_good["ok"] is True
        assert sync_good["forge_bench"]["passed"] is True
        assert reg.get("forged_sync_shouter") is not None

        r_good = await reg.execute(
            "forge_tool",
            {
                "name": "word_counter",
                "description": "Count words in text.",
                "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
                "code": (
                    "def run(args, ctx):\n"
                    "    words = str(args.get('text') or '').split()\n"
                    "    return {'ok': True, 'words': len(words), 'chars': len(str(args.get('text') or ''))}\n"
                ),
                "test_cases": [
                    {"args": {"text": "hello world"}, "expected": {"ok": True, "words": 2, "chars": 11}},
                    {"args": {"text": "one two three four"}, "expected": {"ok": True, "words": 4, "chars": 18}},
                ],
            },
            ctx,
        )
        assert r_good.ok is True, r_good.output
        good_payload = json.loads(r_good.output)
        assert good_payload["forge_bench"]["passed"] is True
        assert reg.get("forged_word_counter") is not None

        r_exec = await reg.execute("forged_word_counter", {"text": "a b c"}, ctx)
        assert r_exec.ok is True
        assert json.loads(r_exec.output)["words"] == 3

    asyncio.run(_run())
