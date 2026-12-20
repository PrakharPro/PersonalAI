from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from core.affect import AppraisalClassifier
from core.brain import BrainConfig, BrainContext, BrainResponse, HybridBrain
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.personalities import (
    PERSONALITY_PROFILES,
    format_personality_context_block,
    get_personality_default_pose,
    get_personality_profile,
    normalize_personality,
)
from core.state import CompanionState, KiriStateVector
from plugins.reactions.avatar_ws import AvatarWsReaction
from plugins.rules.ambient_senses import AmbientSensesRule
from plugins.rules.brain_chat import BrainChatRule
from ui.protocol import (
    DEFAULT_OUTFIT,
    DEFAULT_PERSONALITY,
    PERSONALITY_LABELS,
    VALID_PERSONALITIES,
    VALID_TOUCH_GESTURES,
    VALID_TOUCH_ZONES,
    is_valid_personality,
    is_valid_touch_gesture,
    is_valid_touch_zone,
    msg_avatar_touched,
    msg_request_outfit,
    msg_request_personality,
    sanitize_outfit_id,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _get_qapp() -> Any:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication(["test"])
    return app


# ---------------------------------------------------------------------------
# 1. Personalities (all 9): profiles, KV cache invariance, deferral, routing
# ---------------------------------------------------------------------------


def test_all_9_personalities_profiles_prompt_invariance_and_state() -> None:
    expected = {
        "normal",
        "sweet",
        "boring",
        "energetic",
        "angry",
        "scary",
        "yandere",
        "dangerous",
        "pervert",
    }
    assert set(VALID_PERSONALITIES) == expected
    assert expected.issubset(set(PERSONALITY_PROFILES.keys()))
    assert {"normal", "warm", "concise", "energetic"}.issubset(set(PERSONALITY_PROFILES.keys()))
    assert set(PERSONALITY_LABELS.keys()) == expected
    assert DEFAULT_PERSONALITY == "normal"

    for pid in VALID_PERSONALITIES:
        assert is_valid_personality(pid) is True
        assert normalize_personality(pid.upper()) == pid
        prof = get_personality_profile(pid)
        assert prof.id == pid
        assert prof.prompt_directive.strip()
        assert get_personality_default_pose(pid) == prof.default_pose
        block_unswitched = format_personality_context_block(pid, switched=False)
        assert block_unswitched == ""
        block_switched = format_personality_context_block(pid, switched=True)
        assert f"[PERSONALITY SWITCHED -> {pid}]" in block_switched

    brain = HybridBrain({"api_key_env": "TEST_KIRI_UNUSED", "enabled": False})
    sys_hashes: list[str] = []
    for pid in VALID_PERSONALITIES:
        msgs = brain.build_messages(
            "Hey Kiri, how's it going?",
            context=BrainContext(
                personality=pid,
                personality_switched=(pid != "normal"),
                active_outfit="maid",
                auto_grounded=(pid != "normal"),
            ),
        )
        sys_hashes.append(hashlib.sha256(msgs[0]["content"].encode("utf-8")).hexdigest())
        user_msg = msgs[-1]["content"]
        if pid != "normal":
            assert pid in msgs[0]["content"]
        assert "[ACTIVE PERSONALITY]" not in user_msg

    # v3 Dynamic Core Identity: each of the 9 personalities composes its own distinct top-level system prompt
    assert len(set(sys_hashes)) == 9
    # And consecutive turns with the same (personality, outfit) remain 100% prefix-cache byte-identical
    m_repeat_1 = brain.build_messages("turn a", context=BrainContext(personality="yandere", active_outfit="maid"))
    m_repeat_2 = brain.build_messages("turn b", context=BrainContext(personality="yandere", active_outfit="maid"))
    assert m_repeat_1[0]["content"] == m_repeat_2[0]["content"]

    # CompanionState deferral & persistence round-trip (v3: only manual snark_lock forces grounded)
    state = CompanionState()
    state.set_auto_grounded(True, reason="affect_auto_ground")
    assert state.is_grounded_locked() is False
    state.set_snark_lock(True, reason="manual_chill")
    assert state.is_grounded_locked() is True
    state.set_snark_lock(False, reason="manual_chill_off")

    state.set_personality("yandere", reason="user")
    assert state.personality == "yandere"
    assert state.consume_personality_switched() is True
    assert state.consume_personality_switched() is False
    # Auto-grounded defers when personality != normal
    assert state.is_grounded_locked() is False
    # Manual snark_locked still overrides
    state.set_snark_lock(True, reason="user_toggle")
    assert state.is_grounded_locked() is True
    state.set_snark_lock(False, reason="user_toggle")

    state.set_outfit("furry", reason="user")
    snap = state.to_runtime_snapshot()
    assert snap["personality"] == "yandere"
    assert snap["outfit"] == "furry"

    restored = CompanionState()
    restored.apply_runtime_snapshot(snap)
    assert restored.personality == "yandere"
    assert restored.outfit == "furry"


async def test_persona_autonomous_quip_routing_and_offline_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = DialogueEngine.from_file(PROJECT_ROOT / "data" / "dialogue_pool.json")
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.set_personality("yandere", reason="test")
    state.fullscreen_active = False

    emitted: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: emitted.append(ev))

    brain = HybridBrain({"api_key_env": "TEST_KIRI_UNUSED", "enabled": True, "autonomous_quip_probability": 1.0})
    monkeypatch.setattr(brain, "can_attempt_autonomous_quip", lambda **_kw: (True, "ok"))

    llm_calls = 0

    async def _llm_quip(*_args: Any, **_kw: Any) -> BrainResponse:
        nonlocal llm_calls
        llm_calls += 1
        return BrainResponse(
            mood="side_eye",
            delay_seconds=0.0,
            bubble="Don't look at anyone else while we debug, okay?",
            follow_up_mode="none",
            provider="deepseek",
        )

    monkeypatch.setattr(brain, "generate_autonomous_quip", _llm_quip)

    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=pool,
        config={
            "debounce_window_s": 0.0,
            "silence_floor_s": 0.0,
        },
        brain=brain,
    )
    await gate.start()
    try:
        # Touch quips emit 0ms local persona lines without firing a cloud LLM call
        gate.submit(
            ReactionIntent(
                rule_id="ambient_senses",
                category="touch_pat",
                pose="grounded",
                mood="grounded",
                priority=Priority.HIGH,
                user_triggered=True,
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(emitted) == 1
        assert llm_calls == 0
        assert emitted[-1].payload["text"] in PERSONALITY_PROFILES["yandere"].fallback_quips["touch_pat"]

        # Autonomous ambient categories route to brain.generate_autonomous_quip
        gate.submit(
            ReactionIntent(
                rule_id="debug_spiral",
                category="debug_spiral",
                pose="side_eye",
                mood="side_eye",
                priority=Priority.NORMAL,
                user_triggered=False,
                require_breakpoint=False,
            )
        )
        await bus.drain()
        await asyncio.sleep(0.05)
        await bus.drain()
        assert llm_calls == 1
        assert "Don't look at anyone else" in emitted[-1].payload["text"]
    finally:
        await gate.stop()
        await brain.close()

    # Offline fallback returns persona-flavored line for non-normal personality when snark is unlocked
    selected = pool.select_line(
        "touch_tickle",
        snark_locked=False,
        personality="sweet",
    )
    assert selected is not None
    assert selected.rendered_text in PERSONALITY_PROFILES["sweet"].fallback_quips["touch_tickle"]


async def test_ws_personality_outfit_sync_and_chat_commands(tmp_path: Path) -> None:
    from websockets.asyncio.client import connect as async_connect

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    reaction = AvatarWsReaction()
    ctx = PluginContext(
        bus=bus,
        config={"host": "127.0.0.1", "port": 0},
        global_config={"app": {"default_pose": "chill"}, "overlay": {}},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.pers_ws"),
        state=state,
    )
    await reaction.start(ctx)
    port = reaction.bound_port

    brain = HybridBrain({"api_key_env": "TEST_KIRI_UNUSED", "enabled": False})
    store = MemoryStore(tmp_path / "mem.db", embedder=HashingEmbedder())
    chat_rule = BrainChatRule()
    chat_ctx = PluginContext(
        bus=bus,
        config={},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.brain_chat_cmds"),
        state=state,
        brain=brain,
        memory=store,
    )
    await chat_rule.start(chat_ctx)
    bus.subscribe("user.quick_reply", chat_rule.on_event)

    replies: list[Event] = []
    bus.subscribe("chat.assistant.reply", lambda ev: replies.append(ev))

    try:
        async with async_connect(f"ws://127.0.0.1:{port}", proxy=None) as ws:
            async def _recv_type(expected_type: str) -> dict[str, Any]:
                for _ in range(8):
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    if msg.get("type") == expected_type:
                        return msg
                raise AssertionError(f"Did not receive {expected_type}")

            sync = await _recv_type("sync")
            assert sync["type"] == "sync"
            assert sync["personality"] == "normal"
            assert sync["outfit"] == DEFAULT_OUTFIT
            avail_ids = {o["id"] for o in sync["available_outfits"]}
            assert {"casual", "office", "maid", "school", "home", "furry", "casual_bust"}.issubset(avail_ids)

            # Client requests personality + outfit over WS
            await ws.send(json.dumps(msg_request_personality("scary", reason="test")))
            msg_p = await _recv_type("set_personality")
            assert msg_p["personality"] == "scary"
            assert state.personality == "scary"

            await ws.send(json.dumps(msg_request_outfit("maid", reason="test")))
            msg_o = await _recv_type("set_outfit")
            assert msg_o["outfit"] == "maid"
            assert state.outfit == "maid"

            # Chat slash commands update state and emit WS sync
            bus.emit_nowait(Event(topic="user.quick_reply", payload={"text": "/personality energetic", "surface": "chat_window"}))
            await bus.drain()
            assert state.personality == "energetic"
            assert any("Energetic" in str(r.payload.get("text", "")) for r in replies)

            bus.emit_nowait(Event(topic="user.quick_reply", payload={"text": "/outfit furry", "surface": "chat_window"}))
            await bus.drain()
            assert state.outfit == "furry"
            assert any("furry" in str(r.payload.get("text", "")).lower() for r in replies)
    finally:
        await chat_rule.stop()
        await reaction.stop()
        store.close()
        await brain.close()


# ---------------------------------------------------------------------------
# 2. Outfit packs, rectangular sizing, MiniRigPortrait crop, bust fallback
# ---------------------------------------------------------------------------


def test_outfit_discovery_sizing_switch_fallback_and_portrait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ui.overlay as ov

    _get_qapp()

    packs = ov.discover_outfit_packs(ov.ASSETS_DIR)
    pack_ids = [p["id"] for p in packs]
    for expected_id in ("casual", "office", "maid", "school", "home", "furry", "casual_bust"):
        assert expected_id in pack_ids

    cfg = tmp_path / "plugins.toml"
    cfg.write_text("[overlay]\n", encoding="utf-8")
    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda _p: True)

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg,
        prefs_path=tmp_path / "prefs.json",
        blink_enabled=False,
        sfx_enabled=False,
        idle_seconds_provider=lambda: 0.0,
        cursor_pos_provider=lambda: (0, 0),
        clock=lambda: 100.0,
    )
    try:
        assert overlay._outfit == "casual"
        assert (overlay.width(), overlay.height()) == (140, 260)

        overlay.set_outfit("office")
        assert overlay._outfit == "office"
        assert (overlay.width(), overlay.height()) == (140, 260)

        overlay.set_avatar_scale(1.25)
        assert (overlay.width(), overlay.height()) == (175, 325)

        overlay.set_avatar_scale(1.0)
        overlay.set_outfit("casual_bust")
        assert overlay._outfit == "casual_bust"
        assert overlay.width() == overlay.height()
    finally:
        overlay._tray.hide()
        overlay.close()

    # Fallback when outfits/ directory is missing/empty
    empty_assets = tmp_path / "empty_assets"
    empty_assets.mkdir(parents=True)
    Image.new("RGBA", (256, 256), (40, 40, 60, 255)).save(empty_assets / "chill.png")
    fallback_packs = ov.discover_outfit_packs(empty_assets)
    assert [p["id"] for p in fallback_packs] == ["casual_bust"]


# ---------------------------------------------------------------------------
# 3. Autonomous walking: movement, mirroring, pause rules, idle cache clear
# ---------------------------------------------------------------------------


def test_autonomous_walking_locomotion_pause_and_idle_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ui.overlay as ov

    app = _get_qapp()
    cfg = tmp_path / "plugins.toml"
    cfg.write_text("[overlay]\n", encoding="utf-8")
    now = [200.0]
    idle = [0.0]
    cursor = [(10, 10)]

    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda _p: True)

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg,
        prefs_path=tmp_path / "prefs.json",
        blink_enabled=False,
        sfx_enabled=False,
        idle_seconds_provider=lambda: idle[0],
        cursor_pos_provider=lambda: cursor[0],
        clock=lambda: now[0],
    )
    try:
        overlay.set_outfit("casual")
        overlay._spatial_mode = "taskbar_dock"
        overlay.show()
        app.processEvents()
        start_x = overlay.x()

        assert overlay._start_walk_burst(now=now[0]) is True
        assert overlay._walk_state == "walking"
        assert len(overlay._walk_pixmaps) == 4

        # Force deterministic leftward walk and step ticks
        overlay._walk_dir = -1
        overlay._facing_left = True
        overlay._walk_target_x = float(max(0, start_x - 80))
        overlay._walk_end_ts = now[0] + 4.0
        for _ in range(10):
            now[0] += 0.1
            overlay._on_anim_tick()
        assert overlay.x() < start_x
        assert overlay._facing_left is True

        # Walked taskbar X is preserved on reanchor (e.g. bubble placement)
        walked_x = overlay.x()
        overlay.reanchor()
        assert overlay.x() == walked_x

        # Perch walkable bounds always honor _CAPTION_EXCLUSION_DIP
        overlay._spatial_mode = "perched_window"
        overlay._win_rect_dip = (100.0, 300.0, 900.0, 600.0)
        overlay._win_is_maximized = False
        overlay._win_is_shell = False
        pbounds = overlay._walkable_x_bounds()
        assert pbounds is not None
        assert pbounds[1] <= int(round(100.0 + 900.0 - ov._CAPTION_EXCLUSION_DIP - overlay.width()))
        overlay._spatial_mode = "taskbar_dock"

        # Hover stops walk; bubble show stops walk
        assert overlay._start_walk_burst(now=now[0]) is True
        overlay.enterEvent(None)
        now[0] += 0.05
        overlay._on_anim_tick()
        assert overlay._walk_state == "idle"
        overlay._hovered = False

        assert overlay._start_walk_burst(now=now[0]) is True
        overlay._on_bubble_show_msg({"text": "Walking break!", "pose": "chill", "delay_seconds": 0.0})
        assert overlay._walk_state == "idle"
        overlay._clear_bubble()

        # Tier 1 idle stops timer & clears walk frame pixmaps cleanly
        assert overlay._start_walk_burst(now=now[0]) is True
        assert len(overlay._walk_pixmaps) == 4
        idle[0] = 25.0
        now[0] += 1.0
        assert overlay._update_scheduler(now=now[0]) == 0
        assert overlay._walk_state == "idle"
        assert overlay._walk_pixmaps == []
        assert overlay._anim_timer.isActive() is False
    finally:
        overlay._tray.hide()
        overlay.close()


# ---------------------------------------------------------------------------
# 4. Safe Multi-Zone Mouse Interactions, Affect Deltas & Ambient Routing
# ---------------------------------------------------------------------------


def test_multizone_touch_hitboxes_gestures_and_affect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    import ui.overlay as ov

    assert set(VALID_TOUCH_ZONES) == {"head", "shoulder", "sides", "body"}
    assert set(VALID_TOUCH_GESTURES) == {"pat", "tap", "tickle", "poke", "bonk"}
    for z in VALID_TOUCH_ZONES:
        assert is_valid_touch_zone(z)
    for g in VALID_TOUCH_GESTURES:
        assert is_valid_touch_gesture(g)
    assert not is_valid_touch_gesture("slap")
    assert not is_valid_touch_gesture("spank")

    _get_qapp()
    cfg = tmp_path / "plugins.toml"
    cfg.write_text("[overlay]\n", encoding="utf-8")
    now = [600.0]
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(ov, "play_micro_sfx", lambda *_a, **_kw: True)

    worker = ov.WsClientWorker(ws_url="ws://127.0.0.1:0")
    monkeypatch.setattr(worker, "send", lambda p: (sent.append(p), True)[1])

    overlay = ov.AvatarOverlay(
        ws_worker=worker,
        config_path=cfg,
        prefs_path=tmp_path / "prefs.json",
        blink_enabled=False,
        sfx_enabled=False,
        idle_seconds_provider=lambda: 0.0,
        cursor_pos_provider=lambda: (0, 0),
        clock=lambda: now[0],
    )
    try:
        overlay.set_outfit("casual")
        overlay.show()
        w, h = overlay.width(), overlay.height()

        # Zone classification across full-body rect
        assert overlay.classify_touch_zone(w * 0.50, h * 0.14) == "head"
        assert overlay.classify_touch_zone(w * 0.50, h * 0.30) == "shoulder"
        assert overlay.classify_touch_zone(w * 0.50, h * 0.50) == "sides"
        assert overlay.classify_touch_zone(w * 0.50, h * 0.80) == "body"

        # Left-facing mirroring still resolves symmetrical & asymmetric zones cleanly
        overlay._facing_left = True
        assert overlay.classify_touch_zone(w * 0.50, h * 0.14) == "head"
        overlay._facing_left = False

        def _click_at(lx: float, ly: float) -> None:
            loc = QPointF(lx, ly)
            gpf = QPointF(float(overlay.x() + lx), float(overlay.y() + ly))
            overlay.mousePressEvent(
                QMouseEvent(
                    QEvent.Type.MouseButtonPress,
                    loc,
                    gpf,
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            overlay.mouseReleaseEvent(
                QMouseEvent(
                    QEvent.Type.MouseButtonRelease,
                    loc,
                    gpf,
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )

        # Interact Mode clicks
        overlay._interact_mode = True
        _click_at(w * 0.50, h * 0.14)
        assert sent[-1]["type"] == "avatar_touched"
        assert sent[-1]["zone"] == "head" and sent[-1]["gesture"] == "pat"

        now[0] += 0.25  # Rapid second head tap -> playful bonk
        _click_at(w * 0.50, h * 0.14)
        assert sent[-1]["zone"] == "head" and sent[-1]["gesture"] == "bonk"

        now[0] += 1.0
        _click_at(w * 0.50, h * 0.30)
        assert sent[-1]["zone"] == "shoulder" and sent[-1]["gesture"] == "tap"

        now[0] += 5.0
        _click_at(w * 0.50, h * 0.80)
        assert sent[-1]["zone"] == "body" and sent[-1]["gesture"] == "poke"

        # Hover side tickle wiggle detection (needs >= 3 direction reversals)
        now[0] += 5.0
        sent.clear()
        tickled = False
        for px in (w * 0.25, w * 0.75, w * 0.25, w * 0.75, w * 0.25):
            now[0] += 0.08
            if overlay._process_side_tickle(px, h * 0.50, now=now[0]):
                tickled = True
        assert tickled is True
        assert sent[-1]["zone"] == "sides" and sent[-1]["gesture"] == "tickle"

        # Normal Mode preserves click / quick-reply behavior instead of avatar_touched
        overlay._interact_mode = False
        sent.clear()
        _click_at(w * 0.50, h * 0.50)
        assert any(m.get("type") == "avatar_clicked" for m in sent)
        assert not any(m.get("type") == "avatar_touched" for m in sent)
    finally:
        overlay._tray.hide()
        overlay.close()


async def test_touch_affect_deltas_and_ambient_senses() -> None:
    classifier = AppraisalClassifier()
    app_pat = classifier.classify_bus_event("sense.avatar.touched", {"zone": "head", "gesture": "pat"})
    assert app_pat.a_pleas > 0.0

    app_tickle = classifier.classify_bus_event("sense.avatar.touched", {"zone": "sides", "gesture": "tickle"})
    assert app_tickle.a_pleas > 0.0
    assert app_tickle.a_nov > 0.0

    state = CompanionState()
    state.sync_to_state_vector()
    w0 = state.state_vector.axes["warmth"]
    state.affect_engine.apply_appraisal_impulse(app_pat)
    state.sync_to_state_vector()
    assert state.state_vector.axes["warmth"] > w0

    r0 = state.state_vector.axes["restlessness"]
    state.affect_engine.apply_appraisal_impulse(app_tickle)
    state.sync_to_state_vector()
    assert state.state_vector.axes["restlessness"] > r0

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    rule = AmbientSensesRule()
    await rule.start(
        PluginContext(
            bus=bus,
            config={"touch_cooldown_s": 0.0},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.touch_ambient"),
            state=state,
        )
    )
    bus.subscribe("sense.avatar.touched", rule.on_event)
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))
    try:
        for zone, gesture, expected_cat in (
            ("head", "pat", "touch_pat"),
            ("head", "bonk", "touch_bonk"),
            ("shoulder", "tap", "touch_shoulder"),
            ("sides", "tickle", "touch_tickle"),
            ("body", "poke", "poke_escalate"),
        ):
            bus.emit_nowait(Event(topic="sense.avatar.touched", payload={"zone": zone, "gesture": gesture}))
            await bus.drain()
            assert intents[-1].payload["category"] == expected_cat
    finally:
        await rule.stop()
