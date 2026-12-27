from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from core.episodic import EpisodicConfig, EpisodicEngine
from core.memory import MemoryStore
from core.state import CompanionState
from core.synapses import episodic_voice_synapse as evs
from core.voice import VoiceEngine, match_voice_macro


def _make_store(tmp_path: Path, now_ts: float) -> MemoryStore:
    store = MemoryStore(tmp_path / "mem.db", clock=lambda: now_ts)
    store.initialize()
    return store


def test_synapse_module_within_loc_cap() -> None:
    src = Path("core/synapses/episodic_voice_synapse.py").read_text(encoding="utf-8")
    lines = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
    assert lines <= 360, f"episodic_voice_synapse.py is {lines} LOC (cap 360)"


def test_match_voice_macro_supports_open_loop_commands() -> None:
    assert match_voice_macro("check open loops")["macro"] == "check_open_loops"
    assert match_voice_macro("Hey Kiri, check my deadlines.")["macro"] == "check_open_loops"
    assert match_voice_macro("kiri resolve the open loop")["macro"] == "resolve_open_loop"
    assert match_voice_macro("mark loop done")["macro"] == "resolve_open_loop"
    assert match_voice_macro("snooze reminder")["macro"] == "snooze_open_loop"
    assert match_voice_macro("remind me later")["macro"] == "snooze_open_loop"
    # Existing macros remain intact
    assert match_voice_macro("open workbench")["macro"] == "open_workbench"


def test_assess_open_loop_deadline_filters_and_ranks() -> None:
    now_ts = 1_700_000_000.0
    day = 86400.0

    fresh = {
        "id": 1,
        "topic": "Fresh task",
        "context_summary": "Still plenty of time",
        "source_trust": "user_explicit",
        "status": "open",
        "priority": 8,
        "surface_count": 0,
        "unresolved_tension": 0.2,
        "created_at": now_ts - 2 * day,
    }
    assert evs.assess_open_loop_deadline(fresh, now_wall=now_ts) is None

    untrusted = {**fresh, "id": 2, "source_trust": "external_untrusted", "created_at": now_ts - 13 * day}
    assert evs.assess_open_loop_deadline(untrusted, now_wall=now_ts) is None

    expired = {**fresh, "id": 3, "created_at": now_ts - 15 * day}
    assert evs.assess_open_loop_deadline(expired, now_wall=now_ts) is None

    cooling = {**fresh, "id": 4, "created_at": now_ts - 13 * day, "cooldown_until": now_ts + 3600.0}
    assert evs.assess_open_loop_deadline(cooling, now_wall=now_ts) is None

    high_tension = {
        **fresh,
        "id": 5,
        "topic": "High tension task",
        "priority": 6,
        "unresolved_tension": 0.85,
        "created_at": now_ts - 11.5 * day,
    }
    ht_eval = evs.assess_open_loop_deadline(high_tension, now_wall=now_ts)
    assert ht_eval is not None
    assert ht_eval.reason == "high_tension_stalled"

    imminent = {
        **fresh,
        "id": 6,
        "topic": "Submit lab report",
        "priority": 9,
        "surface_count": 2,
        "deadline_at": now_ts + 2 * 3600.0,
    }
    im_eval = evs.assess_open_loop_deadline(imminent, now_wall=now_ts)
    assert im_eval is not None
    assert im_eval.reason == "deadline_imminent"
    assert im_eval.urgency > ht_eval.urgency


def test_trigger_deadline_voice_callback_and_cooldown(tmp_path: Path) -> None:
    now_ts = 1_700_000_000.0
    day = 86400.0
    store = _make_store(tmp_path, now_ts)
    loop = store.create_open_loop(
        topic="Finish thesis outline",
        context_summary="Needs final section review before deadline",
        source_type="user_chat",
        source_trust="user_explicit",
        priority=9,
        unresolved_tension=0.8,
        now=now_ts - 13.5 * day,
    )

    captured_cb: list[tuple[str, evs.DeadlineAssessment]] = []
    captured_voice: list[str] = []
    ve = VoiceEngine()
    ve.set_deadline_nudge_callback(captured_voice.append)

    res = evs.trigger_deadline_voice_callback(
        store,
        voice_engine=ve,
        voice_callback=lambda txt, a: captured_cb.append((txt, a)),
        now_wall=now_ts,
        grounded_locked=True,
    )
    assert res["triggered"] is True
    assert res["macro"] == "check_open_loops"
    assert res["loop_id"] == loop["id"]
    assert res["dispatched"] is True
    assert res["surfaced"] is True
    assert len(captured_cb) == 1
    assert len(captured_voice) == 1
    assert "Gentle check-in" in captured_voice[0]
    assert "Finish thesis outline" in captured_voice[0]

    # Cooldown prevents immediate duplicate nudge
    res2 = evs.trigger_deadline_voice_callback(
        store,
        voice_engine=ve,
        voice_callback=lambda txt, a: captured_cb.append((txt, a)),
        now_wall=now_ts + 60.0,
    )
    assert res2["triggered"] is False
    assert res2["reason"] == "no_stalled_deadline_loops"
    assert len(captured_cb) == 1
    store.close()


def test_handle_voice_deadline_transcript_macros_and_whisper(tmp_path: Path, monkeypatch) -> None:
    now_ts = 1_700_000_000.0
    day = 86400.0
    store = _make_store(tmp_path, now_ts)
    ve = VoiceEngine()
    spoken: list[str] = []
    ve.set_deadline_nudge_callback(spoken.append)

    # Create a novel open loop via spoken deadline intent (via offline whisper stub)
    monkeypatch.setattr(evs, "transcribe_local_whisper", lambda _wav, model_size="base": "remind me to ship the release notes by Friday")
    created_res = evs.handle_voice_deadline_transcript(
        store,
        wav_bytes=b"RIFFfakewav",
        voice_engine=ve,
        now_wall=now_ts - 13.5 * day,
    )
    assert created_res["action"] == "created_open_loop"
    assert created_res["created"] is True
    created_id = created_res["loop"]["id"]

    # Repeating the same spoken intent should not duplicate
    dup_res = evs.handle_voice_deadline_transcript(
        store,
        transcript="remind me to ship the release notes by Friday",
        now_wall=now_ts - 13.0 * day,
    )
    assert dup_res["created"] is False

    # Snooze via voice macro
    snooze_res = evs.handle_voice_deadline_transcript(
        store,
        transcript="hey kiri snooze open loop",
        voice_engine=ve,
        now_wall=now_ts,
    )
    assert snooze_res["action"] == "snooze_open_loop"
    assert snooze_res["snoozed"] is True
    assert snooze_res["loop_id"] == created_id

    # Resolve via voice macro
    resolve_res = evs.handle_voice_deadline_transcript(
        store,
        transcript="resolve open loop",
        voice_engine=ve,
        now_wall=now_ts + 10.0,
    )
    assert resolve_res["action"] == "resolve_open_loop"
    assert resolve_res["resolved"] is True
    assert resolve_res["loop_id"] == created_id
    assert store.list_open_loops(statuses=("open", "surfaced")) == []
    assert len(spoken) == 2
    store.close()


def test_episodic_engine_wiring_and_privacy_gate(tmp_path: Path) -> None:
    now_ts = 1_700_000_000.0
    day = 86400.0
    store = _make_store(tmp_path, now_ts)
    loop = store.create_open_loop(
        topic="Prepare sprint demo",
        context_summary="Slides need polishing before review",
        source_type="user_chat",
        source_trust="user_explicit",
        priority=8,
        now=now_ts - 13.2 * day,
    )

    events: list[tuple[str, evs.DeadlineAssessment]] = []
    engine = EpisodicEngine(
        EpisodicConfig(enabled=True),
        now_dt_provider=lambda: datetime.fromtimestamp(now_ts),
        wall_clock=lambda: now_ts,
        voice_deadline_callback=lambda txt, a: events.append((txt, a)),
    )

    # Privacy mode blocks voice deadline nudge
    priv_state = CompanionState(privacy_mode=True)
    blocked = engine.check_open_loop_deadlines_for_voice(store, state=priv_state)
    assert blocked["triggered"] is False
    assert blocked["reason"] == "privacy_mode"
    assert events == []

    # Live open-loop callback dispatches voice reminder without double-surfacing
    res = asyncio.run(engine.build_and_consume_open_loop_callback(store, None, state=CompanionState()))
    assert res is not None
    _text, _pose, updated_loop = res
    assert updated_loop["id"] == loop["id"]
    assert int(updated_loop["surface_count"]) == 1
    assert len(events) == 1
    assert "Prepare sprint demo" in events[0][0]
    store.close()
