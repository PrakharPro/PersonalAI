from __future__ import annotations

import json
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.brain import (
    AffectInferenceModulation,
    BrainConfig,
    BrainContext,
    BrainResponse,
    HybridBrain,
)
from core.memory import HashingEmbedder, MemoryStore
from core.self_model import build_static_capability_manifest
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.worker import BackgroundWorker, WorkerConfig

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _json_reply(bubble: str, mood: str = "chill") -> str:
    return json.dumps(
        {
            "subvocal": "quick check",
            "mood": mood,
            "delay_seconds": 0.4,
            "bubble": bubble,
            "follow_up_mode": "none",
            "memory_candidate": None,
            "actions": [],
            "lookup": None,
        }
    )


def test_plugins_toml_gemini_hydrogen_wiring_and_secret_hygiene(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toml_text = (PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8")
    assert "AQ." not in toml_text
    assert "sk-" not in toml_text
    assert "nvapi-" not in toml_text

    cfg = tomllib.loads(toml_text)
    brain_toml = cfg["brain"]
    assert brain_toml["primary_provider"] == "nvidia"
    assert brain_toml["backup_provider"] == "deepseek"
    assert brain_toml["critical_provider"] == "deepseek"
    assert brain_toml["nvidia_model"] == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert brain_toml["nvidia_api_key_env"] == "NVIDIA_API_KEY"
    assert brain_toml["gemini_model"] == "gemini-flash-lite-latest"
    assert brain_toml["gemini_api_key_env"] == "GEMINI_API_KEY"
    assert brain_toml["gemini_banter_reasoning_effort"] == "minimal"
    assert brain_toml["gemini_tutor_reasoning_effort"] == "high"
    assert brain_toml["gemini_debug_reasoning_effort"] == "medium"
    assert brain_toml["gemini_banter_timeout_s"] == 15.0
    assert brain_toml["api_key_env"] == "DEEPSEEK_API_KEY"
    assert brain_toml["deepseek_model"] == "deepseek-flash"
    assert brain_toml["deepseek_agent_model"] == "deepseek-flash"
    assert brain_toml["deepseek_deep_model"] == "deepseek-flash"

    parsed = BrainConfig.from_mapping(brain_toml, agent_cfg=cfg.get("agent"))
    assert parsed.primary_provider == "nvidia"
    assert parsed.backup_provider == "deepseek"
    assert parsed.critical_provider == "deepseek"
    assert parsed.nvidia_model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert parsed.deepseek_model == "deepseek-flash"
    assert parsed.deepseek_deep_model == "deepseek-flash"
    assert parsed.gemini_model == "gemini-flash-lite-latest"
    assert parsed.gemini_banter_reasoning_effort == "minimal"
    assert parsed.gemini_banter_timeout_s == 15.0

    fake_nv = "nvapi-FakeNvidiaSecretKey1234567890"
    fake_gem = "AQ.FakeGeminiSecretKey1234567890"
    fake_ds = "sk-fake-deepseek-secret-987654"
    monkeypatch.setenv("TEST_NV_HYG_KEY", fake_nv)
    monkeypatch.setenv("TEST_GEM_HYG_KEY", fake_gem)
    monkeypatch.setenv("TEST_DS_HYG_KEY", fake_ds)
    brain = HybridBrain(
        {
            **brain_toml,
            "nvidia_api_key_env": "TEST_NV_HYG_KEY",
            "gemini_api_key_env": "TEST_GEM_HYG_KEY",
            "api_key_env": "TEST_DS_HYG_KEY",
        }
    )
    assert fake_nv not in repr(brain)
    assert fake_gem not in repr(brain)
    assert fake_ds not in repr(brain)
    scrubbed = brain._scrub_secret(f"Bearer {fake_gem} nv={fake_nv} raw={fake_gem} ds={fake_ds}")
    assert fake_nv not in scrubbed
    assert fake_gem not in scrubbed
    assert fake_ds not in scrubbed

    manifest = build_static_capability_manifest(ToolRegistry(), cfg, ())
    assert "[CAPABILITIES]" in manifest
    assert fake_gem not in manifest
    assert fake_ds not in manifest


async def test_hydrogen_effort_tiering_vision_detail_and_cache_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_GEM_EFF_KEY", "AQ.TestHydrogenEffKey123456")
    monkeypatch.setenv("TEST_DS_EFF_KEY", "sk-test-ds-eff-backup")

    seen: list[tuple[str, dict[str, Any]]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen.append((str(req.url), body))
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": _json_reply("hydrogen ok")}}],
                "usage": {
                    "prompt_tokens": 3400,
                    "completion_tokens": 90,
                    "prompt_tokens_details": {"cached_tokens": 2500},
                },
            },
        )

    brain = HybridBrain(
        {
            "primary_provider": "gemini",
            "backup_provider": "deepseek",
            "gemini_api_key_env": "TEST_GEM_EFF_KEY",
            "api_key_env": "TEST_DS_EFF_KEY",
            "gemini_model": "gemini-4-hydrogen",
            "gemini_banter_reasoning_effort": "low",
            "gemini_vision_detail": "auto",
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. Banter turn -> effort='low', unlimited output (no artificial brevity cap), detail='low'
        mod = AffectInferenceModulation(temperature=0.62, top_p=0.88, brevity_cap_tokens=None)
        r_banter = await brain.respond(
            "hey kiri",
            context=BrainContext(affect_modulation=mod),
            mode="banter",
            image_b64="AAAA",
        )
        assert r_banter.provider == "gemini"
        assert r_banter.model == "gemini-4-hydrogen"
        assert r_banter.cache_hit_tokens == 2500
        assert r_banter.reasoning_effort_used == "low"
        url0, body0 = seen[0]
        assert "generativelanguage.googleapis.com" in url0
        assert body0["model"] == "gemini-4-hydrogen"
        assert body0["reasoning_effort"] == "low"
        assert "max_tokens" not in body0
        assert body0["temperature"] == pytest.approx(0.62)
        assert body0["top_p"] == pytest.approx(0.88)
        assert body0["messages"][-1]["content"][1]["image_url"]["detail"] == "low"

        # 2. Tutor turn with image -> effort='high', detail='high'
        r_tutor = await brain.respond(
            "debug this race condition",
            context=BrainContext(),
            mode="tutor",
            image_b64="BBBB",
        )
        assert r_tutor.provider == "gemini"
        assert r_tutor.reasoning_effort_used == "high"
        _, body1 = seen[1]
        assert body1["reasoning_effort"] == "high"
        assert body1["messages"][-1]["content"][1]["image_url"]["detail"] == "high"
        assert brain.stats["gemini_calls"] == 2
        assert brain.stats["deepseek_calls"] == 0
        assert brain.stats["cache_hit_tokens"] == 5000
    finally:
        await brain.close()


async def test_hydrogen_thought_signature_preserved_and_mid_loop_failover_to_deepseek(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_GEM_SIG_KEY", "AQ.TestHydrogenSigKey123456")
    monkeypatch.setenv("TEST_DS_SIG_KEY", "sk-test-ds-sig-backup")

    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="ping_probe",
            description="Return ok",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=lambda _a, _c: ToolResult(ok=True, output='{"pong": true}'),
        )
    )

    seen_reqs: list[tuple[str, dict[str, Any]]] = []
    fail_step2_gemini = [False]

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        body = json.loads(req.content.decode("utf-8"))
        seen_reqs.append((url, body))
        has_tool_result = any(m.get("role") == "tool" for m in body["messages"])

        if "generativelanguage.googleapis.com" in url:
            if not has_tool_result:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_gem_1",
                                            "type": "function",
                                            "function": {"name": "ping_probe", "arguments": "{}"},
                                            "extra_content": {"google": {"thought_signature": "sig-xyz-999"}},
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                )
            if fail_step2_gemini[0]:
                return httpx.Response(503, json={"error": {"code": 503, "message": "high demand"}})
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": _json_reply("gemini tool done")}}]},
            )

        # DeepSeek backup handler
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": _json_reply("deepseek took over")}}]},
        )

    brain = HybridBrain(
        {
            "primary_provider": "gemini",
            "backup_provider": "deepseek",
            "gemini_api_key_env": "TEST_GEM_SIG_KEY",
            "api_key_env": "TEST_DS_SIG_KEY",
            "gemini_retry_429_attempts": 0,
            "gemini_cooldown_s": 0.0,
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        # Case A: Full 2-step tool loop on Gemini preserves extra_content.google.thought_signature
        r_gem = await brain.respond_with_tools(
            "run ping_probe",
            context=BrainContext(),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
        )
        assert r_gem.provider == "gemini"
        assert r_gem.tool_calls_executed == 1
        assert r_gem.bubble == "gemini tool done"
        gem_step2_msgs = seen_reqs[1][1]["messages"]
        asst_tc_msg = next(m for m in gem_step2_msgs if m.get("role") == "assistant" and m.get("tool_calls"))
        assert asst_tc_msg["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig-xyz-999"}}

        # Case B: Step 1 on Gemini succeeds, Step 2 hits 503 -> DeepSeek backup takes over cleanly with extra_content stripped
        seen_reqs.clear()
        fail_step2_gemini[0] = True
        r_failover = await brain.respond_with_tools(
            "run ping_probe again",
            context=BrainContext(),
            registry=reg,
            tool_ctx=ToolContext(brain=brain),
        )
        assert r_failover.provider == "deepseek"
        assert r_failover.model == "deepseek-flash"
        assert r_failover.bubble == "deepseek took over"
        assert brain.stats["provider_failovers"] == 1
        ds_url, ds_body = seen_reqs[-1]
        assert "api.deepseek.com" in ds_url
        ds_asst_tc = next(m for m in ds_body["messages"] if m.get("role") == "assistant" and m.get("tool_calls"))
        assert "extra_content" not in ds_asst_tc["tool_calls"][0]
    finally:
        await brain.close()


async def test_circuit_breaker_cooldown_and_recovery_plus_json_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_GEM_CB_KEY", "AQ.TestHydrogenCbKey123456")
    monkeypatch.setenv("TEST_DS_CB_KEY", "sk-test-ds-cb-backup")

    now_mono = [100.0]
    gem_status = [503]
    calls_by_host: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "generativelanguage.googleapis.com" in url:
            calls_by_host.append("gemini")
            if gem_status[0] != 200:
                return httpx.Response(gem_status[0], json={"error": {"code": gem_status[0], "message": "down"}})
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": _json_reply("gemini back")}}]},
            )
        calls_by_host.append("deepseek")
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": _json_reply("deepseek backup")}}]},
        )

    async def _no_sleep(_s: float) -> None:
        return None

    brain = HybridBrain(
        {
            "primary_provider": "gemini",
            "backup_provider": "deepseek",
            "gemini_api_key_env": "TEST_GEM_CB_KEY",
            "api_key_env": "TEST_DS_CB_KEY",
            "gemini_retry_429_attempts": 1,
            "gemini_cooldown_s": 45.0,
            "gemini_hard_cooldown_s": 300.0,
        },
        transport=httpx.MockTransport(_handler),
        sleep_fn=_no_sleep,
        monotonic_clock=lambda: now_mono[0],
    )
    try:
        # Turn 1: Gemini 503 (retries once) -> fails over to DeepSeek & opens 45s cooldown
        r1 = await brain.respond("turn 1")
        assert r1.provider == "deepseek"
        assert r1.bubble == "deepseek backup"
        assert brain.stats["gemini_retries"] == 1
        assert brain.stats["gemini_failures"] == 1
        assert brain.stats["provider_failovers"] == 1
        assert calls_by_host == ["gemini", "gemini", "deepseek"]

        # Turn 2 (+10s, inside cooldown): skips Gemini completely, hits DeepSeek directly
        now_mono[0] = 110.0
        calls_by_host.clear()
        r2 = await brain.respond("turn 2")
        assert r2.provider == "deepseek"
        assert calls_by_host == ["deepseek"]
        assert brain.stats["gemini_cooldown_skips"] == 1

        # Turn 3 (+50s, cooldown expired): probes Gemini again, recovers!
        now_mono[0] = 150.0
        gem_status[0] = 200
        calls_by_host.clear()
        r3 = await brain.respond("turn 3")
        assert r3.provider == "gemini"
        assert r3.bubble == "gemini back"
        assert calls_by_host == ["gemini"]

        # Turn 4: call_deepseek_json on Gemini 402 -> applies 300s hard cooldown & fails over to DeepSeek
        gem_status[0] = 402
        calls_by_host.clear()
        j_res = await brain.call_deepseek_json(
            [{"role": "user", "content": "Return JSON"}],
            reasoning_effort="none",
            max_tokens=180,
        )
        assert j_res["provider"] == "deepseek"
        assert j_res["data"]["bubble"] == "deepseek backup"
        assert calls_by_host == ["gemini", "deepseek"]

        # Turn 5 (+100s, still within 300s hard cooldown): skips Gemini
        now_mono[0] = 250.0
        calls_by_host.clear()
        r5 = await brain.respond("turn 5")
        assert r5.provider == "deepseek"
        assert calls_by_host == ["deepseek"]
    finally:
        await brain.close()


async def test_background_worker_accepts_gemini_provider(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "wrk_gem.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        now_utc = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
        job = mem.enqueue_job("episodic_digest", priority="now", now=now_utc)

        class _FakeGeminiBrain:
            privacy_mode = False

            async def respond_with_tools(self, *_args: Any, **_kwargs: Any) -> BrainResponse:
                return BrainResponse(
                    mood="copilot",
                    delay_seconds=0.1,
                    bubble="# Daily Digest\nGemini Hydrogen completed the audit cleanly.",
                    follow_up_mode="none",
                    provider="gemini",
                    model="gemini-4-hydrogen",
                    raw_provider="gemini",
                    raw_model="gemini-4-hydrogen",
                    finish_reason="stop",
                    prompt_tokens=1200,
                    completion_tokens=80,
                    cache_hit_tokens=900,
                )

        worker = BackgroundWorker(
            memory=mem,
            brain=_FakeGeminiBrain(),
            registry=ToolRegistry(),
            config=WorkerConfig(enabled=True),
            now_utc_provider=lambda: now_utc,
        )
        status = await worker.process_one_due_job()
        assert status == "processed"
        done = mem.get_job(int(job["id"]))
        assert done is not None
        assert done["status"] == "completed"
        assert "Gemini Hydrogen completed" in str(done.get("result_markdown", ""))
    finally:
        mem.close()


async def test_flash_lite_minimal_effort_and_banter_timeout_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_GEM_FAST_KEY", "AQ.TestFlashLiteFastKey123456")
    monkeypatch.setenv("TEST_DS_FAST_KEY", "sk-test-ds-fast-backup")

    seen_timeouts: list[float] = []
    seen_bodies: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_timeouts.append(float(req.extensions.get("timeout", {}).get("read", 0.0) or 0.0))
        seen_bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": _json_reply("fast ok")}}]},
        )

    brain = HybridBrain(
        {
            "primary_provider": "gemini",
            "backup_provider": "deepseek",
            "gemini_api_key_env": "TEST_GEM_FAST_KEY",
            "api_key_env": "TEST_DS_FAST_KEY",
            "gemini_model": "gemini-flash-lite-latest",
            "gemini_banter_reasoning_effort": "minimal",
            "gemini_banter_timeout_s": 12.0,
            "chat_timeout_s": 120.0,
            "tutor_timeout_s": 120.0,
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        mod = AffectInferenceModulation(temperature=0.7, top_p=0.9, brevity_cap_tokens=None)
        r_banter = await brain.respond(
            "hey",
            context=BrainContext(surface="bubble", affect_modulation=mod),
            mode="banter",
        )
        assert r_banter.provider == "gemini"
        assert r_banter.model == "gemini-flash-lite-latest"
        assert r_banter.reasoning_effort_used == "minimal"
        assert seen_bodies[0]["reasoning_effort"] == "minimal"
        assert "max_tokens" not in seen_bodies[0]
        assert seen_timeouts[0] == pytest.approx(12.0)

        # Chat-window banter still respects gemini_banter_timeout_s instead of 120s
        await brain.respond("hey in chat", context=BrainContext(surface="chat_window"), mode="banter")
        assert seen_timeouts[1] == pytest.approx(12.0)

        # Tutor mode gets full tutor_timeout_s=120s and effort=high
        await brain.respond("explain lifetimes", context=BrainContext(surface="chat_window"), mode="tutor")
        assert seen_bodies[2]["reasoning_effort"] == "high"
        assert seen_timeouts[2] == pytest.approx(120.0)
    finally:
        await brain.close()
