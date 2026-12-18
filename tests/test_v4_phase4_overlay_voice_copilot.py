from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.bus import EventBus
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate, ReactionIntent
from core.rsi.verifier import _validate_overlay_imports
from core.state import CompanionState
from core.voice import SpeechStreamBuffer, VoiceEngine, sanitize_for_speech

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_voice_sanitize_and_streaming_sentence_buffer() -> None:
    raw = (
        "Here is the fix! Check https://example.com/docs for details.\n\n"
        "```python\ndef foo():\n    return 42\n```\n"
        "Run **pytest** now and `check` the output."
    )
    cleaned = sanitize_for_speech(raw)
    assert "def foo" not in cleaned
    assert "https://example.com" not in cleaned
    assert "Here is the fix!" in cleaned
    assert "Run pytest now" in cleaned

    spoken: list[str] = []
    buf = SpeechStreamBuffer(on_sentence=spoken.append)
    buf.feed("First sentence. Second ")
    assert spoken == ["First sentence."]
    buf.feed("sentence!\n```js\nconsole.log('skip me');\n```\nFinal thought")
    assert "skip me" not in " ".join(spoken)
    buf.flush()
    assert any("Final thought" in s for s in spoken)


def test_voice_engine_disabled_zero_overhead_and_live_mode() -> None:
    ve = VoiceEngine()
    assert ve.enabled is False
    assert ve.live_mode is False
    states: list[tuple[str, float, bool]] = []
    ve.set_state_callback(lambda s, lvl, live: states.append((s, lvl, live)))
    ve.speak_async("Should not speak when disabled")
    assert states == []
    ve.set_live_mode(True)
    assert ve.live_mode is True
    assert states[-1][0] == "listening"
    ve.barge_in()
    ve.set_live_mode(False)
    assert ve.live_mode is False


@pytest.mark.asyncio
async def test_gate_dnd_suppression_and_actionable_bubble_pills() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(PROJECT_ROOT / "data" / "dialogue_pool.json")
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "silent_glance_chance": 0.0},
        idle_provider=lambda: 5.0,
    )
    bubbles: list[dict[str, Any]] = []
    bus.subscribe("avatar.bubble.show", lambda ev: bubbles.append(dict(ev.payload)))
    await gate.start()
    try:
        # 1. DND suppresses proactive non-user bubbles
        state.dnd_mode = True
        gate.submit(
            ReactionIntent(
                rule_id="debug_spiral",
                category="debug_spiral_help",
                text="Looks like a debug loop.",
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(bubbles) == 0
        assert gate.stats.get("dropped_dnd", 0) == 1

        # 2. When DND is off, actionable pills are forwarded in avatar.bubble.show
        state.dnd_mode = False
        gate.submit(
            ReactionIntent(
                rule_id="debug_spiral",
                category="debug_spiral_help",
                text="Looks like a debug loop.",
                require_breakpoint=False,
                actions=({"id": "inspect_diff", "label": "Inspect Diff", "prompt": "check git diff"},),
            )
        )
        await bus.drain()
        assert len(bubbles) == 1
        assert bubbles[0]["actions"] == [{"id": "inspect_diff", "label": "Inspect Diff", "prompt": "check git diff"}]
    finally:
        await gate.stop()
        state.detach()


def test_overlay_strict_import_allowlist_and_bubble_action_pills() -> None:
    violations = _validate_overlay_imports(PROJECT_ROOT / "ui" / "overlay.py")
    assert violations == [], f"Overlay import violations: {violations}"

    from PySide6.QtWidgets import QApplication
    from ui.overlay import SpeechBubbleWindow

    app = QApplication.instance() or QApplication([])
    bubble = SpeechBubbleWindow()
    clicked: list[dict[str, Any]] = []
    bubble.action_clicked.connect(clicked.append)
    bubble.show_message(
        text="Stuck on a bug?",
        mood="copilot",
        duration_ms=5000,
        avatar_rect=(100, 300, 150, 150),
        avail_rect=(0, 0, 1920, 1080),
        actions=[{"id": "diff", "label": "Inspect Diff", "prompt": "check git diff"}],
    )
    assert len(bubble._actions) == 1
    bubble.clear_immediately()
    bubble.close()
    del app
