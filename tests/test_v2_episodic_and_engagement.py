from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.episodic import (
    EpisodicConfig,
    EpisodicEngine,
    create_open_loop,
    expire_stale_open_loops,
    is_novel_memory_candidate,
    resolve_open_loop,
    select_next_open_loop_to_surface,
)
from core.gate import InterruptionGate, ReactionIntent
from core.memory import HashingEmbedder, MemoryStore, ProvenanceError
from core.state import CompanionState

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _StubConsolidationBrain:
    """Minimal active fast-provider stub supporting `build_messages` and `call_json`."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.privacy_mode = False
        self.calls: int = 0
        self.config = type("Cfg", (), {"enabled": True})()

    def build_messages(self, prompt: str, **_kwargs: Any) -> list[dict[str, str]]:
        return [{"role": "user", "content": prompt}]

    async def call_json(self, _messages: Any, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return {"data": self.payload}


async def test_sleep_time_consolidation_active_provider_and_vec_knn_dedup(tmp_path: Path) -> None:
    now_wall = [1_797_200_000.0]
    day_dt = datetime(2026, 12, 15, 22, 30)
    mem = MemoryStore(
        db_path=tmp_path / "episodic_sleep.db",
        embedder=HashingEmbedder(dim=128),
        clock=lambda: now_wall[0],
    )
    mem.initialize()
    try:
        # Seed existing memory so novelty check deduplicates near-identical candidates via vec_memories KNN
        mem.add_memory("preferences", "Prefers concise Python diffs without fluff", provenance="user_explicit", importance=8)
        assert is_novel_memory_candidate(mem, "Prefers concise Python diffs without fluff") is False
        assert is_novel_memory_candidate(mem, "Deploying FastAPI microservice on Fly.io") is True

        # Seed trusted chat turns & focus session for today
        for i in range(3):
            mem.append_chat_turn("user", f"Working on sqlite-vec RRF upgrade step {i}", now=now_wall[0] - 600 + i * 30)
        mem.record_focus_session(
            goal="Upgrade memory retrieval",
            started_at=now_wall[0] - 2400.0,
            ended_at=now_wall[0] - 600.0,
            status="completed",
            distraction_count=0,
        )

        # Open loop to be resolved during consolidation
        existing_loop = create_open_loop(
            mem,
            topic="Fix FTS5 tokenizer",
            context_summary="Migrate to porter unicode61",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=7,
            now=now_wall[0] - 3600.0,
        )

        brain = _StubConsolidationBrain(
            {
                "diary_entry": "Shipped the sqlite-vec + Porter FTS5 retrieval upgrade cleanly after a focused session.",
                "highlights": ["Porter FTS5 migration", "Zero-delay mood engine"],
                "self_belief_updates": ["Direct code diffs keep momentum high."],
                "durable_candidates": [
                    {"category": "preferences", "content": "Prefers concise Python diffs without fluff", "importance": 6},
                    {"category": "projects", "content": "Building Personal AI v5 hybrid retrieval stack", "importance": 7},
                ],
                "new_open_loops": [
                    {"topic": "Benchmark hybrid recall latency", "context_summary": "Verify p95 < 5ms", "priority": 6}
                ],
                "resolved_loop_ids": [existing_loop["id"]],
            }
        )
        state = CompanionState()
        engine = EpisodicEngine(
            EpisodicConfig(digest_idle_seconds=300.0, min_chat_turns=2),
            now_dt_provider=lambda: day_dt,
            wall_clock=lambda: now_wall[0],
        )

        # Below idle threshold -> skips (no LLM call)
        skipped = await engine.maybe_consolidate_sleep_time_diary(mem, brain, state=state, idle_seconds=60.0)
        assert skipped is None
        assert brain.calls == 0

        # Idle >= threshold runs on active fast provider (no DeepSeek off-peak lock-in!)
        res = await engine.maybe_consolidate_sleep_time_diary(mem, brain, state=state, idle_seconds=600.0)
        assert res is not None
        assert brain.calls == 1
        assert res["diary"]["diary_date"] == "2026-12-15"
        assert "sqlite-vec" in res["diary"]["entry_text"]
        assert existing_loop["id"] in res["resolved_loop_ids"]
        # Duplicate preference skipped, novel project promoted
        assert len(res["promoted_memories"]) == 1
        assert res["promoted_memories"][0].category == "projects"
        assert len(res["created_loops"]) == 1
        assert "Direct code diffs keep momentum high." in state.affect_engine.autobiographical_beliefs

        # Idempotent same-day second call does not re-call LLM
        res2 = await engine.maybe_consolidate_sleep_time_diary(mem, brain, state=state, idle_seconds=900.0)
        assert res2 is None
        assert brain.calls == 1
    finally:
        mem.close()


async def test_open_loops_day1_unlock_cap25_cooldown_and_expiry(tmp_path: Path) -> None:
    now_wall = [1_797_300_000.0]
    mem = MemoryStore(
        db_path=tmp_path / "open_loops_day1.db",
        embedder=HashingEmbedder(dim=64),
        clock=lambda: now_wall[0],
    )
    mem.initialize()
    try:
        # Provenance enforcement on open_loops
        with pytest.raises(ProvenanceError):
            create_open_loop(
                mem,
                topic="Injected",
                context_summary="Bad",
                source_type="user_chat",
                source_trust="external_untrusted",
            )

        # Cap is 25 active open loops (creating 27 retains top 25)
        created = []
        for i in range(27):
            now_wall[0] += 5.0
            created.append(
                create_open_loop(
                    mem,
                    topic=f"Task thread {i}",
                    context_summary=f"Details for thread {i}",
                    source_type="user_chat",
                    source_trust="user_explicit",
                    priority=1 if i < 2 else (9 if i == 26 else 5),
                    now=now_wall[0],
                )
            )
        active = mem.list_open_loops(statuses=("open", "surfaced"), limit=30)
        assert len(active) == 25
        active_ids = {lp["id"] for lp in active}
        assert created[0]["id"] not in active_ids and created[1]["id"] not in active_ids
        assert created[26]["id"] in active_ids

        # Day-1 unlock: even at familiarity tier="new" (0 qualified days), open-loop callback fires!
        engine = EpisodicEngine(
            EpisodicConfig(open_loop_cooldown_s=64800.0),
            now_dt_provider=lambda: datetime(2026, 12, 16, 9, 0),
            wall_clock=lambda: now_wall[0],
        )
        cb = await engine.build_and_consume_open_loop_callback(mem, brain=None, state=CompanionState())
        assert cb is not None
        text, pose, surfaced_loop = cb
        assert "Task thread 26" in text
        assert pose == "chill"
        assert surfaced_loop["surface_count"] == 1

        # Second callback same day blocked by daily once-per-day gate
        assert await engine.build_and_consume_open_loop_callback(mem, brain=None, state=CompanionState()) is None

        # Resolve and expire helpers work cleanly
        assert resolve_open_loop(mem, created[26]["id"], status="resolved", now=now_wall[0]) is True
        next_loop = select_next_open_loop_to_surface(mem, now_wall=now_wall[0])
        assert next_loop is not None and next_loop["id"] != created[26]["id"]
        expired = expire_stale_open_loops(mem, max_age_days=0, now=now_wall[0] + 100.0)
        assert expired >= 1
    finally:
        mem.close()


def test_anti_gaming_daily_engagement_and_zero_passive_inflation(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "engagement.db", embedder=HashingEmbedder(dim=64))
    mem.initialize()
    try:
        # 1 short chat does not qualify a day
        d1 = mem.record_daily_engagement("2026-12-01", trusted_chats_delta=1, meaningful_chats_delta=1)
        assert d1["qualified"] is False

        # 2 meaningful chats qualify the day
        d1b = mem.record_daily_engagement("2026-12-01", trusted_chats_delta=1, meaningful_chats_delta=1)
        assert d1b["qualified"] is True

        # Passive days with 0 chats/sessions never inflate qualified_days
        for day in range(2, 6):
            d_pass = mem.record_daily_engagement(f"2026-12-0{day}")
            assert d_pass["qualified"] is False
        summary = mem.get_v2_engagement_summary()
        assert summary["qualified_days"] == 1
        assert summary["v2_tier"] == "new"
    finally:
        mem.close()


async def test_interruption_gate_clamps_poses_to_grounded_when_snark_locked() -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.set_snark_lock(True, reason="user_chill")
    pool = DialogueEngine.from_file(PROJECT_ROOT / "data" / "dialogue_pool.json")
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=pool,
        config={"debounce_window_s": 0.0, "silence_floor_s": 0.0},
    )
    emitted: list[Event] = []
    bus.subscribe("avatar.bubble.show", lambda ev: emitted.append(ev))
    await gate.start()
    try:
        gate.submit(
            ReactionIntent(
                rule_id="test_rule",
                category="debug_spiral_help",
                pose="side_eye",
                mood="side_eye",
                text="Let's walk through the traceback together.",
                priority=Priority.HIGH,
                user_triggered=True,
                preserve_text_when_grounded=True,
            )
        )
        await bus.drain()
        assert len(emitted) == 1
        assert emitted[0].payload["pose"] == "grounded"
        assert emitted[0].payload["mood"] == "grounded"
    finally:
        await gate.stop()
        await bus.shutdown()
