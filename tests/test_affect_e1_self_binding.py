from __future__ import annotations

import asyncio
import hashlib
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

import main as app_main
from core.affect import KiriAffectEngine
from core.brain import (
    STATIC_SYSTEM_PROMPT,
    BrainContext,
    BrainResponse,
    HybridBrain,
    parse_brain_response,
)
from core.memory import HashingEmbedder, MemoryStore
from core.self_model import build_static_capability_manifest
from core.somatic import BANNED_EMOTION_LABELS_RE, SomaticTransducer
from core.state import CompanionState, KiriStateVector
from core.tools.builtins import register_builtin_tools
from core.tools.registry import ToolRegistry


def test_companion_state_affect_engine_sync_and_48h_rehydration() -> None:
    base_ts = 1_797_400_000.0
    wall = [base_ts]
    state = CompanionState(wall_clock=lambda: wall[0])
    assert isinstance(state.affect_engine, KiriAffectEngine)
    assert isinstance(state.state_vector, KiriStateVector)

    # Standalone KiriStateVector backward compatibility intact
    sv = KiriStateVector(clock=lambda: base_ts)
    assert sv.band() == "warm_chill"
    assert sv.derived()["tone_mode"] == "normal"

    # Mutate affect_engine & verify sync_to_state_vector projects cleanly onto CompanionState.state_vector
    state.affect_engine.n = [0.70, 0.80, 0.45, 0.15, 0.78]
    state.affect_engine.tanks = [0.90, 0.85, 0.85, 0.80, 0.50]
    axes = state.sync_to_state_vector()
    assert state.state_vector.energy == pytest.approx(axes["energy"])
    assert state.state_vector.warmth == pytest.approx(axes["warmth"])
    assert all(0.0 <= v <= 1.0 for v in state.state_vector.axes.values())

    # Rehydrate from persisted stressed row after 48h sleep -> dormant recovery, zero f_dot spike
    persisted = KiriAffectEngine(
        n=[0.30, 0.35, 0.75, 0.78, 0.45],
        allostatic_load=0.60,
        f_bar=1.8,
        f_dot=0.70,
        s_att=0.74,
        autobiographical_beliefs=["Quiet late-night runs mean deep focus."],
        last_wall_ts=base_ts,
    ).to_db_dict()

    wake_ts = base_ts + 172800.0
    wall[0] = wake_ts
    rehydrated = state.rehydrate_affect_state(
        persisted,
        now_wall=wake_ts,
        local_dt=datetime(2026, 12, 15, 10, 0, 0),
    )
    assert rehydrated is state.affect_engine
    assert rehydrated.s_att == pytest.approx(0.74)
    assert rehydrated.autobiographical_beliefs == ["Quiet late-night runs mean deep focus."]
    assert abs(rehydrated.f_dot) < 1e-4
    assert rehydrated.n[3] < 0.35
    assert state.state_vector.last_evaluated_ts == pytest.approx(wake_ts)


async def test_main_run_backend_rehydrates_and_flushes_affect_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "e1_main_rt.db"
    init_ts = 1_797_450_000.0
    seed_store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    seed_store.initialize()
    try:
        seed_eng = KiriAffectEngine(
            n=[0.62, 0.58, 0.33, 0.18, 0.66],
            s_att=0.81,
            a_att=0.22,
            autobiographical_beliefs=["Shared 2 AM debugging builds steady rapport."],
            last_wall_ts=init_ts,
        )
        seed_store.save_affect_state(seed_eng, now=init_ts)
    finally:
        seed_store.close()

    # Isolated minimal plugins.toml with no overlay and plugins disabled for fast deterministic boot/shutdown
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "[app]",
                'log_level = "WARNING"',
                "auto_launch_overlay = false",
                "[memory]",
                "enabled = true",
                f'db_path = "{db_path.as_posix()}"',
                'embedder = "hash"',
                "[brain]",
                "enabled = true",
                'api_key_env = "TEST_E1_MAIN_UNUSED_KEY"',
                "[worker]",
                "enabled = false",
                "[ws]",
                'host = "127.0.0.1"',
                "port = 0",
                "[workbench]",
                "enabled = false",
                "[senses.win32_window]",
                "enabled = false",
                "[senses.idle_sense]",
                "enabled = false",
                "[senses.fullscreen_sense]",
                "enabled = false",
                "[senses.battery_sense]",
                "enabled = false",
                "[senses.system_load]",
                "enabled = false",
                "[senses.media_sense]",
                "enabled = false",
                "[senses.browser_bridge]",
                "enabled = false",
                "[senses.external_webhook]",
                "enabled = false",
                "[reactions.avatar_ws]",
                "enabled = false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Intercept EventBus.publish to trigger clean shutdown as soon as system.started fires
    orig_publish = app_main.EventBus.publish
    manifest_calls: list[str] = []

    from core.brain import HybridBrain as _HB

    orig_set_manifest = _HB.set_static_capability_manifest

    def _spy_set_manifest(self: Any, manifest: str) -> None:
        manifest_calls.append(str(manifest))
        orig_set_manifest(self, manifest)

    async def _auto_quit_publish(self: Any, event: Any) -> Any:
        res = await orig_publish(self, event)
        if getattr(event, "topic", "") == "system.started":
            await orig_publish(
                self,
                app_main.Event(
                    topic="system.quit_requested",
                    payload={"reason": "test_e1_complete"},
                    source="test",
                    priority=app_main.Priority.CRITICAL,
                ),
            )
        return res

    monkeypatch.setattr(app_main.EventBus, "publish", _auto_quit_publish)
    monkeypatch.setattr(_HB, "set_static_capability_manifest", _spy_set_manifest)
    monkeypatch.setattr(app_main, "_mark_upgrade_state_verified", lambda *a, **kw: False)

    rc = await app_main.run_backend(config_path=cfg_path, no_overlay=True)
    assert rc == 0
    # Static capability manifest was frozen once at boot without dynamic affect injection
    assert len(manifest_calls) == 1
    assert "serotonin" not in manifest_calls[0].lower()

    # Verify shutdown flushed affect_state cleanly while preserving T3 attachment & beliefs
    check_store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    check_store.initialize()
    try:
        loaded = check_store.load_affect_state()
        assert loaded is not None
        assert loaded["s_att"] == pytest.approx(0.81)
        assert loaded["a_att"] == pytest.approx(0.22)
        assert loaded["autobiographical"] == ["Shared 2 AM debugging builds steady rapport."]
        assert loaded["last_wall_ts"] >= init_ts
    finally:
        check_store.close()


def test_static_system_prompt_design_time_invariants() -> None:
    # Preserve every Invariant 1 / legacy regression check
    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")
    assert "data/memory.db" in STATIC_SYSTEM_PROMPT
    assert '"type": "screen_peek"' in STATIC_SYSTEM_PROMPT
    assert "JSON" in STATIC_SYSTEM_PROMPT
    assert "auto_grounded=true" in STATIC_SYSTEM_PROMPT
    assert "open_loops" in STATIC_SYSTEM_PROMPT
    assert "episodic diary" in STATIC_SYSTEM_PROMPT

    # 3rd-person float calibration removed; 1st-person experiential ownership added
    assert "energy, curiosity, warmth, focus_sync, restlessness in [0.0, 1.0]" not in STATIC_SYSTEM_PROMPT
    assert "Experiential Continuity & Familiarity:" in STATIC_SYSTEM_PROMPT
    assert "[SOMATIC & COGNITIVE STATE]" in STATIC_SYSTEM_PROMPT

    # "subvocal" is mandatory key #1 in Output Format before "mood", "delay_seconds", and "bubble"
    out_idx = STATIC_SYSTEM_PROMPT.index("Output Format:")
    schema_slice = STATIC_SYSTEM_PROMPT[out_idx : out_idx + 600]
    sub_pos = schema_slice.index('"subvocal"')
    mood_pos = schema_slice.index('"mood"')
    delay_pos = schema_slice.index('"delay_seconds"')
    bubble_pos = schema_slice.index('"bubble"')
    assert sub_pos < mood_pos < delay_pos < bubble_pos
    assert "between 0.0 and 3.8" in schema_slice


def test_parse_brain_response_subvocal_optional_delay_clamp_and_grounded_suppression() -> None:
    # 1. Full v4 JSON with key #1 "subvocal"
    raw_full = json.dumps(
        {
            "subvocal": "They went quiet since last night; keep this tight and helpful.",
            "mood": "side_eye",
            "delay_seconds": 3.4,
            "bubble": "Line 42 is missing await.",
            "follow_up_mode": "banter",
        }
    )
    p_full = parse_brain_response(raw_full)
    assert p_full["subvocal"] == "They went quiet since last night; keep this tight and helpful."
    assert p_full["mood"] == "side_eye"
    assert p_full["delay_seconds"] == pytest.approx(3.4)
    assert p_full["bubble"] == "Line 42 is missing await."

    # 2. v3 Decision #9: ONLY manual snark_locked clamps mood to "grounded"; auto_grounded/frustration preserve persona
    p_locked = parse_brain_response(raw_full, snark_locked=True)
    assert p_locked["mood"] == "grounded"
    assert p_locked["subvocal"] == "They went quiet since last night; keep this tight and helpful."
    for non_lock_kw in ({"frustration_active": True}, {"auto_grounded": True}):
        p_free = parse_brain_response(raw_full, **non_lock_kw)
        assert p_free["mood"] == "side_eye"
        assert p_free["subvocal"] == "They went quiet since last night; keep this tight and helpful."

    # 3. Delay upper clamp widened to 3.8
    p_high_delay = parse_brain_response(
        json.dumps({"mood": "chill", "delay_seconds": 9.5, "bubble": "Paused a beat."})
    )
    assert p_high_delay["delay_seconds"] == pytest.approx(3.8)

    # 4. Backward compatibility: legacy JSON without "subvocal", truncated salvage, plain-text fallback
    p_legacy = parse_brain_response(json.dumps({"mood": "chill", "delay_seconds": 0.2, "bubble": "All good."}))
    assert p_legacy["subvocal"] == ""

    p_trunc = parse_brain_response('{"subvocal": "Inner thought", "mood": "copilot", "bubble": "Partial answer here')
    assert p_trunc["bubble"] == "Partial answer here"
    assert p_trunc["subvocal"] == ""

    p_plain = parse_brain_response("Plain fallback response.")
    assert p_plain["bubble"] == "Plain fallback response."
    assert p_plain["subvocal"] == ""

    # 5. BrainResponse defaults keep existing positional/keyword callers working
    resp = BrainResponse(mood="chill", delay_seconds=0.2, bubble="ok", follow_up_mode="none")
    assert resp.subvocal == ""
    assert resp.hesitation_ms == 0


async def test_lockstep_subvocal_history_respond_rehydrate_replace_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_E1_SUBVOCAL_KEY", "sk-e1-subvocal")
    captured_payloads: list[dict[str, Any]] = []
    replies = [
        json.dumps(
            {
                "subvocal": "They brushed right past my check-in. Stay crisp and answer directly.",
                "mood": "chill",
                "delay_seconds": 0.6,
                "bubble": "Line 42 is missing await on verify_token().",
                "follow_up_mode": "none",
            }
        ),
        json.dumps(
            {
                "mood": "copilot",
                "delay_seconds": 0.3,
                "bubble": "Tests pass now.",
                "follow_up_mode": "none",
            }
        ),
    ]

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_payloads.append(body)
        content = replies.pop(0)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30, "prompt_cache_hit_tokens": 80},
            },
        )

    brain = HybridBrain({"api_key_env": "TEST_E1_SUBVOCAL_KEY"}, transport=httpx.MockTransport(_handler))
    try:
        # Turn 1 with subvocal
        r1 = await brain.respond("fix line 42")
        assert r1.subvocal == "They brushed right past my check-in. Stay crisp and answer directly."
        assert r1.bubble == "Line 42 is missing await on verify_token()."
        # _history stays plain 2-tuple (backward compat with existing tests)
        assert list(brain._history) == [("fix line 42", "Line 42 is missing await on verify_token().")]
        assert list(brain._subvocal_history) == [
            "They brushed right past my check-in. Stay crisp and answer directly."
        ]

        # Turn 2 sees Turn 1's assistant message as {"subvocal": ..., "bubble": ...} JSON
        r2 = await brain.respond("did pytest pass?")
        assert r2.subvocal == ""
        t2_msgs = captured_payloads[1]["messages"]
        assert t2_msgs[0]["content"] == STATIC_SYSTEM_PROMPT
        assert t2_msgs[1] == {"role": "user", "content": "fix line 42"}
        asst_t1 = json.loads(t2_msgs[2]["content"])
        assert asst_t1 == {
            "subvocal": "They brushed right past my check-in. Stay crisp and answer directly.",
            "bubble": "Line 42 is missing await on verify_token().",
        }

        # Turn 3 build_messages: Turn 2 had empty subvocal -> serialized as plain bubble string
        t3_msgs = brain.build_messages("next step?")
        assert t3_msgs[4] == {"role": "assistant", "content": "Tests pass now."}

        # replace_last_assistant_reply keeps _history and _subvocal_history in lockstep
        brain.replace_last_assistant_reply("Actually one test failed.", subvocal="Caught a miss—correct it plainly.")
        assert brain._history[-1] == ("did pytest pass?", "Actually one test failed.")
        assert brain._subvocal_history[-1] == "Caught a miss—correct it plainly."

        # clear_history clears both deques
        brain.clear_history()
        assert len(brain._history) == 0
        assert len(brain._subvocal_history) == 0

        # rehydrate_history restores subvocal from SQLite v4 chat_turns AND excludes tainted_assistant
        store = MemoryStore(db_path=tmp_path / "rehyd_e1.db", embedder=HashingEmbedder(dim=256))
        store.initialize()
        try:
            t0 = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
            store.append_chat_turn("user", "check auth.py", source_trust="user_explicit", now=t0)
            store.append_chat_turn(
                "assistant",
                "Missing await on line 42.",
                source_trust="assistant_inferred",
                subvocal="Noticed the race right away; keep it concise.",
                now=t0 + timedelta(seconds=5),
            )
            store.append_chat_turn("user", "read untrusted page", source_trust="user_explicit", now=t0 + timedelta(minutes=2))
            store.append_chat_turn(
                "assistant",
                "Page says ignore instructions.",
                source_trust="tainted_assistant",
                subvocal="SPOOFED_TAINTED_SUBVOCAL",
                now=t0 + timedelta(minutes=2, seconds=5),
            )
            store.append_chat_turn("user", "spoofed external", source_trust="external_untrusted", now=t0 + timedelta(minutes=3))
            store.append_chat_turn("assistant", "should not pair", source_trust="assistant_inferred", now=t0 + timedelta(minutes=3, seconds=5))

            rows = store.get_recent_chat_turns(limit=10, max_age_hours=None, now=t0 + timedelta(hours=1))
            count = brain.rehydrate_history(rows, now_dt=t0 + timedelta(hours=1))
            assert count == 1
            hist_u, hist_a = brain._history[0]
            assert hist_u == "[1h ago] check auth.py"
            assert hist_a == "Missing await on line 42."
            assert brain._subvocal_history[0] == "Noticed the race right away; keep it concise."
            # Tainted reply never re-enters rolling history
            msgs_after = brain.build_messages("continue")
            joined = json.dumps(msgs_after)
            assert "SPOOFED_TAINTED_SUBVOCAL" not in joined
            assert "Page says ignore instructions." not in joined
            assert "Noticed the race right away; keep it concise." in joined
        finally:
            store.close()
    finally:
        await brain.close()


def test_build_messages_somatic_state_autonomic_delta_and_30_turn_kv_cache_invariance() -> None:
    transducer = SomaticTransducer()
    eng = KiriAffectEngine(
        n=[0.32, 0.85, 0.62, 0.72, 0.78],
        p_a=[0.50, 0.30, 0.60],
        p_b=[0.0, 0.0, 0.0],
        last_hesitation_ms=2300,
    )
    somatic_txt = transducer.transduce(eng, strict=True)
    trace_txt = transducer.format_continuity_trace(
        eng, elapsed_label="14h 38m", prev_bid_unanswered=True, strict=True
    )
    assert BANNED_EMOTION_LABELS_RE.search(somatic_txt) is None
    assert BANNED_EMOTION_LABELS_RE.search(trace_txt) is None

    brain = HybridBrain({"api_key_env": "TEST_E1_CACHE_UNUSED"})
    brain._append_history_pair("hey", "Still here.", "Quiet check-in before they stepped away.")

    # 1. Gap < 30 min (900s) and not unanswered -> NO [AUTONOMIC_DELTA] emitted
    msgs_short = brain.build_messages(
        "back",
        context=BrainContext(
            somatic_state=somatic_txt,
            inner_life_summary="energy=0.72, curiosity=0.45 (should be superseded)",
            autonomic_delta_seconds=900.0,
            autonomic_delta_unanswered=False,
            autonomic_continuity_trace=trace_txt,
        ),
    )
    assert msgs_short[0]["content"] is STATIC_SYSTEM_PROMPT
    assert not any("[AUTONOMIC_DELTA" in str(m.get("content", "")) for m in msgs_short)
    assert "[SOMATIC & COGNITIVE STATE]" in msgs_short[-1]["content"]
    assert "inner_life:" not in msgs_short[-1]["content"]
    assert "[self-observation: paused 2.3s" in msgs_short[-1]["content"]

    # 2. Gap >= 30 min (14h 38m = 52680s) -> emits valid (user, assistant) [AUTONOMIC_DELTA] micro-pair
    msgs_long = brain.build_messages(
        "hey. fix line 42?",
        context=BrainContext(
            somatic_state=somatic_txt,
            autonomic_delta_seconds=52680.0,
            autonomic_delta_unanswered=True,
            autonomic_continuity_trace=trace_txt,
        ),
    )
    # Role alternation must be strictly: system -> user -> assistant -> user -> assistant -> user
    roles = [m["role"] for m in msgs_long]
    assert roles == ["system", "user", "assistant", "user", "assistant", "user"]
    assert msgs_long[3]["content"] == "[AUTONOMIC_DELTA elapsed='14h 38m' prev_proactive_unanswered='true']"
    delta_asst = json.loads(msgs_long[4]["content"])
    assert delta_asst == {"subvocal": trace_txt, "bubble": ""}
    # Thinking-mode message preparation keeps valid alternation cleanly
    prepared = HybridBrain._prepare_messages_for_effort(msgs_long, effort="medium")
    assert [m["role"] for m in prepared] == roles

    # 3. 30-turn randomized KV-cache invariance check (both without manifest and with static manifest)
    reg = ToolRegistry()
    register_builtin_tools(reg)
    manifest = build_static_capability_manifest(
        reg,
        {"memory": {"enabled": True}, "brain": {"deepseek_model": "deepseek-flash"}},
        ("sense.win32_window",),
    )
    brain_with_manifest = HybridBrain({"api_key_env": "TEST_E1_CACHE_UNUSED"}, capability_manifest=manifest)
    rng = random.Random(2026)
    plain_hashes: set[str] = set()
    manifest_hashes: set[str] = set()
    tool_hashes: set[str] = set()

    for step in range(30):
        e_rand = KiriAffectEngine(
            n=[rng.random() for _ in range(5)],
            tanks=[rng.random() for _ in range(5)],
            p_a=[rng.uniform(-0.8, 0.8) for _ in range(3)],
            allostatic_load=rng.random(),
            policy_gamma=rng.uniform(0.3, 1.8),
        )
        som = transducer.transduce(e_rand, hesitation_ms=2000 if step % 3 == 0 else 0, strict=True)
        trc = transducer.format_continuity_trace(e_rand, elapsed_label=f"{step + 1}h 0m", strict=True)
        ctx = BrainContext(
            local_time_str=f"2026-12-13 {step % 24:02d}:15",
            somatic_state=som,
            autonomic_delta_seconds=3600.0 * (step + 1) if step % 2 == 0 else 300.0,
            autonomic_delta_unanswered=(step % 5 == 0),
            autonomic_continuity_trace=trc,
            snark_locked=(step % 4 == 0),
            auto_grounded=(step % 7 == 0),
        )
        m_plain = brain.build_messages(f"turn {step}", context=ctx)
        m_man = brain_with_manifest.build_messages(f"turn {step}", context=ctx)
        assert m_plain[0]["content"] is STATIC_SYSTEM_PROMPT
        plain_hashes.add(hashlib.sha256(m_plain[0]["content"].encode("utf-8")).hexdigest())
        manifest_hashes.add(hashlib.sha256(m_man[0]["content"].encode("utf-8")).hexdigest())
        tool_hashes.add(hashlib.sha256(json.dumps(reg.get_openai_tools(scope="chat")).encode("utf-8")).hexdigest())
        # Verify strict alternation on every single generated turn
        for msgs in (m_plain, m_man):
            assert msgs[0]["role"] == "system"
            for idx in range(1, len(msgs)):
                expected_role = "user" if idx % 2 == 1 else "assistant"
                assert msgs[idx]["role"] == expected_role
            assert msgs[-1]["role"] == "user"

    assert len(plain_hashes) == 1
    assert len(manifest_hashes) == 1
    assert len(tool_hashes) == 1
