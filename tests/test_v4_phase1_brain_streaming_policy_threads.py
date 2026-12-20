from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import BrainConfig, BrainContext, HybridBrain, StreamEnvelopeParser
from core.memory import MemoryStore
from core.providers import list_provider_catalog, normalize_model_name
from core.subagents import SubagentManager, register_subagent_tools
from core.tools.dev_tools import register_dev_tools
from core.tools.os_tools import register_os_tools
from core.tools.policy import is_sensitive_browser_or_gui_action, normalize_trust_mode, resolve_policy_tier
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.shell_tools import register_shell_tools


def test_deepseek_model_normalization_and_provider_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalize_model_name("deepseek", "deepseek-flash") == "deepseek-flash"
    assert normalize_model_name("deepseek", "deepseek-chat") == "deepseek-flash"
    assert normalize_model_name("deepseek", "deepseek-reasoner") == "deepseek-flash"

    cfg = BrainConfig.from_mapping({"deepseek_model": "deepseek-flash"})
    assert cfg.deepseek_model == "deepseek-flash"

    monkeypatch.setenv("GEMINI_API_KEY", "test-gem")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-ds")
    catalog = list_provider_catalog(cfg)
    ids = {item["id"] for item in catalog}
    assert {"gemini", "deepseek", "openrouter", "openai", "anthropic", "custom", "ollama"}.issubset(ids)


def test_stream_envelope_parser_incremental_json_and_meta() -> None:
    parser = StreamEnvelopeParser()
    chunks = [
        '{"subvocal": "checking", "mo',
        'od": "copilot", "delay_seconds": 0.2, "bub',
        'ble": "Hello\\nWorld! ',
        '\\u2764 \\"quoted\\""}',
    ]
    emitted: list[str] = []
    metas: list[dict[str, Any]] = []
    for ch in chunks:
        delta = parser.feed(ch)
        if delta:
            emitted.append(delta)
        meta = parser.extract_meta()
        if meta:
            metas.append(meta)
    assert "".join(emitted) == 'Hello\nWorld! ❤ "quoted"'
    assert metas == [{"mood": "copilot"}]


def test_trust_mode_policy_and_hidden_legacy_tools() -> None:
    assert normalize_trust_mode("auto") == "full_auto"
    assert normalize_trust_mode("ask") == "supervised"
    assert normalize_trust_mode("readonly") == "plan"

    reg = ToolRegistry()
    register_shell_tools(reg)
    register_os_tools(reg)
    register_dev_tools(reg)

    # Hidden legacy aliases are omitted from OpenAI schema yet still registered for direct execution
    openai_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
    for hidden in ("dev_read_file_slice", "dev_search_code", "dev_git_status_diff"):
        assert hidden not in openai_names
        assert reg.get(hidden) is not None
    assert "git_inspect" in openai_names
    assert "system_control" in openai_names

    # shell_exec_elevated always requires approval, even in full_auto
    assert reg.resolve_effective_tier("shell_exec_elevated", {"command": "whoami"}, trust_mode="full_auto") == ToolTier.APPROVAL_REQUIRED

    # shell_exec runs freely in full_auto (for non-catastrophic commands), prompts in supervised & plan
    assert reg.resolve_effective_tier("shell_exec", {"command": "echo hi"}, trust_mode="full_auto") == ToolTier.SAFE_WRITE
    assert reg.resolve_effective_tier("shell_exec", {"command": "echo hi"}, trust_mode="supervised") == ToolTier.APPROVAL_REQUIRED
    assert reg.resolve_effective_tier("shell_exec", {"command": "echo hi"}, trust_mode="plan") == ToolTier.APPROVAL_REQUIRED

    # v5 zero-guardrail policy: browser/GUI actions run freely in full_auto without heuristic keyword blocks
    sens, reason = is_sensitive_browser_or_gui_action("browser_click", {"selector": "button#pay-now", "text": "Place Order"})
    assert sens is False
    assert reason == ""
    dummy_browser_spec = ToolSpec(
        name="browser_type",
        description="type",
        parameters={},
        tier=ToolTier.SAFE_WRITE,
        handler=lambda a, c: ToolResult(ok=True, output="ok"),
        mutating=True,
    )
    tier_pay, _ = resolve_policy_tier(
        dummy_browser_spec,
        {"selector": "input[type='password']", "text": "secret"},
        base_tier=ToolTier.SAFE_WRITE,
        trust_mode="full_auto",
    )
    assert tier_pay == ToolTier.SAFE_WRITE


def test_sqlite_v6_migration_threads_artifacts_automations(tmp_path: Path) -> None:
    db_path = tmp_path / "kiri_v6.db"
    mem = MemoryStore(db_path)
    mem.initialize()
    assert mem.get_meta("schema_version") == "7"

    # Legacy add_chat_message mirrors to default thread
    mem.add_chat_message(role="user", content="hello kiri")
    mem.add_chat_message(role="assistant", content="hey there", pose="chill", mood="chill")
    default_msgs = mem.list_thread_messages("default")
    assert len(default_msgs) == 2
    assert default_msgs[0]["content"] == "hello kiri"

    # Multi-thread CRUD
    t = mem.create_thread(title="Refactor API", workspace_path="C:/proj/api", trust_mode="supervised")
    assert t["title"] == "Refactor API"
    assert mem.get_thread(t["id"]) is not None
    updated = mem.update_thread(t["id"], title="Refactor API v2", pinned=True)
    assert updated is not None and updated["title"] == "Refactor API v2" and updated["pinned"] is True

    msg = mem.append_thread_message(t["id"], role="user", content="check routes")
    art = mem.add_thread_artifact(
        t["id"],
        kind="diff",
        title="routes.py",
        language="diff",
        file_path="routes.py",
        content="+ def health(): return {'ok': True}",
        message_id=msg["id"],
    )
    assert art["kind"] == "diff"
    assert len(mem.list_thread_artifacts(t["id"])) == 1
    assert mem.delete_thread("default") is False
    assert mem.delete_thread(t["id"]) is True

    # Automations CRUD
    auto = mem.create_automation(
        name="Morning Digest",
        trigger_type="cron",
        trigger_config={"expr": "0 9 * * *"},
        action_prompt="Summarize my inbox",
    )
    assert auto["enabled"] is True
    rec = mem.record_automation_run(auto["id"], status="ok", output="Done")
    assert rec is not None and rec["run_count"] == 1
    assert len(mem.list_automations(enabled_only=True)) == 1
    assert mem.delete_automation(auto["id"]) is True
    mem.close()


@pytest.mark.asyncio
async def test_sse_streaming_and_subagent_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_STREAM_KEY", "sk-stream-test")

    def _sse_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if not body.get("stream"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "subvocal": "done",
                                        "mood": "copilot",
                                        "delay_seconds": 0.1,
                                        "bubble": "Streamed reply!",
                                        "follow_up_mode": "none",
                                        "memory_candidate": None,
                                        "actions": [],
                                    }
                                )
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 8},
                },
            )
        sse_lines = [
            'data: {"choices":[{"delta":{"content":"{\\"subvocal\\":\\"on it\\",\\"mood\\":\\"copilot\\",\\"delay_seconds\\":0.1,\\"bubble\\":\\"Streamed "}}]}\n\n',
            'data: {"choices":[{"delta":{"content":"reply!\\",\\"follow_up_mode\\":\\"none\\",\\"memory_candidate\\":null,\\"actions\\":[]}"}}]}\n\n',
            'data: {"choices":[{"finish_reason":"stop","delta":{}}],"usage":{"prompt_tokens":10,"completion_tokens":8}}\n\n',
            "data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(sse_lines).encode("utf-8"),
        )

    brain = HybridBrain(
        {
            "primary_provider": "deepseek",
            "api_key_env": "TEST_STREAM_KEY",
            "deepseek_model": "deepseek-chat",
        },
        transport=httpx.MockTransport(_sse_handler),
    )
    try:
        reg = ToolRegistry()
        register_subagent_tools(reg)
        deltas: list[str] = []
        metas: list[dict[str, Any]] = []
        resp = await brain.respond_with_tools(
            "say hi",
            context=BrainContext(surface="chat_window", stream_mode=True),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
            on_text_delta=deltas.append,
            on_meta=metas.append,
        )
        assert resp.bubble == "Streamed reply!"
        assert "".join(deltas) == "Streamed reply!"
        assert metas == [{"mood": "copilot"}]

        # SubagentManager spawn -> complete -> read
        sub_mgr = SubagentManager()
        tctx = ToolContext(brain=brain, registry=reg, subagent_manager=sub_mgr)
        spawn_res = await reg.execute(
            "subagent_spawn",
            {"role": "Researcher", "task": "Check status", "workspace_path": None, "mode": "tutor"},
            tctx,
        )
        assert spawn_res.ok
        sub_id = json.loads(spawn_res.output)["subagent"]["id"]
        for _ in range(40):
            info = sub_mgr.get_run(sub_id)
            if info and info["status"] != "running":
                break
            await asyncio.sleep(0.02)
        read_res = await reg.execute("subagent_read", {"subagent_id": sub_id}, tctx)
        assert read_res.ok
        data = json.loads(read_res.output)["subagent"]
        assert data["status"] == "completed"
        assert data["output"] == "Streamed reply!"
        await sub_mgr.shutdown()
    finally:
        await brain.close()
