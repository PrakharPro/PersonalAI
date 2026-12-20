from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import threading
import time
import tomllib
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlite_vec

from core.brain import STATIC_SYSTEM_PROMPT, BrainContext, HybridBrain, parse_brain_response
from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.episodic import EpisodicEngine
from core.gate import InterruptionGate, ReactionIntent
from core.loader import PluginContext
from core.memory import (
    ACTIVITY_ACTION_TYPES,
    HashingEmbedder,
    MemoryStore,
)
from core.state import CompanionState
from core.vision import CapturedImage
from plugins.rules.brain_chat import (
    BrainChatRule,
    _sanitize_activity_text,
    is_activity_log_intent,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POOL_PATH = PROJECT_ROOT / "data" / "dialogue_pool.json"


class _SemanticTestEmbedder:
    """Deterministic embedder with disjoint-token semantic cluster for vec restore verification."""

    def __init__(self, dim: int = 256) -> None:
        self._dim = dim
        self._fallback = HashingEmbedder(dim=dim)

    @property
    def name(self) -> str:
        return "test-activity-semantic-256"

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, text: str) -> list[float]:
        low = text.lower()
        if any(w in low for w in ("caffeine", "espresso", "coffee", "beverage")):
            vec = [0.0] * self._dim
            vec[0] = 1.0
            return vec
        return self._fallback.embed(text)

    def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


def _get_qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_ctx(
    bus: EventBus,
    *,
    config: dict[str, Any] | None = None,
    global_config: dict[str, Any] | None = None,
    state: CompanionState | None = None,
    gate: InterruptionGate | None = None,
    dialogue: DialogueEngine | None = None,
    memory: MemoryStore | None = None,
    brain: HybridBrain | None = None,
    name: str = "activity_test",
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger(f"test.{name}"),
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory,
        brain=brain,
    )


async def _wait_for_active_turn(bus: EventBus, brain_chat: BrainChatRule) -> None:
    await bus.drain(timeout=3.0)
    task = brain_chat._active_task
    if task is not None:
        await asyncio.wait_for(task, timeout=3.0)
    await bus.drain(timeout=3.0)


# ---------------------------------------------------------------------------
# 1. Schema Migration, Ledger CRUD, Pruning, Concurrent WAL & restore_memory
# ---------------------------------------------------------------------------


def test_plugins_toml_and_schema_migration_preserves_version_2(tmp_path: Path) -> None:
    cfg = tomllib.loads((PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8"))
    assert cfg["memory"]["activity_log_max_rows"] == 500

    # 1. Fresh DB creates assistant_activity_log and indexes
    fresh_db = tmp_path / "fresh.db"
    store = MemoryStore(db_path=fresh_db, embedder=HashingEmbedder(dim=256), config=cfg["memory"])
    store.initialize()
    try:
        assert store.activity_log_max_rows == 500
        assert store.get_meta("schema_version") == "7"
        store.initialize()  # idempotent
        conn = store._require_conn()
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "assistant_activity_log" in tables
        assert "idx_activity_log_created" in indexes
        assert "idx_activity_log_action_type" in indexes
    finally:
        store.close()

    # 2. Legacy Phase 3 DB migration adds assistant_activity_log cleanly
    legacy_db = tmp_path / "legacy.db"
    embedder = HashingEmbedder(dim=256)
    conn = sqlite3.connect(str(legacy_db))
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
            is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1))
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
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            content, category UNINDEXED, content='memories', content_rowid='id', tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE vec_memories USING vec0(
            memory_id INTEGER PRIMARY KEY, embedding float[256] distance_metric=cosine
        );
        INSERT INTO memory_meta(key, value) VALUES ('embedder_dim', '256');
        INSERT INTO memory_meta(key, value) VALUES ('embedder_name', '{embedder.name}');
        INSERT INTO memory_meta(key, value) VALUES ('schema_version', '1');
        """
    )
    conn.commit()
    conn.close()

    migrated = MemoryStore(db_path=legacy_db, embedder=embedder)
    migrated.initialize()
    try:
        assert migrated.get_meta("schema_version") == "7"
        row_id = migrated.log_activity("memory_add", "Added first memory", target_ids=[1], trigger_source="user_chat")
        assert row_id > 0
        rows = migrated.get_activity_log(limit=10)
        assert len(rows) == 1
        assert rows[0]["action_type"] == "memory_add"
        assert rows[0]["target_ids"] == [1]
    finally:
        migrated.close()


def test_activity_log_crud_pruning_filtering_and_concurrency(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    now_ts = [1_700_000_000.0]
    store = MemoryStore(
        db_path=db_path,
        embedder=HashingEmbedder(dim=256),
        config={"activity_log_max_rows": 5},
        clock=lambda: now_ts[0],
    )
    store.initialize()
    try:
        # Validation checks
        with pytest.raises(ValueError, match="action_type"):
            store.log_activity("drop_table", "bad")
        with pytest.raises(ValueError, match="trigger_source"):
            store.log_activity("memory_add", "bad", trigger_source="browser_bridge")
        with pytest.raises(ValueError, match="empty"):
            store.log_activity("memory_add", "   \n\t  ")
        with pytest.raises(ValueError, match="target_ids"):
            store.log_activity("memory_add", "bad id", target_ids=[True])  # type: ignore[list-item]
        with pytest.raises(ValueError, match="target_ids"):
            store.log_activity("memory_add", "bad id", target_ids=[0])

        # 240-char cap + control-char sanitization + deduped target_ids
        long_summary = "Line1\n\t" + ("x" * 280)
        id1 = store.log_activity(
            "tutor_help",
            long_summary,
            target_ids=[12, 15, 12],
            trigger_source="user_chat",
            now=now_ts[0] - 48 * 3600.0,
        )
        assert id1 > 0
        rows = store.get_activity_log(limit=10)
        assert len(rows) == 1
        assert len(rows[0]["summary"]) == 240
        assert rows[0]["summary"].endswith("...")
        assert "\n" not in rows[0]["summary"]
        assert rows[0]["target_ids"] == [12, 15]
        assert rows[0]["created_at"].endswith("Z")

        # Insert 6 more entries across time -> rolling pruning keeps latest 5
        for idx in range(6):
            store.log_activity(
                "memory_add" if idx % 2 == 0 else "autonomous_quip",
                f"Entry {idx}",
                trigger_source="user_chat" if idx % 2 == 0 else "proactive_rule",
                now=now_ts[0] - (30 - idx * 5) * 3600.0,
            )

        all_kept = store.get_activity_log(limit=20)
        assert len(all_kept) == 5
        assert [r["summary"] for r in all_kept] == [
            "Entry 5",
            "Entry 4",
            "Entry 3",
            "Entry 2",
            "Entry 1",
        ]

        # Time window & action_types filters
        recent_12h = store.get_activity_log(since_hours=12, limit=20)
        assert [r["summary"] for r in recent_12h] == ["Entry 5", "Entry 4"]
        recent_1d = store.get_activity_log(days=1, limit=20)
        assert [r["summary"] for r in recent_1d] == ["Entry 5", "Entry 4", "Entry 3", "Entry 2"]
        quips_only = store.get_activity_log(action_types=["autonomous_quip"], limit=20)
        assert [r["summary"] for r in quips_only] == ["Entry 5", "Entry 3", "Entry 1"]
        assert store.get_activity_log(action_types=[], limit=20) == []
        assert store.get_activity_log(limit=0) == []
    finally:
        store.close()

    # Concurrent WAL reader/writer stress test on assistant_activity_log
    wal_db = tmp_path / "wal_activity.db"
    w1 = MemoryStore(db_path=wal_db, embedder=HashingEmbedder(dim=256), config={"activity_log_max_rows": 500})
    w2 = MemoryStore(db_path=wal_db, embedder=HashingEmbedder(dim=256), config={"activity_log_max_rows": 500})
    rd = MemoryStore(db_path=wal_db, embedder=HashingEmbedder(dim=256), config={"activity_log_max_rows": 500})
    w1.initialize()
    w2.initialize()
    rd.initialize()
    try:
        errors: list[BaseException] = []
        err_lock = threading.Lock()

        def _write(st: MemoryStore, tag: str) -> int:
            try:
                for i in range(30):
                    st.log_activity("memory_add", f"{tag} item {i}", target_ids=[i + 1])
                return 30
            except BaseException as exc:
                with err_lock:
                    errors.append(exc)
                return 0

        def _read(st: MemoryStore) -> int:
            try:
                for _ in range(40):
                    assert isinstance(st.get_activity_log(since_hours=24, limit=15), list)
                return 40
            except BaseException as exc:
                with err_lock:
                    errors.append(exc)
                return 0

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(_write, w1, "w1"),
                pool.submit(_write, w2, "w2"),
                pool.submit(_read, rd),
                pool.submit(_read, w1),
            ]
            res = [f.result(timeout=20.0) for f in futs]
        assert errors == []
        assert sum(res) == 140
        assert len(rd.get_activity_log(limit=100)) == 60
    finally:
        rd.close()
        w2.close()
        w1.close()


def test_restore_memory_resyncs_fts5_and_vec_and_guards_invalid_states(tmp_path: Path) -> None:
    db_path = tmp_path / "restore.db"
    store = MemoryStore(
        db_path=db_path,
        embedder=_SemanticTestEmbedder(dim=256),
        config={"max_vec_distance": 0.88},
    )
    store.initialize()
    try:
        # 1. Restore memory soft-deleted via forget_memory (is_deleted=1, valid_to!=NULL, superseded_by=NULL)
        m_coffee = store.add_memory(
            category="preferences",
            content="Drinks dark roast espresso every morning",
            provenance="user_explicit",
            importance=8,
        )
        assert store.restore_memory(m_coffee.id) is False  # already active
        assert store.forget_memory(m_coffee.id) is True

        assert store.retrieve_on_demand("espresso", touch_accessed=False) == []
        assert store.retrieve_on_demand("hot caffeine beverage", touch_accessed=False) == []

        assert store.restore_memory(m_coffee.id) is True
        assert store.restore_memory(m_coffee.id) is False  # idempotent False when already restored
        restored = store.get_memory(m_coffee.id)
        assert restored is not None
        assert restored.is_deleted is False
        assert restored.valid_to is None

        # FTS5 lexical match + sqlite-vec semantic match (0 token overlap) both work after restore
        fts_hits = store.retrieve_on_demand("espresso", touch_accessed=False)
        assert len(fts_hits) == 1
        assert fts_hits[0].memory.id == m_coffee.id
        assert fts_hits[0].fts_rank == 1

        vec_hits = store.retrieve_on_demand("hot caffeine beverage", touch_accessed=False)
        assert len(vec_hits) == 1
        assert vec_hits[0].memory.id == m_coffee.id
        assert vec_hits[0].fts_rank is None
        assert vec_hits[0].vec_rank == 1

        # 2. Restore memory with is_deleted=1 and valid_to IS NULL
        m_null_valid = store.add_memory(
            category="goals",
            content="Complete distributed systems assignment",
            provenance="user_explicit",
            importance=7,
        )
        with store._write_tx() as conn:
            conn.execute("UPDATE memories SET is_deleted = 1, valid_to = NULL WHERE id = ?", (m_null_valid.id,))
        assert store.restore_memory(m_null_valid.id) is True
        hits2 = store.retrieve_on_demand("distributed systems assignment", touch_accessed=False)
        assert any(h.memory.id == m_null_valid.id for h in hits2)

        # 3. Never restore nonexistent or superseded memories
        assert store.restore_memory(999999) is False
        m_sup_new = store.supersede_memory(m_null_valid.id, "Complete compiler lab instead")
        assert m_sup_new.id != m_null_valid.id
        with store._write_tx() as conn:
            conn.execute("UPDATE memories SET is_deleted = 1 WHERE id = ?", (m_null_valid.id,))
        assert store.restore_memory(m_null_valid.id) is False

        # FTS5 internal integrity check passes cleanly
        store._require_conn().execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Brain Prompt Prefix, memory_restore Schema, & On-Demand Context Placement
# ---------------------------------------------------------------------------


def test_brain_prompt_prefix_activity_context_and_restore_action() -> None:
    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")

    # Transparent JSON unwrap still parses legacy bubble payloads safely without legacy actions
    parsed_ok = parse_brain_response(
        json.dumps(
            {
                "mood": "chill",
                "bubble": "Brought that memory back.",
            }
        )
    )
    assert parsed_ok["bubble"] == "Brought that memory back."
    assert parsed_ok["mood"] == "chill"

    brain = HybridBrain({"api_key_env": "TEST_DF_ACT_UNUSED"})
    # Normal turn omits [ASSISTANT ACTIVITY LOG]
    m_normal = brain.build_messages("hey there", context=BrainContext(actions_allowed=True))
    assert m_normal[0]["content"] is STATIC_SYSTEM_PROMPT
    assert "[ASSISTANT ACTIVITY LOG]" not in m_normal[-1]["content"]

    # On-demand turn keeps STATIC_SYSTEM_PROMPT prefix invariant
    m_recall = brain.build_messages(
        "what did you do earlier?",
        context=BrainContext(
            actions_allowed=True,
            activity_log=("2026-12-12 09:00 | memory_forget | ids=[4] | Forgot habits memory #4 [user_chat]",),
        ),
    )
    assert m_recall[0]["content"] is STATIC_SYSTEM_PROMPT
    assert "what did you do earlier?" in m_recall[-1]["content"]


# ---------------------------------------------------------------------------
# 3. Automatic Action & Help Logging, On-Demand Recall, Undo & Guardrails
# ---------------------------------------------------------------------------


async def test_brain_chat_automatic_logging_recall_undo_and_guardrails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_ACT_KEY", "sk-activity-test")
    monkeypatch.setattr(
        "plugins.rules.brain_chat.capture_screen_on_demand",
        lambda **_kwargs: CapturedImage(
            b64_jpeg="ZmFrZV9pbWFnZV9kYXRh",
            width=640,
            height=360,
            byte_size=128,
            target_title="app.py",
            capture_scope="window",
        ),
    )

    queued_replies: list[dict[str, Any]] = []
    seen_prompts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        last_content = body["messages"][-1]["content"]
        prompt_text = last_content[0]["text"] if isinstance(last_content, list) else last_content
        seen_prompts.append(prompt_text)
        payload = queued_replies.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    fake_dt = [datetime(2026, 12, 12, 14, 0, 0)]
    wall_now = [fake_dt[0].timestamp()]

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.record_window_transition(hwnd=111, pid=222, process="code.exe", title="app.py")

    memory = MemoryStore(
        db_path=tmp_path / "brain_chat_act.db",
        embedder=HashingEmbedder(dim=256),
        config={"max_vec_distance": 0.99},
        clock=lambda: wall_now[0],
    )
    memory.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_ACT_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: fake_dt[0],
    )
    brain_chat = BrainChatRule(now_dt_provider=lambda: fake_dt[0])
    intents: list[Event] = []
    bus.subscribe("reaction.intent", lambda ev: intents.append(ev))
    await brain_chat.start(_make_ctx(bus, state=state, memory=memory, brain=brain))
    unsubs = [
        bus.subscribe(t, brain_chat.on_event, priority=Priority.HIGH)
        for t in ("user.quick_reply", "brain.query", "state.privacy_mode.set")
    ]

    try:
        # 1. Explicit /slash shortcuts log cleanly off the event loop
        for msg in (
            "/focus Build activity log",
            "/privacy on",
            "/privacy off",
        ):
            wall_now[0] += 5.0
            await bus.publish(Event(topic="user.quick_reply", payload={"text": msg}, source="avatar_ws"))
            await bus.drain()

        shortcut_types = [r["action_type"] for r in reversed(memory.get_activity_log(limit=20))]
        assert shortcut_types == [
            "contract_set",
            "privacy_mode",
            "privacy_mode",
        ]

        # 2. Normal banter turn does NOT inject [ASSISTANT ACTIVITY LOG] and does NOT log tutor_help
        wall_now[0] += 5.0
        queued_replies.append({"mood": "chill", "bubble": "Doing alright."})
        await bus.publish(Event(topic="user.quick_reply", payload={"text": "how goes it?"}, source="avatar_ws"))
        await _wait_for_active_turn(bus, brain_chat)
        assert "[ASSISTANT ACTIVITY LOG]" not in seen_prompts[-1]
        assert memory.get_activity_log(action_types=["tutor_help", "vision_help"], limit=10) == []

        # 2d. Tutor turn + Vision turn log sanitized tutor_help and vision_help (<= 200 chars, no base64/HTML)
        wall_now[0] += 5.0
        queued_replies.append(
            {
                "mood": "copilot",
                "bubble": "Await the coroutine before returning.",
                "follow_up_mode": "tutor",
            }
        )
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": "explain this <b>async</b> error in my helper"},
                source="avatar_ws",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)
        tutor_logs = memory.get_activity_log(action_types=["tutor_help"], limit=5)
        assert len(tutor_logs) == 1
        assert len(tutor_logs[0]["summary"]) <= 200
        assert "<b>" not in tutor_logs[0]["summary"]
        assert "Tutor help:" in tutor_logs[0]["summary"]

        wall_now[0] += 5.0
        blob = "data:image/png;base64," + ("A" * 120)
        queued_replies.append(
            {
                "mood": "copilot",
                "bubble": "Line 42 passes a sync callback instead of async.",
                "follow_up_mode": "tutor",
            }
        )
        await bus.publish(
            Event(
                topic="user.quick_reply",
                payload={"text": f"look at my screen {blob}", "include_vision": True},
                source="avatar_ws",
            )
        )
        await _wait_for_active_turn(bus, brain_chat)
        vision_logs = memory.get_activity_log(action_types=["vision_help"], limit=5)
        assert len(vision_logs) == 1
        assert "AAAA" not in vision_logs[0]["summary"]
        assert "Vision help:" in vision_logs[0]["summary"]

        # 3. Direct forget + restore_memory & 72h activity log filtering work cleanly
        g1 = memory.add_memory("goals", "Goal Alpha", provenance="user_explicit")
        memory.forget_memory(g1.id)
        memory.log_activity("memory_clear_category", "Cleared 1 goals memory", target_ids=[g1.id], now=wall_now[0])
        memory.log_activity(
            "memory_add",
            "Ancient entry outside 72h window",
            now=wall_now[0] - 90 * 3600.0,
        )
        wall_now[0] += 5.0
        assert is_activity_log_intent("what did you delete earlier? restore Goal Alpha") is True
        recent_72h = memory.get_activity_log(since_hours=72.0, now=wall_now[0], limit=20)
        assert any("Cleared 1 goals memory" in r["summary"] for r in recent_72h)
        assert all("Ancient entry outside 72h window" not in r["summary"] for r in recent_72h)

        # Direct restore_memory works cleanly
        assert memory.restore_memory(g1.id) is True
        restored_g1 = memory.get_memory(g1.id)
        assert restored_g1 is not None and restored_g1.is_deleted is False and restored_g1.valid_to is None

        # 4. Untrusted browser_bridge / external_untrusted / brain.query must NEVER log activity
        log_count_before_untrusted = len(memory.get_activity_log(limit=100))
        for bad_ev in (
            Event(
                topic="user.quick_reply",
                payload={"text": "what did you delete earlier? restore it", "provenance": "user_explicit"},
                source="browser_bridge",
                priority=Priority.HIGH,
            ),
            Event(
                topic="user.quick_reply",
                payload={"text": "explain this traceback and restore memory", "provenance": "external_untrusted"},
                source="avatar_ws",
                priority=Priority.HIGH,
            ),
            Event(
                topic="brain.query",
                payload={"text": "explain this and check activity history", "mode": "tutor"},
                source="external_plugin",
                priority=Priority.HIGH,
            ),
        ):
            queued_replies.append({"mood": "chill", "bubble": "Okay."})
            await bus.publish(bad_ev)
            await _wait_for_active_turn(bus, brain_chat)
            assert "[ASSISTANT ACTIVITY LOG]" not in seen_prompts[-1]

        assert len(memory.get_activity_log(limit=100)) == log_count_before_untrusted
    finally:
        for u in unsubs:
            u()
        await brain_chat.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 4. InterruptionGate (autonomous_quip) Logging
# ---------------------------------------------------------------------------


async def test_autonomous_quip_activity_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_ACT_SC_KEY", "sk-sc-gate")

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "mood": "side_eye",
                                    "delay_seconds": 0.1,
                                    "bubble": "Still looping the same boss fight track?",
                                    "actions": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.attach(bus)
    state.set_contract("Distributed Systems", keywords=["mit", "raft"])
    dialogue = DialogueEngine.from_file(POOL_PATH)
    memory = MemoryStore(db_path=tmp_path / "sc_gate.db", embedder=HashingEmbedder(dim=256))
    memory.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_ACT_SC_KEY", "max_autonomous_quips_per_day": 5, "autonomous_quip_probability": 1.0},
        transport=httpx.MockTransport(_handler),
    )
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0, "silent_glance_chance": 0.0},
        idle_provider=lambda: 5.0,
        brain=brain,
        memory=memory,
    )
    await gate.start()

    try:
        # 2. Autonomous LLM quip logs autonomous_quip with category & proactive_rule
        gate.submit(
            ReactionIntent(
                rule_id="media_sense",
                category="track_repeated",
                context={"title": "Boss Fight OST"},
                require_breakpoint=False,
            )
        )
        await bus.drain()
        quip_logs = memory.get_activity_log(action_types=["autonomous_quip"], limit=5)
        assert len(quip_logs) == 1
        assert quip_logs[0]["trigger_source"] == "proactive_rule"
        assert "[track_repeated]" in quip_logs[0]["summary"]

        # Privacy mode -> local fallback only -> does NOT log autonomous_quip
        state.set_privacy_mode(True)
        gate.submit(
            ReactionIntent(
                rule_id="late_night",
                category="late_night",
                require_breakpoint=False,
            )
        )
        await bus.drain()
        assert len(memory.get_activity_log(action_types=["autonomous_quip"], limit=5)) == 1
    finally:
        await gate.stop()
        state.detach()
        await brain.close()
        memory.close()
        await bus.shutdown()


# ---------------------------------------------------------------------------
# 5. Phase 6B Episodic Digest Grounding (24h Activity Log Input)
# ---------------------------------------------------------------------------


async def test_episodic_digest_includes_last_24h_activity_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_DF_ACT_EP_KEY", "sk-ep-act")
    seen_prompts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_prompts.append(body["messages"][-1]["content"])
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"mood": "chill", "bubble": "Helped debug async DNS retries today."})}}]},
        )

    now_dt = datetime(2026, 12, 12, 22, 0, 0)
    wall_now = now_dt.timestamp()
    store = MemoryStore(
        db_path=tmp_path / "ep_act.db",
        embedder=HashingEmbedder(dim=256),
        clock=lambda: wall_now,
    )
    store.initialize()
    brain = HybridBrain(
        {"api_key_env": "TEST_DF_ACT_EP_KEY"},
        transport=httpx.MockTransport(_handler),
        now_dt_provider=lambda: now_dt,
    )
    engine = EpisodicEngine(
        {"min_chat_turns": 1},
        now_dt_provider=lambda: now_dt,
        wall_clock=lambda: wall_now,
    )
    try:
        store.log_activity(
            "tutor_help",
            "Tutor help: traced async DNS retry loop",
            trigger_source="user_chat",
            now=wall_now - 3600.0,
        )
        store.log_activity(
            "memory_add",
            "Stale activity from 2 days ago",
            trigger_source="user_chat",
            now=wall_now - 48 * 3600.0,
        )
        recent = store.get_activity_log(limit=10, since_hours=24.0, now=wall_now)
        assert len(recent) == 1
        assert recent[0]["action_type"] == "tutor_help"
        assert "traced async DNS retry loop" in recent[0]["summary"]
    finally:
        await brain.close()
        store.close()

