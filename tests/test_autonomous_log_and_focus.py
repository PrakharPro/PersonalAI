from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import sqlite_vec

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain
from core.bus import Event, EventBus, MAX_SYSTEM_EVENTS
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate
from core.loader import PluginLoader
from core.memory import ACTIVITY_ACTION_TYPES, HashingEmbedder, MemoryStore
from core.state import CompanionState

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POOL_PATH = PROJECT_ROOT / "data" / "dialogue_pool.json"


async def test_config_migration_and_plugin_loader(tmp_path: Path) -> None:
    assert "contract_auto_set" in ACTIVITY_ACTION_TYPES
    assert "contract_auto_dismissed" in ACTIVITY_ACTION_TYPES

    # Simulate an older DB whose assistant_activity_log CHECK lacks contract_auto_*
    old_db = tmp_path / "old_act.db"
    embedder = HashingEmbedder(dim=256)
    conn = sqlite3.connect(str(old_db))
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.executescript(
        f"""
        PRAGMA journal_mode=WAL;
        CREATE TABLE memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE memories (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            category         TEXT NOT NULL,
            content          TEXT NOT NULL,
            provenance       TEXT NOT NULL CHECK (provenance IN ('user_explicit', 'system_observed', 'assistant_inferred', 'external_untrusted')),
            importance       INTEGER NOT NULL DEFAULT 5 CHECK (importance BETWEEN 1 AND 10),
            created_at       REAL NOT NULL,
            last_accessed_at REAL NOT NULL,
            valid_from       REAL NOT NULL,
            valid_to         REAL NULL,
            superseded_by    INTEGER NULL REFERENCES memories(id) ON DELETE SET NULL,
            is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
            pending_followup INTEGER NOT NULL DEFAULT 0 CHECK (pending_followup IN (0, 1)),
            metadata         TEXT NOT NULL DEFAULT '{{}}'
        );
        CREATE TABLE focus_sessions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            goal              TEXT NOT NULL,
            started_at        REAL NOT NULL,
            ended_at          REAL NULL,
            status            TEXT NOT NULL CHECK (status IN ('completed', 'cancelled')),
            distraction_count INTEGER NOT NULL DEFAULT 0 CHECK (distraction_count >= 0),
            notes             TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE assistant_activity_log (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at     TEXT NOT NULL,
            action_type    TEXT NOT NULL CHECK (action_type IN (
                'memory_add', 'memory_forget', 'memory_clear_category',
                'memory_supersede', 'memory_restore',
                'contract_set', 'contract_complete', 'contract_cancel',
                'tutor_help', 'vision_help', 'quiz_asked',
                'snark_lock', 'privacy_mode', 'autonomous_quip'
            )),
            summary        TEXT NOT NULL,
            target_ids     TEXT NULL,
            trigger_source TEXT NOT NULL CHECK (trigger_source IN (
                'user_chat', 'study_copilot', 'proactive_rule', 'system'
            ))
        );
        INSERT INTO assistant_activity_log (created_at, action_type, summary, target_ids, trigger_source)
        VALUES ('2026-12-11T10:00:00.000000Z', 'memory_add', 'Kept prior row', '[1]', 'user_chat');
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            content, category UNINDEXED, content='memories', content_rowid='id', tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE vec_memories USING vec0(
            memory_id INTEGER PRIMARY KEY, embedding float[256] distance_metric=cosine
        );
        INSERT INTO memory_meta(key, value) VALUES ('embedder_dim', '256');
        INSERT INTO memory_meta(key, value) VALUES ('embedder_name', '{embedder.name}');
        INSERT INTO memory_meta(key, value) VALUES ('schema_version', '2');
        """
    )
    conn.commit()
    conn.close()

    store = MemoryStore(db_path=old_db, embedder=embedder)
    store.initialize()
    try:
        assert store.get_meta("schema_version") == "7"
        rid1 = store.log_activity("contract_auto_set", "Auto-started VS Code", trigger_source="proactive_rule")
        rid2 = store.log_activity("contract_auto_dismissed", "Dismissed auto-focus", trigger_source="user_chat")
        assert rid1 > 0 and rid2 > rid1
        rows = store.get_activity_log(limit=10)
        assert [r["summary"] for r in rows] == [
            "Dismissed auto-focus",
            "Auto-started VS Code",
            "Kept prior row",
        ]
    finally:
        store.close()

    # PluginLoader discovers and loads the streamlined v5 plugin set cleanly
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    dialogue = DialogueEngine.from_file(POOL_PATH)
    memory = MemoryStore(db_path=tmp_path / "loader.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain({"api_key_env": "TEST_DF_ALF_UNUSED"})
    gate = InterruptionGate(bus=bus, state=state, dialogue=dialogue, brain=brain, memory=memory)
    await gate.start()
    loader = PluginLoader(
        bus=bus,
        config_path=PROJECT_ROOT / "plugins.toml",
        plugins_root=PROJECT_ROOT / "plugins",
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )
    loader.global_config.setdefault("reactions", {}).setdefault("avatar_ws", {})["port"] = 0
    loader.global_config.setdefault("senses", {}).setdefault("browser_bridge", {})["port"] = 0
    try:
        await loader.start_all()
        assert loader.load_errors == []
        assert "rule.brain_chat" in loader.loaded_plugins
        assert "rule.episodic_recall" in loader.loaded_plugins
        assert "sense.system_vitals" in loader.loaded_plugins
    finally:
        await loader.stop_all()
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


async def test_nervous_system_ring_buffer_bounds_and_sanitization() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)

    def _bad_handler(_ev: Event) -> None:
        raise RuntimeError("secret sk-1234567890abcdef1234567890")

    bus.subscribe("sense.power.low_battery", _bad_handler, name="broken_plugin")

    try:
        for i in range(MAX_SYSTEM_EVENTS + 25):
            await bus.publish(
                Event(
                    topic="sense.browser.active_tab",
                    payload={
                        "domain": "docs.python.org",
                        "title": f"AsyncIO {i} Bearer secretToken1234567890",
                    },
                    source="browser_bridge",
                )
            )
        await bus.publish(
            Event(
                topic="sense.fullscreen.exited",
                payload={"process": "game.exe", "duration_s": 1200},
                source="win32_window",
            )
        )
        await bus.publish(
            Event(
                topic="sense.power.low_battery",
                payload={"battery_percent": 15, "on_ac": False},
                source="system_vitals",
            )
        )
        await bus.publish(
            Event(
                topic="state.contract.set",
                payload={"goal": "Fix memory leak", "inferred": True, "source": "assistant_auto"},
                source="brain_chat",
            )
        )
        await bus.drain()

        assert len(bus._system_events) == MAX_SYSTEM_EVENTS
        events = state.get_recent_system_events(limit=10)
        assert len(events) == 10
        joined = json.dumps(events)
        assert "secretToken1234567890" not in joined
        assert "sk-1234567890abcdef1234567890" not in joined
        assert any(e["event_name"] == "plugin.error" and "RuntimeError" in e["summary"] for e in events)
        assert any(e["event_name"] == "state.contract.set" and "inferred=true" in e["summary"] for e in events)
    finally:
        state.detach()
        await bus.shutdown()


def test_static_system_prompt_prefix_invariance() -> None:
    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")

    brain = HybridBrain({"api_key_env": "TEST_DF_ALF_PREFIX"})
    m1 = brain.build_messages(
        "hi",
        context=BrainContext(actions_allowed=True),
    )
    m2 = brain.build_messages(
        "hi again",
        context=BrainContext(actions_allowed=False, active_window_title="main.py"),
    )
    m3 = brain.build_messages(
        "ambient",
        context=BrainContext(actions_allowed=False),
        include_history=False,
    )
    assert m1[0]["content"] is STATIC_SYSTEM_PROMPT
    assert m2[0]["content"] is STATIC_SYSTEM_PROMPT
    assert m3[0]["content"] is STATIC_SYSTEM_PROMPT
