from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from core.brain import BrainConfig, HybridBrain, _is_loopback_url


class _FakeProc:
    def __init__(self, *, pid: int = -1, exit_code: int | None = None) -> None:
        self.pid = pid
        self.exit_code = exit_code
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.exit_code

    def terminate(self) -> None:
        self.terminated = True
        self.exit_code = 0

    def kill(self) -> None:
        self.killed = True
        self.exit_code = -9

    def wait(self, timeout: float | None = None) -> int | None:
        del timeout
        return self.exit_code


def _json_reply(bubble: str, mood: str = "chill") -> dict[str, Any]:
    return {
        "mood": mood,
        "delay_seconds": 0.1,
        "bubble": bubble,
        "follow_up_mode": "none",
        "memory_candidate": None,
        "actions": [],
        "lookup": None,
    }


async def test_ollama_not_started_on_init_or_cloud_turn_and_stops_on_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_ONDEMAND_KEY", "sk-cloud-test")
    launched: list[_FakeProc] = []
    server_up = [False]

    def _launcher(exe: str) -> _FakeProc:
        assert exe == "C:\\Fake\\ollama.exe"
        proc = _FakeProc()
        launched.append(proc)
        server_up[0] = True
        return proc

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "deepseek" in url:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(_json_reply("Cloud reply."))}}]},
            )
        if url.endswith("/api/tags"):
            if not server_up[0]:
                raise httpx.ConnectError("not running", request=request)
            return httpx.Response(200, json={"models": [{"name": "phi4-mini"}]})
        if url.endswith("/api/chat"):
            if not server_up[0]:
                raise httpx.ConnectError("not running", request=request)
            return httpx.Response(200, json={"message": {"content": json.dumps(_json_reply("Local reply."))}})
        raise AssertionError(f"Unexpected URL: {url}")

    brain = HybridBrain(
        BrainConfig(
            api_key_env="TEST_ONDEMAND_KEY",
            ollama_idle_shutdown_s=0.08,
            ollama_startup_timeout_s=2.0,
            privacy_mode=False,
            allow_local_in_privacy_mode=True,
        ),
        transport=httpx.MockTransport(_handler),
        ollama_launcher=_launcher,
        ollama_binary_finder=lambda _cfg: "C:\\Fake\\ollama.exe",
    )
    try:
        # 1. Init & cloud DeepSeek turn must NOT start Ollama
        assert launched == []
        cloud_resp = await brain.respond("hi cloud")
        assert cloud_resp.provider == "deepseek"
        assert launched == []
        assert brain.stats["ollama_auto_starts"] == 0

        # 2. Switch to privacy mode -> starts Ollama on demand
        brain.set_privacy_mode(True)
        local_resp = await brain.respond("hi local")
        assert local_resp.provider == "ollama"
        assert local_resp.bubble == "Local reply."
        assert len(launched) == 1
        assert brain.stats["ollama_auto_starts"] == 1
        assert launched[0].terminated is False

        # 3. Idle timeout automatically shuts down managed Ollama
        await asyncio.sleep(0.18)
        assert launched[0].terminated is True
        assert brain.stats["ollama_auto_stops"] == 1
        assert brain._ollama_proc is None
    finally:
        await brain.close()


async def test_ollama_stops_on_privacy_exit_and_close_and_reuses_external() -> None:
    launched: list[_FakeProc] = []
    server_up = [False]

    def _launcher(_exe: str) -> _FakeProc:
        proc = _FakeProc()
        launched.append(proc)
        server_up[0] = True
        return proc

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/api/tags"):
            if not server_up[0]:
                raise httpx.ConnectError("not running", request=request)
            return httpx.Response(200, json={"models": []})
        if url.endswith("/api/chat"):
            return httpx.Response(200, json={"message": {"content": json.dumps(_json_reply("Local ok."))}})
        raise AssertionError(f"Unexpected URL: {url}")

    # A. Switching out of privacy mode stops managed Ollama immediately
    brain_a = HybridBrain(
        BrainConfig(privacy_mode=True, allow_local_in_privacy_mode=True, ollama_idle_shutdown_s=60.0),
        transport=httpx.MockTransport(_handler),
        ollama_launcher=_launcher,
        ollama_binary_finder=lambda _cfg: "ollama.exe",
    )
    try:
        resp = await brain_a.respond("hello")
        assert resp.provider == "ollama"
        assert len(launched) == 1
        assert launched[0].terminated is False

        brain_a.set_privacy_mode(False)
        await asyncio.sleep(0.05)
        assert launched[0].terminated is True
        assert brain_a.stats["ollama_auto_stops"] == 1
    finally:
        await brain_a.close()

    # B. close() stops managed Ollama cleanly
    server_up[0] = False
    launched.clear()
    brain_b = HybridBrain(
        BrainConfig(privacy_mode=True, allow_local_in_privacy_mode=True, ollama_idle_shutdown_s=60.0),
        transport=httpx.MockTransport(_handler),
        ollama_launcher=_launcher,
        ollama_binary_finder=lambda _cfg: "ollama.exe",
    )
    resp_b = await brain_b.respond("hello again")
    assert resp_b.provider == "ollama"
    assert len(launched) == 1
    await brain_b.close()
    assert launched[0].terminated is True
    assert brain_b.stats["ollama_auto_stops"] == 1

    # C. Externally running Ollama is reused and NOT launched or stopped
    server_up[0] = True
    launched.clear()
    brain_ext = HybridBrain(
        BrainConfig(privacy_mode=True, allow_local_in_privacy_mode=True, ollama_idle_shutdown_s=0.05),
        transport=httpx.MockTransport(_handler),
        ollama_launcher=_launcher,
        ollama_binary_finder=lambda _cfg: "ollama.exe",
    )
    try:
        resp_ext = await brain_ext.respond("hello external")
        assert resp_ext.provider == "ollama"
        assert launched == []
        assert brain_ext.stats["ollama_auto_starts"] == 0
        await asyncio.sleep(0.08)
        assert brain_ext.stats["ollama_auto_stops"] == 0
    finally:
        await brain_ext.close()
        assert brain_ext.stats["ollama_auto_stops"] == 0


async def test_loopback_proxy_bypass_and_diagnostic_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _is_loopback_url("http://127.0.0.1:11434") is True
    assert _is_loopback_url("http://localhost:11434") is True
    assert _is_loopback_url("https://api.deepseek.com/v1/chat/completions") is False

    # Loopback Ollama client disables env proxy inheritance (trust_env=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:59999")
    real_brain = HybridBrain(BrainConfig(privacy_mode=True))
    try:
        client = real_brain._get_ollama_client()
        assert client._trust_env is False
    finally:
        await real_brain.close()

    # 1. Missing ollama.exe -> clear fallback message
    def _down_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    brain_missing = HybridBrain(
        BrainConfig(privacy_mode=True, allow_local_in_privacy_mode=True),
        transport=httpx.MockTransport(_down_handler),
        ollama_launcher=lambda _exe: _FakeProc(),
        ollama_binary_finder=lambda _cfg: None,
    )
    try:
        r_missing = await brain_missing.respond("hi")
        assert r_missing.provider == "local_fallback"
        assert "isn't installed" in r_missing.bubble.lower()
    finally:
        await brain_missing.close()

    # 2. Missing model (404) -> clear pull instruction
    def _404_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/api/tags"):
            return httpx.Response(200, json={"models": []})
        return httpx.Response(404, json={"error": "model 'phi4-mini' not found"}, request=request)

    brain_404 = HybridBrain(
        BrainConfig(privacy_mode=True, allow_local_in_privacy_mode=True, ollama_model="phi4-mini"),
        transport=httpx.MockTransport(_404_handler),
        ollama_launcher=lambda _exe: _FakeProc(),
        ollama_binary_finder=lambda _cfg: "ollama.exe",
    )
    try:
        r_404 = await brain_404.respond("hi")
        assert r_404.provider == "local_fallback"
        assert "ollama pull phi4-mini" in r_404.bubble
    finally:
        await brain_404.close()

    # 3. Timeout -> clear timeout message
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/api/tags"):
            return httpx.Response(200, json={"models": []})
        raise httpx.ReadTimeout("timed out", request=request)

    brain_to = HybridBrain(
        BrainConfig(privacy_mode=True, allow_local_in_privacy_mode=True, ollama_model="phi4-mini"),
        transport=httpx.MockTransport(_timeout_handler),
        ollama_launcher=lambda _exe: _FakeProc(),
        ollama_binary_finder=lambda _cfg: "ollama.exe",
    )
    try:
        r_to = await brain_to.respond("hi")
        assert r_to.provider == "local_fallback"
        assert "timed out" in r_to.bubble.lower()
    finally:
        await brain_to.close()
