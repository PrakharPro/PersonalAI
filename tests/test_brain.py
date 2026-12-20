from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx
import pytest

from core.brain import (
    STATIC_SYSTEM_PROMPT,
    BrainConfig,
    BrainContext,
    HybridBrain,
)
from core.tools.registry import ToolContext, ToolRegistry

_EXPECTED_STATIC_SYSTEM_PROMPT_SHA256 = (
    "2e52e47e7f19bb7f2766d2168fef8f716aeb0dffe04f29a2a445e9f08611bcf5"
)


def _make_brain(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    *,
    local_fallback_policy: str = "never",
) -> HybridBrain:
    env_key = "TEST_BRAIN_FALLBACK_KEY"
    monkeypatch.setenv(env_key, "sk-test-fallback-key")
    cfg = BrainConfig(
        primary_provider="deepseek",
        api_key_env=env_key,
        local_fallback_policy=local_fallback_policy,
        deepseek_retry_429_attempts=0,
    )
    return HybridBrain(cfg, transport=httpx.MockTransport(handler))


def _chat_completion(
    content: Any,
    *,
    finish_reason: str = "stop",
    usage: dict[str, Any] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {"content": content},
            }
        ],
    }
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def test_static_system_prompt_prefix_cache_invariance(monkeypatch: pytest.MonkeyPatch) -> None:
    digest = hashlib.sha256(STATIC_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert len(digest) == 64
    assert "Kiri" in STATIC_SYSTEM_PROMPT

    brain = _make_brain(monkeypatch, lambda _req: _chat_completion("{}"))
    msgs1 = brain.build_messages("hello", context=BrainContext())
    msgs2 = brain.build_messages("another turn", context=BrainContext())
    assert msgs1[0] == {"role": "system", "content": STATIC_SYSTEM_PROMPT}
    assert msgs1[0]["content"] == msgs2[0]["content"]
    assert msgs1[0]["content"] is STATIC_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_normal_completion_respond_and_respond_with_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal_json = json.dumps(
        {
            "subvocal": "Easy check-in.",
            "mood": "copilot",
            "delay_seconds": 0.3,
            "bubble": "All systems nominal and ready.",
            "follow_up_mode": "tutor",
            "memory_candidate": None,
            "actions": [],
            "lookup": None,
        }
    )

    def _handler(_req: httpx.Request) -> httpx.Response:
        return _chat_completion(
            normal_json,
            usage={
                "prompt_tokens": 120,
                "completion_tokens": 24,
                "prompt_cache_hit_tokens": 96,
            },
        )

    brain = _make_brain(monkeypatch, _handler)
    try:
        r_direct = await brain.respond("status?", context=BrainContext())
        assert r_direct.provider == "deepseek"
        assert r_direct.mood == "copilot"
        assert r_direct.bubble == "All systems nominal and ready."
        assert r_direct.subvocal == "Easy check-in."
        assert r_direct.follow_up_mode == "tutor"
        assert r_direct.prompt_tokens == 120
        assert r_direct.completion_tokens == 24
        assert r_direct.cache_hit_tokens == 96
        assert r_direct.error_kind == ""

        reg = ToolRegistry()
        r_tools = await brain.respond_with_tools(
            "status?",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
        )
        assert r_tools.provider == "deepseek"
        assert r_tools.mood == "copilot"
        assert r_tools.bubble == "All systems nominal and ready."
        assert r_tools.error_kind == ""
    finally:
        await brain.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": "   \n\t  "}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": None}}]},
        {"choices": []},
        {},
    ],
)
async def test_blank_and_empty_completions_return_local_fallback(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    brain = _make_brain(monkeypatch, _handler)
    try:
        r_direct = await brain.respond("hey there", context=BrainContext())
        assert r_direct.provider == "local_fallback"
        assert r_direct.error_kind == "empty_content"
        assert r_direct.mood == "chill"
        assert r_direct.bubble.strip()
        assert "{" not in r_direct.bubble
        assert "unreachable" not in r_direct.bubble.lower()

        reg = ToolRegistry()
        r_tools = await brain.respond_with_tools(
            "hey there",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
        )
        assert r_tools.provider == "local_fallback"
        assert r_tools.error_kind == "empty_content"
        assert r_tools.mood == "chill"
        assert r_tools.bubble.strip()
        assert "{" not in r_tools.bubble
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_blank_streaming_sse_completion_returns_local_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sse_lines = [
        'data: {"choices":[{"delta":{"content":"   "}}]}\n\n',
        'data: {"choices":[{"finish_reason":"stop","delta":{}}]}\n\n',
        "data: [DONE]\n\n",
    ]

    def _sse_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(sse_lines).encode("utf-8"),
        )

    brain = _make_brain(monkeypatch, _sse_handler)
    try:
        reg = ToolRegistry()
        deltas: list[str] = []
        resp = await brain.respond_with_tools(
            "ping",
            context=BrainContext(surface="chat_window", stream_mode=True),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
            on_text_delta=deltas.append,
        )
        assert resp.provider == "local_fallback"
        assert resp.error_kind == "empty_content"
        assert resp.bubble.strip()
        assert resp.bubble != "Done."
        assert deltas == []
    finally:
        await brain.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_content",
    [
        "{",
        '{"mood": "chill"',
        '{"mood": "chill"}',
        '{"mood": "chill", "bubble": ""}',
        '{"mood": "chill", "bubble": "   "}',
        '{"mood": "chill", "bubble": null}',
        '```json\n{"mood": "chill", "bubble": ""}\n```',
        '{"mood": "chill", "bubble": "<|DSML|function_calls><|DSML|invoke name=\\"x\\"/></|DSML|function_calls>"}',
    ],
)
async def test_malformed_json_bubbles_return_local_fallback_without_raising(
    monkeypatch: pytest.MonkeyPatch,
    malformed_content: str,
) -> None:
    def _handler(_req: httpx.Request) -> httpx.Response:
        return _chat_completion(malformed_content)

    brain = _make_brain(monkeypatch, _handler)
    try:
        r_direct = await brain.respond("how's it going?", context=BrainContext())
        assert r_direct.provider == "local_fallback"
        assert r_direct.error_kind == "parse_error"
        assert r_direct.mood == "chill"
        assert r_direct.bubble.strip()
        assert not r_direct.bubble.lstrip().startswith("{")

        reg = ToolRegistry()
        r_tools = await brain.respond_with_tools(
            "how's it going?",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
        )
        assert r_tools.provider == "local_fallback"
        assert r_tools.error_kind == "parse_error"
        assert r_tools.mood == "chill"
        assert r_tools.bubble.strip()
        assert not r_tools.bubble.lstrip().startswith("{")
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_invalid_http_json_body_and_malformed_usage_handled_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. HTTP 200 with non-JSON body (e.g. proxy HTML error page) -> safe fallback
    brain_html = _make_brain(
        monkeypatch,
        lambda _req: httpx.Response(200, text="<html><body>Bad Gateway</body></html>"),
    )
    try:
        reg = ToolRegistry()
        r1 = await brain_html.respond("hello")
        assert r1.provider == "local_fallback"
        assert r1.error_kind == "parse_error"
        assert r1.bubble.strip()

        r2 = await brain_html.respond_with_tools(
            "hello",
            context=BrainContext(surface="chat_window"),
            registry=reg,
            tool_ctx=ToolContext(brain=brain_html, registry=reg),
        )
        assert r2.provider == "local_fallback"
        assert r2.error_kind == "parse_error"
        assert r2.bubble.strip()
    finally:
        await brain_html.close()

    # 2. Valid completion bubble with malformed non-numeric usage metadata -> still succeeds
    good_json = json.dumps({"mood": "chill", "delay_seconds": 0.2, "bubble": "Still works."})
    brain_usage = _make_brain(
        monkeypatch,
        lambda _req: _chat_completion(
            good_json,
            usage={"prompt_tokens": "NaN", "completion_tokens": {"bad": 1}, "prompt_cache_hit_tokens": None},
        ),
    )
    try:
        r_ok = await brain_usage.respond("check usage")
        assert r_ok.provider == "deepseek"
        assert r_ok.bubble == "Still works."
        assert r_ok.prompt_tokens == 0
        assert r_ok.completion_tokens == 0
        assert r_ok.cache_hit_tokens == 0
    finally:
        await brain_usage.close()


@pytest.mark.asyncio
async def test_snark_locked_grounded_fallback_on_empty_and_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        _chat_completion(""),
        _chat_completion('{"mood": "side_eye", "bubble": ""}'),
    ]
    idx = [0]

    def _handler(_req: httpx.Request) -> httpx.Response:
        resp = responses[min(idx[0], len(responses) - 1)]
        idx[0] += 1
        return resp

    brain = _make_brain(monkeypatch, _handler)
    try:
        locked_ctx = BrainContext(snark_locked=True)
        reg = ToolRegistry()

        r_empty = await brain.respond("rough day", context=locked_ctx)
        assert r_empty.provider == "local_fallback"
        assert r_empty.mood == "grounded"
        assert r_empty.bubble.strip()

        r_bad = await brain.respond_with_tools(
            "still stuck",
            context=locked_ctx,
            registry=reg,
            tool_ctx=ToolContext(brain=brain, registry=reg),
        )
        assert r_bad.provider == "local_fallback"
        assert r_bad.mood == "grounded"
        assert r_bad.error_kind == "parse_error"
        assert r_bad.bubble.strip()
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_ollama_non_object_or_malformed_json_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        if "/api/chat" in str(req.url):
            return httpx.Response(200, json=["unexpected", "list"])
        return _chat_completion('{"mood": "chill", "bubble": ""}')

    brain = _make_brain(monkeypatch, _handler, local_fallback_policy="emergency_only")
    try:
        resp = await brain.respond("hello")
        assert resp.provider == "local_fallback"
        assert resp.mood == "chill"
        assert resp.bubble.strip()
        assert "unreachable" not in resp.bubble.lower()
    finally:
        await brain.close()
