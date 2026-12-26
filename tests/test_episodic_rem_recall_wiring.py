from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.brain import BrainContext, HybridBrain
import core.episodic as episodic_pkg
from core.episodic import (
    OPEN_LOOP_COOLDOWN_S,
    OPEN_LOOP_MAX_SURFACES,
    create_open_loop,
    expire_stale_open_loops,
    rem_recall_surface,
    resolve_open_loop,
    select_next_open_loop_to_surface,
    surface_open_loop,
)
from core.memory import HashingEmbedder, MemoryStore


def _make_memory(tmp_path: Path, name: str, now_wall: float) -> MemoryStore:
    mem = MemoryStore(
        db_path=tmp_path / name,
        embedder=HashingEmbedder(dim=64),
        clock=lambda: now_wall,
    )
    mem.initialize()
    return mem


def _make_stub_brain(memory: MemoryStore, now_box: list[float]) -> tuple[HybridBrain, list[list[dict[str, Any]]]]:
    captured_messages: list[list[dict[str, Any]]] = []
    brain = HybridBrain(
        {"enabled": True, "primary_provider": "gemini", "privacy_mode": False},
        now_dt_provider=lambda: datetime.fromtimestamp(now_box[0], tz=timezone.utc),
        memory_store=memory,
    )
    brain._gemini_api_key = "test-stub-key"

    async def _fake_call_cloud_full(messages: list[dict[str, Any]], **_kwargs: Any) -> tuple[Any, ...]:
        captured_messages.append(messages)
        return ("gemini", "stub-model", "Got it.", "", "", 10, 5, 0)

    brain._call_cloud_full = _fake_call_cloud_full  # type: ignore[method-assign]
    return brain, captured_messages


async def test_respond_surfaces_open_loop_even_when_ctx_open_loops_lines_non_empty(tmp_path: Path) -> None:
    now_box = [1_797_200_000.0]
    mem = _make_memory(tmp_path, "rem_non_empty.db", now_box[0])
    try:
        created = create_open_loop(
            mem,
            topic="Refactor cache eviction",
            context_summary="Verify TTL sweep avoids stalls",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=8,
            now=now_box[0] - 600.0,
        )
        brain, captured = _make_stub_brain(mem, now_box)
        ctx = BrainContext(open_loops_lines=("Existing pre-populated loop",))

        resp = await brain.respond("Checking in on today's work", context=ctx)
        assert resp.bubble == "Got it."
        assert brain.stats["rem_open_loops_surfaced"] == 1

        loops = mem.list_open_loops(statuses=("open", "surfaced"), limit=10)
        matched = next(lp for lp in loops if lp["id"] == created["id"])
        assert matched["status"] == "surfaced"
        assert matched["surface_count"] == 1
        assert matched["cooldown_until"] is not None

        assert len(captured) == 1
        rendered = "\n".join(str(m.get("content", "")) for m in captured[0])
        assert "Existing pre-populated loop" in rendered
        assert "[REM open-loop p8] Refactor cache eviction: Verify TTL sweep avoids stalls" in rendered
    finally:
        mem.close()


async def test_respond_deduplicates_already_present_topic_and_surfaces_next_eligible_loop(tmp_path: Path) -> None:
    now_box = [1_797_200_000.0]
    mem = _make_memory(tmp_path, "rem_dedup.db", now_box[0])
    try:
        high = create_open_loop(
            mem,
            topic="Fix FTS5 tokenizer",
            context_summary="Migrate to porter unicode61",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=9,
            now=now_box[0] - 1200.0,
        )
        low = create_open_loop(
            mem,
            topic="Benchmark recall latency",
            context_summary="Confirm p95 stays under 5ms",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=6,
            now=now_box[0] - 600.0,
        )
        brain, captured = _make_stub_brain(mem, now_box)
        ctx = BrainContext(open_loops_lines=("Fix FTS5 tokenizer — in progress",))

        await brain.respond("What should we tackle next?", context=ctx)
        assert brain.stats["rem_open_loops_surfaced"] == 1

        loops = {lp["id"]: lp for lp in mem.list_open_loops(statuses=("open", "surfaced"), limit=10)}
        assert loops[high["id"]]["surface_count"] == 0
        assert loops[low["id"]]["surface_count"] == 1

        rendered = "\n".join(str(m.get("content", "")) for m in captured[0])
        assert "Fix FTS5 tokenizer — in progress" in rendered
        assert "[REM open-loop p6] Benchmark recall latency: Confirm p95 stays under 5ms" in rendered
        assert "[REM open-loop p9]" not in rendered
    finally:
        mem.close()


async def test_respond_respects_cooldown_and_max_surfaces(tmp_path: Path) -> None:
    now_box = [1_797_200_000.0]
    mem = _make_memory(tmp_path, "rem_cooldown.db", now_box[0])
    try:
        created = create_open_loop(
            mem,
            topic="Audit SQLite indexes",
            context_summary="Check query plan for diary search",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=7,
            now=now_box[0] - 300.0,
        )
        brain, _ = _make_stub_brain(mem, now_box)

        await brain.respond("First turn")
        await brain.respond("Second turn within cooldown")
        loops = {lp["id"]: lp for lp in mem.list_open_loops(statuses=("open", "surfaced"), limit=10)}
        assert loops[created["id"]]["surface_count"] == 1

        for expected_count in range(2, OPEN_LOOP_MAX_SURFACES + 1):
            now_box[0] += OPEN_LOOP_COOLDOWN_S + 10.0
            await brain.respond(f"Turn {expected_count}")
            loops = {lp["id"]: lp for lp in mem.list_open_loops(statuses=("open", "surfaced"), limit=10)}
            assert loops[created["id"]]["surface_count"] == expected_count

        now_box[0] += OPEN_LOOP_COOLDOWN_S + 10.0
        await brain.respond("Turn after max surfaces")
        assert brain.stats["rem_open_loops_surfaced"] == OPEN_LOOP_MAX_SURFACES
    finally:
        mem.close()


async def test_respond_skips_rem_surfacing_in_privacy_isolated_or_non_user_reply(tmp_path: Path) -> None:
    now_box = [1_797_200_000.0]
    mem = _make_memory(tmp_path, "rem_guards.db", now_box[0])
    try:
        created = create_open_loop(
            mem,
            topic="Check nightly snapshot",
            context_summary="Verify backup checksum",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=8,
            now=now_box[0] - 300.0,
        )
        brain, _ = _make_stub_brain(mem, now_box)

        await brain.respond("Hidden", context=BrainContext(privacy_mode=True))
        await brain.respond("Isolated", context=BrainContext(isolate_from_kiri_persona=True))
        await brain.respond("Background", is_user_reply=False)

        loops = {lp["id"]: lp for lp in mem.list_open_loops(statuses=("open", "surfaced"), limit=10)}
        assert loops[created["id"]]["surface_count"] == 0
        assert brain.stats["rem_open_loops_surfaced"] == 0
    finally:
        mem.close()


def test_episodic_package_backward_compat_and_untrusted_filtering(tmp_path: Path) -> None:
    assert episodic_pkg.select_next_open_loop_to_surface is rem_recall_surface.select_next_open_loop_to_surface
    assert episodic_pkg.surface_open_loop is rem_recall_surface.surface_open_loop
    assert episodic_pkg.expire_stale_open_loops is rem_recall_surface.expire_stale_open_loops
    assert episodic_pkg.resolve_open_loop is rem_recall_surface.resolve_open_loop
    assert select_next_open_loop_to_surface is rem_recall_surface.select_next_open_loop_to_surface
    assert surface_open_loop is rem_recall_surface.surface_open_loop
    assert expire_stale_open_loops is rem_recall_surface.expire_stale_open_loops
    assert resolve_open_loop is rem_recall_surface.resolve_open_loop

    now_wall = 1_797_200_000.0
    mem = _make_memory(tmp_path, "rem_trust.db", now_wall)
    try:
        class _UntrustedStubMemory:
            def expire_stale_open_loops(self, **_kwargs: Any) -> int:
                return 0

            def list_open_loops(self, **_kwargs: Any) -> list[dict[str, Any]]:
                return [
                    {
                        "id": 999,
                        "topic": "Untrusted external note",
                        "context_summary": "Should never surface",
                        "source_type": "user_chat",
                        "source_trust": "external_untrusted",
                        "priority": 10,
                        "surface_count": 0,
                        "cooldown_until": None,
                        "created_at": now_wall - 100.0,
                    }
                ]

        assert select_next_open_loop_to_surface(_UntrustedStubMemory(), now_wall=now_wall) is None
    finally:
        mem.close()
