from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

import core.personalities as personalities_mod

from core.brain import BrainContext, HybridBrain, parse_brain_response
from core.bus import Event, EventBus, Priority
from core.personalities import (
    DEFAULT_PERSONALITY,
    OUTFIT_PROFILES,
    PERSONALITY_PROFILES,
    PersonaSettings,
    compose_dynamic_system_prompt,
    compute_persona_signature,
)
from core.loader import PluginContext
from core.state import CompanionState
from core.tools.builtins import register_builtin_tools
from core.tools.registry import ToolContext, ToolRegistry
from plugins.rules.brain_chat import BrainChatRule


def test_dynamic_persona_outfit_fusion_and_no_roommate_bleed() -> None:
    brain = HybridBrain({"api_key_env": "TEST_KEY"})
    hashes: set[str] = set()
    for pid in PERSONALITY_PROFILES:
        ps = PersonaSettings(
            assistant_name="Kiri",
            user_name="Boss",
            user_honorific="Master",
            relationship_dynamic="devoted maid",
            persona_intensity="maximum",
            outfit_roleplay_strength="full",
            allow_emotes=True,
        )
        msgs = brain.build_messages(
            "hello",
            context=BrainContext(personality=pid, active_outfit="maid", persona_settings=ps),
        )
        prompt = str(msgs[0]["content"])
        hashes.add(hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        if pid != "normal":
            assert "dry-humored roommate" not in prompt.lower()
            assert "Master" in prompt
        assert "maid" in prompt.lower()

    # All 9 personalities produce distinct core prompts
    assert len(hashes) == len(PERSONALITY_PROFILES)

    # Outfit changes alter the fused prompt when outfit_roleplay_strength is enabled
    ps_outfit = PersonaSettings(outfit_roleplay_strength="full")
    p_maid = compose_dynamic_system_prompt(
        base_contract="You are a dry-humored roommate.",
        personality="yandere",
        outfit="maid",
        settings=ps_outfit,
    )
    p_office = compose_dynamic_system_prompt(
        base_contract="You are a dry-humored roommate.",
        personality="yandere",
        outfit="office",
        settings=ps_outfit,
    )
    assert p_maid != p_office
    assert "maid" in p_maid.lower()
    assert "office" in p_office.lower()

    # Verify all outfits exist in OUTFIT_PROFILES
    for oid in ("casual", "office", "maid", "school", "home", "furry", "casual_bust"):
        assert oid in OUTFIT_PROFILES


def test_prefix_cache_invariance_within_fixed_persona_and_history_tone_fencing() -> None:
    brain = HybridBrain({"api_key_env": "TEST_KEY"})
    ps = PersonaSettings(assistant_name="Kiri", persona_intensity="full", allow_emotes=False)
    ctx1 = BrainContext(personality="warm", active_outfit="school", persona_settings=ps)

    m1 = brain.build_messages("hey kiri", context=ctx1)
    brain._append_history_pair("hey kiri", "Glad to help!", "")
    m2 = brain.build_messages("help me code", context=ctx1)

    # Identical system prompt SHA-256 across turns while persona/outfit/settings stay fixed
    assert m1[0]["content"] == m2[0]["content"]

    # Switch personality -> History Tone Fence injected and system prompt updates
    ctx_switched = BrainContext(
        personality="concise",
        active_outfit="home",
        personality_switched=True,
        persona_settings=ps,
    )
    m3 = brain.build_messages("hello again", context=ctx_switched)
    assert m3[0]["content"] != m1[0]["content"]
    joined_history = "\n".join(str(msg.get("content", "")) for msg in m3[1:])
    assert "PERSONA" in joined_history.upper()


def test_only_manual_snark_lock_forces_grounded_not_auto_grounded_or_frustration() -> None:
    raw = json.dumps({"mood": "exasperated", "bubble": "Are you serious right now?", "delay_seconds": 0.4})

    # auto_grounded=True or frustration_active=True MUST NOT clamp mood to grounded
    p_auto = parse_brain_response(raw, snark_locked=False, auto_grounded=True, frustration_active=True)
    assert p_auto["mood"] == "exasperated"

    # Manual snark_locked=True MUST clamp mood to grounded
    p_manual = parse_brain_response(raw, snark_locked=True, auto_grounded=False, frustration_active=False)
    assert p_manual["mood"] == "grounded"

    state = CompanionState()
    state.set_auto_grounded(True, reason="distress_detected")
    assert state.is_grounded_locked() is False
    state.set_snark_lock(True, reason="manual_chill")
    assert state.is_grounded_locked() is True


@pytest.mark.asyncio
async def test_brain_chat_rule_passes_personality_outfit_and_settings_to_brain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(personalities_mod, "DEFAULT_PERSONA_SETTINGS_PATH", tmp_path / "persona_settings.json")
    monkeypatch.setenv("TEST_V3_KEY", "sk-test")
    seen_bodies: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content.decode("utf-8")))
        content = json.dumps({"mood": "smug", "bubble": "Yes, Master~", "delay_seconds": 0.3})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.set_personality("yandere")
    state.set_outfit("maid")
    state.set_persona_settings({"user_honorific": "Master", "persona_intensity": "maximum", "outfit_roleplay_strength": "full"})

    brain = HybridBrain(
        {
            "primary_provider": "gemini",
            "gemini_api_key_env": "TEST_V3_KEY",
            "gemini_fast_model": "gemini-flash-lite-latest",
            "gemini_agent_model": "gemini-2.5-flash",
        },
        transport=httpx.MockTransport(_handler),
    )
    reg = ToolRegistry()
    register_builtin_tools(reg)

    rule = BrainChatRule()
    await rule.start(
        PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.v3.persona"),
            state=state,
            brain=brain,
            tools=reg,
        )
    )
    unsub = bus.subscribe("user.quick_reply", rule.on_event, priority=Priority.HIGH)
    try:
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "say hi", "surface": "chat_window", "provenance": "user_explicit"},
                source="avatar_ws",
            )
        )
        await bus.drain()
        for _ in range(50):
            if seen_bodies:
                break
            await asyncio.sleep(0.02)
        assert len(seen_bodies) >= 1
        body = seen_bodies[-1]
        # Tiered routing: chat_window uses agent model
        assert body["model"] == "gemini-2.5-flash"
        sys_prompt = body["messages"][0]["content"]
        assert "yandere" in sys_prompt.lower() or "obsessive" in sys_prompt.lower() or "possessive" in sys_prompt.lower()
        assert "maid" in sys_prompt.lower()
        assert "Master" in sys_prompt
    finally:
        unsub()
        await rule.stop()
        state.detach()
        await brain.close()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_tiered_fast_vs_agent_model_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_TIER_KEY", "sk-tier")
    seen_models: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_models.append(str(body.get("model", "")))
        content = json.dumps({"mood": "chill", "bubble": "Quick quip.", "delay_seconds": 0.3})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    brain = HybridBrain(
        {
            "primary_provider": "gemini",
            "gemini_api_key_env": "TEST_TIER_KEY",
            "gemini_fast_model": "gemini-flash-lite-latest",
            "gemini_agent_model": "gemini-2.5-flash",
        },
        transport=httpx.MockTransport(_handler),
    )
    try:
        # 1. Autonomous ambient quip -> fast model
        await brain.generate_autonomous_quip(
            "idle_check",
            context=BrainContext(surface="bubble"),
        )
        assert seen_models[-1] == "gemini-flash-lite-latest"

        # 2. Chat window -> agent model
        await brain.respond("hello", context=BrainContext(surface="chat_window"))
        assert seen_models[-1] == "gemini-2.5-flash"

        # 3. Studio PersonaSettings override -> custom agent model
        ps_override = PersonaSettings(agent_model="gemini-2.5-pro")
        await brain.respond("deep question", context=BrainContext(surface="chat_window", persona_settings=ps_override))
        assert seen_models[-1] == "gemini-2.5-pro"
    finally:
        await brain.close()


@pytest.mark.asyncio
async def test_persona_configure_tool_updates_state_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(personalities_mod, "DEFAULT_PERSONA_SETTINGS_PATH", tmp_path / "persona_settings.json")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    changed_events: list[dict[str, Any]] = []
    bus.subscribe("state.persona_settings.set", lambda ev: changed_events.append(dict(ev.payload)))

    reg = ToolRegistry()
    register_builtin_tools(reg)
    ctx = ToolContext(state=state, bus=bus)

    res = await reg.execute(
        "persona_configure",
        {
            "personality": "yandere",
            "outfit": "office",
            "assistant_name": "Kiri-chan",
            "user_honorific": "Senpai",
            "persona_intensity": "maximum",
            "allow_emotes": True,
        },
        ctx,
    )
    await bus.drain()
    assert res.ok
    assert state.personality == "yandere"
    assert state.outfit == "office"
    assert state.persona_settings.assistant_name == "Kiri-chan"
    assert state.persona_settings.user_honorific == "Senpai"
    assert state.persona_settings.allow_emotes is True
    assert len(changed_events) >= 1
    state.detach()
    await bus.shutdown()
