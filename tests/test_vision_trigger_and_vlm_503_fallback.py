from __future__ import annotations

import asyncio
from typing import Any

import httpx

from core.brain import BrainConfig, BrainContext, HybridBrain
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from plugins.rules.brain_chat import classify_quick_reply


def test_file_paths_with_vision_or_see_do_not_trigger_screen_capture() -> None:
    prompt = (
        "Launch a parallel RSI campaign with rsi_run(max_upgrades=3) executing open rsi_backlog items "
        "#3, #4, and #5 in disjoint worktrees: (1) Speculative Key-2 Background Error Solver in "
        "core/steward.py + core/vision.py, (2) Workflow-to-Skill Auto-Crystallizer."
    )
    res = classify_quick_reply(prompt, include_vision_flag=False)
    assert res.needs_vision is False

    res_see_path = classify_quick_reply("Inspect src/see/handler.py and https://example.com/vision", False)
    assert res_see_path.needs_vision is False

    assert classify_quick_reply("/vision what is on this chart?", False).needs_vision is True
    assert classify_quick_reply("please run /see now", False).needs_vision is True
    assert classify_quick_reply("look at my screen right now", False).needs_vision is True
    assert classify_quick_reply("normal text", include_vision_flag=True).needs_vision is True


def test_vlm_503_safety_screening_retries_text_only(monkeypatch: Any) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-dummy-key")
    brain = HybridBrain(BrainConfig(primary_provider="nvidia"))
    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="dummy_tool",
            description="Dummy tool",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output="ok", summary="ok"),
        )
    )

    calls: list[list[dict[str, Any]]] = []

    async def fake_call_cloud_full(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        calls.append(messages)
        if len(calls) == 1:
            req = httpx.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions")
            resp = httpx.Response(
                503,
                request=req,
                text='{"error":{"message":"content safety screening is temporarily unavailable"}}',
            )
            raise httpx.HTTPStatusError("503", request=req, response=resp)
        return ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", "Recovered without image.", [], None, 10, 5, 0)

    brain._call_cloud_full = fake_call_cloud_full  # type: ignore[method-assign]
    out = asyncio.run(
        brain.respond_with_tools(
            "Launch RSI now",
            context=BrainContext(surface="chat_window", thread_id="t_vlm503"),
            registry=reg,
            tool_ctx=ToolContext(),
            image_b64="ZmFrZV9qcGVn",
        )
    )
    assert len(calls) == 2
    assert HybridBrain._messages_have_image_url(calls[0]) is True
    assert HybridBrain._messages_have_image_url(calls[1]) is False
    assert out.provider == "nvidia"
    assert "Recovered without image." in out.bubble
    assert out.used_vision is False
