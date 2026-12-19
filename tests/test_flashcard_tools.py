from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import STATIC_SYSTEM_PROMPT
from core.bus import Event, EventBus
from core.self_model import build_static_capability_manifest
from core.tools.flashcard_tools import (
    DEFAULT_DECK,
    DEFAULT_EASE_FACTOR,
    DEFAULT_FLASHCARD_DB_FILENAME,
    MIN_EASE_FACTOR,
    VALID_REVIEW_GRADES,
    FlashcardStore,
    compute_sm2_schedule,
    register_flashcard_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


_BASE_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _make_registry(
    store: FlashcardStore | None = None,
    db_path: str | Path | None = None,
) -> ToolRegistry:
    reg = ToolRegistry()
    register_flashcard_tools(reg, store=store, db_path=db_path)
    return reg


def _parse_output(res: Any) -> dict[str, Any]:
    return json.loads(res.output)


# ---------------------------------------------------------------------------
# 1. Registration Metadata, ToolTiers & Strict OpenAI Schemas
# ---------------------------------------------------------------------------


def test_registration_metadata_and_openai_schemas() -> None:
    clock = _FakeClock(_BASE_NOW)
    store = FlashcardStore(":memory:", now_fn=clock)
    try:
        reg = _make_registry(store=store)
        expected_tools = {
            "flashcard_add",
            "flashcard_list",
            "flashcard_due",
            "flashcard_review",
            "flashcard_delete",
        }
        specs = {s.name: s for s in reg.list_specs(include_blocked=True)}
        assert expected_tools.issubset(specs.keys())

        for name in ("flashcard_add", "flashcard_review", "flashcard_delete"):
            spec = specs[name]
            assert spec.tier == ToolTier.SAFE_WRITE
            assert spec.mutating is True
            assert spec.worker_allowed is False
            assert spec.source == "flashcard"

        for name in ("flashcard_list", "flashcard_due"):
            spec = specs[name]
            assert spec.tier == ToolTier.READ_ONLY
            assert spec.mutating is False
            assert spec.worker_allowed is True
            assert spec.source == "flashcard"

        for name in expected_tools:
            schema = specs[name].to_openai_tool()["function"]["parameters"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert schema["required"] == sorted(schema["properties"].keys())

        grade_prop = specs["flashcard_review"].to_openai_tool()["function"]["parameters"]["properties"]["grade"]
        assert grade_prop["enum"] == list(VALID_REVIEW_GRADES)

        chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert chat_names == expected_tools

        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"flashcard_list", "flashcard_due"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Trust Modes & Worker Scope Enforcement
# ---------------------------------------------------------------------------


def test_trust_modes_and_worker_scope_enforcement() -> None:
    async def _run() -> None:
        clock = _FakeClock(_BASE_NOW)
        store = FlashcardStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)

            ctx_auto = ToolContext(trust_mode="full_auto")
            r_add = await reg.execute(
                "flashcard_add",
                {"front": "What is O(log n)?", "back": "Binary search time complexity"},
                ctx_auto,
            )
            assert r_add.ok is True
            cid = _parse_output(r_add)["card"]["id"]

            r_list = await reg.execute("flashcard_list", {}, ctx_auto)
            assert r_list.ok is True
            assert _parse_output(r_list)["count"] == 1

            r_due = await reg.execute("flashcard_due", {}, ctx_auto)
            assert r_due.ok is True
            assert _parse_output(r_due)["total_due"] == 1

            for mode in ("supervised", "plan"):
                ctx_mode = ToolContext(trust_mode=mode)
                assert (await reg.execute("flashcard_list", {}, ctx_mode)).ok is True
                assert (await reg.execute("flashcard_due", {}, ctx_mode)).ok is True

                for mut_name, mut_args in (
                    ("flashcard_add", {"front": "Q", "back": "A"}),
                    ("flashcard_review", {"id": cid, "grade": "good"}),
                    ("flashcard_delete", {"id": cid}),
                ):
                    r_denied = await reg.execute(mut_name, mut_args, ctx_mode)
                    assert r_denied.ok is False
                    assert r_denied.denied is True
                    assert r_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_approved = await reg.execute(
                    "flashcard_add",
                    {"front": f"Q-{mode}", "back": f"A-{mode}"},
                    ctx_mode,
                    approved=True,
                )
                assert r_approved.ok is True

            ctx_worker = ToolContext(trust_mode="full_auto")
            assert (await reg.execute("flashcard_list", {}, ctx_worker, scope="worker")).ok is True
            assert (await reg.execute("flashcard_due", {}, ctx_worker, scope="worker")).ok is True

            for mut_name, mut_args in (
                ("flashcard_add", {"front": "W", "back": "X"}),
                ("flashcard_review", {"id": cid, "grade": "good"}),
                ("flashcard_delete", {"id": cid}),
            ):
                rw = await reg.execute(mut_name, mut_args, ctx_worker, scope="worker")
                assert rw.ok is False
                assert rw.denied is True

            assert (await reg.execute("flashcard_delete", {"id": cid}, ctx_auto)).ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. File-Backed SQLite Persistence Across Reopen
# ---------------------------------------------------------------------------


def test_file_backed_persistence_across_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "flashcards.db"

    async def _run() -> None:
        clock = _FakeClock(_BASE_NOW)
        store1 = FlashcardStore(db_file, now_fn=clock)
        try:
            reg1 = _make_registry(store=store1)
            r_add = await reg1.execute(
                "flashcard_add",
                {
                    "front": "Capital of Japan",
                    "back": "Tokyo",
                    "deck": "Geography",
                    "tags": ["Asia", "Capitals"],
                },
                ToolContext(),
            )
            assert r_add.ok is True
            cid = _parse_output(r_add)["card"]["id"]

            r_rev = await reg1.execute(
                "flashcard_review",
                {"id": cid, "grade": "easy"},
                ToolContext(),
            )
            assert r_rev.ok is True
            reviewed = _parse_output(r_rev)["card"]
        finally:
            store1.close()

        assert db_file.exists()

        store2 = FlashcardStore(db_file, now_fn=clock)
        try:
            reg2 = _make_registry(store=store2)
            r_list = await reg2.execute("flashcard_list", {"deck": "geography"}, ToolContext())
            assert r_list.ok is True
            data = _parse_output(r_list)
            assert data["count"] == 1
            card = data["cards"][0]
            assert card["id"] == cid
            assert card["deck"] == "geography"
            assert card["tags"] == ["asia", "capitals"]
            assert card["repetitions"] == reviewed["repetitions"] == 1
            assert card["interval_days"] == reviewed["interval_days"] == 4
            assert card["ease_factor"] == reviewed["ease_factor"] == 2.65
            assert card["due_at"] == reviewed["due_at"] == "2026-06-19T12:00:00Z"
        finally:
            store2.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. CRUD, Normalization, Filtering, LIKE Escaping & Soft-Delete
# ---------------------------------------------------------------------------


def test_crud_normalization_filters_and_soft_delete(tmp_path: Path) -> None:
    db_file = tmp_path / "crud.db"

    async def _run() -> None:
        clock = _FakeClock(_BASE_NOW)
        store = FlashcardStore(db_file, now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            r1 = await reg.execute(
                "flashcard_add",
                {
                    "front": "  Line 1\r\nLine 2\x07  ",
                    "back": "  Answer\r\nDetails  ",
                    "deck": None,
                    "tags": ["  Python ", "python", "Core\nLang", "   ", "\x07", "Basics"],
                },
                ctx,
            )
            assert r1.ok is True
            c1 = _parse_output(r1)["card"]
            assert c1["deck"] == DEFAULT_DECK
            assert c1["front"] == "Line 1\nLine 2"
            assert c1["back"] == "Answer\nDetails"
            assert c1["tags"] == ["python", "core lang", "basics"]
            assert c1["ease_factor"] == DEFAULT_EASE_FACTOR
            assert c1["due_at"] == "2026-06-15T12:00:00Z"

            clock.advance(seconds=10)
            r2 = await reg.execute(
                "flashcard_add",
                {
                    "front": "What does 100% coverage mean?",
                    "back": "Every line ran under foo_bar tests",
                    "deck": "Testing",
                    "tags": ["qa"],
                },
                ctx,
            )
            c2 = _parse_output(r2)["card"]

            clock.advance(seconds=10)
            r3 = await reg.execute(
                "flashcard_add",
                {
                    "front": "What does 1000 ops mean?",
                    "back": "Benchmarked with fooxbar",
                    "deck": "Perf",
                    "tags": ["qa_lead"],
                },
                ctx,
            )
            c3 = _parse_output(r3)["card"]

            # Ordering: created_at DESC, id DESC
            all_res = await reg.execute("flashcard_list", {}, ctx)
            assert [c["id"] for c in _parse_output(all_res)["cards"]] == [c3["id"], c2["id"], c1["id"]]

            # Exact case-insensitive deck & tag filters
            deck_res = await reg.execute("flashcard_list", {"deck": "TESTING"}, ctx)
            assert [c["id"] for c in _parse_output(deck_res)["cards"]] == [c2["id"]]

            tag_res = await reg.execute("flashcard_list", {"tag": "QA"}, ctx)
            assert [c["id"] for c in _parse_output(tag_res)["cards"]] == [c2["id"]]

            # Query with LIKE wildcard escaping across front/back/deck/tags
            q_pct = await reg.execute("flashcard_list", {"query": "100%"}, ctx)
            assert [c["id"] for c in _parse_output(q_pct)["cards"]] == [c2["id"]]

            q_us = await reg.execute("flashcard_list", {"query": "foo_bar"}, ctx)
            assert [c["id"] for c in _parse_output(q_us)["cards"]] == [c2["id"]]

            q_deck = await reg.execute("flashcard_list", {"query": "perf"}, ctx)
            assert [c["id"] for c in _parse_output(q_deck)["cards"]] == [c3["id"]]

            q_tag = await reg.execute("flashcard_list", {"query": "core lang"}, ctx)
            assert [c["id"] for c in _parse_output(q_tag)["cards"]] == [c1["id"]]

            # Limit enforcement
            lim_res = await reg.execute("flashcard_list", {"limit": 2}, ctx)
            assert len(_parse_output(lim_res)["cards"]) == 2

            # Soft-delete removes from list and due, retains row in SQLite
            r_del = await reg.execute("flashcard_delete", {"id": c2["id"]}, ctx)
            assert r_del.ok is True
            del_data = _parse_output(r_del)
            assert del_data["deleted_id"] == c2["id"]
            assert del_data["deck"] == "testing"
            assert del_data["deleted_at"] == "2026-06-15T12:00:20Z"

            rem_ids = [c["id"] for c in _parse_output(await reg.execute("flashcard_list", {}, ctx))["cards"]]
            assert c2["id"] not in rem_ids

            due_ids = [c["id"] for c in _parse_output(await reg.execute("flashcard_due", {}, ctx))["cards"]]
            assert c2["id"] not in due_ids

            conn = sqlite3.connect(str(db_file))
            try:
                row = conn.execute(
                    "SELECT is_deleted, deleted_at FROM flashcards WHERE id = ?",
                    (c2["id"],),
                ).fetchone()
            finally:
                conn.close()
            assert row == (1, "2026-06-15T12:00:20Z")

            # Second delete and review on deleted card fail cleanly
            assert (await reg.execute("flashcard_delete", {"id": c2["id"]}, ctx)).ok is False
            assert (await reg.execute("flashcard_review", {"id": c2["id"], "grade": "good"}, ctx)).ok is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. SM-2 Scheduling & Due-Card Queries with Injected Clock
# ---------------------------------------------------------------------------


def test_sm2_scheduling_and_due_cards_with_injected_clock() -> None:
    async def _run() -> None:
        clock = _FakeClock(_BASE_NOW)
        store = FlashcardStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            r_good_card = await reg.execute("flashcard_add", {"front": "G", "back": "Good"}, ctx)
            good_id = _parse_output(r_good_card)["card"]["id"]

            r_easy_card = await reg.execute("flashcard_add", {"front": "E", "back": "Easy", "deck": "fast"}, ctx)
            easy_id = _parse_output(r_easy_card)["card"]["id"]

            r_hard_card = await reg.execute("flashcard_add", {"front": "H", "back": "Hard"}, ctx)
            hard_id = _parse_output(r_hard_card)["card"]["id"]

            r_again_card = await reg.execute("flashcard_add", {"front": "A", "back": "Again", "tags": ["tricky"]}, ctx)
            again_id = _parse_output(r_again_card)["card"]["id"]

            # All new cards are due immediately
            due0 = _parse_output(await reg.execute("flashcard_due", {}, ctx))
            assert due0["total_due"] == 4
            assert [c["id"] for c in due0["cards"]] == [good_id, easy_id, hard_id, again_id]

            # GOOD: 1d -> 6d -> 15d (ease stays 2.5)
            g1 = _parse_output(await reg.execute("flashcard_review", {"id": good_id, "grade": "good"}, ctx))["card"]
            assert (g1["repetitions"], g1["interval_days"], g1["ease_factor"]) == (1, 1, 2.5)
            assert g1["due_at"] == "2026-06-16T12:00:00Z"

            # EASY: 4d on first review, ease rises 2.5 -> 2.65
            e1 = _parse_output(await reg.execute("flashcard_review", {"id": easy_id, "grade": "easy"}, ctx))["card"]
            assert (e1["repetitions"], e1["interval_days"], e1["ease_factor"]) == (1, 4, 2.65)

            # HARD: 1d on first review, ease drops 2.5 -> 2.35
            h1 = _parse_output(await reg.execute("flashcard_review", {"id": hard_id, "grade": "hard"}, ctx))["card"]
            assert (h1["repetitions"], h1["interval_days"], h1["ease_factor"]) == (1, 1, 2.35)

            # AGAIN: reps=0, interval=1, lapses=1, ease drops 2.5 -> 2.3
            a1 = _parse_output(await reg.execute("flashcard_review", {"id": again_id, "grade": "again"}, ctx))["card"]
            assert (a1["repetitions"], a1["interval_days"], a1["ease_factor"], a1["lapses"]) == (0, 1, 2.3, 1)

            # 1 second before due_at: 0 cards due
            clock.advance(days=1, seconds=-1)
            due_early = _parse_output(await reg.execute("flashcard_due", {}, ctx))
            assert due_early["total_due"] == 0

            # Exactly at due_at (day 1): good, hard, again are due (easy is day 4)
            clock.advance(seconds=1)
            due_d1 = _parse_output(await reg.execute("flashcard_due", {"limit": 2}, ctx))
            assert due_d1["total_due"] == 3
            assert due_d1["count"] == 2
            assert [c["id"] for c in due_d1["cards"]] == [good_id, hard_id]

            # Tag filter on due cards
            due_tag = _parse_output(await reg.execute("flashcard_due", {"tag": "TRICKY"}, ctx))
            assert [c["id"] for c in due_tag["cards"]] == [again_id]

            # Day 1 reviews
            g2 = _parse_output(await reg.execute("flashcard_review", {"id": good_id, "grade": "good"}, ctx))["card"]
            assert (g2["repetitions"], g2["interval_days"], g2["ease_factor"]) == (2, 6, 2.5)

            h2 = _parse_output(await reg.execute("flashcard_review", {"id": hard_id, "grade": "hard"}, ctx))["card"]
            assert (h2["repetitions"], h2["interval_days"], h2["ease_factor"]) == (2, 3, 2.2)

            # Advance to day 4 for easy card's second review
            clock.advance(days=3)
            due_fast = _parse_output(await reg.execute("flashcard_due", {"deck": "FAST"}, ctx))
            assert [c["id"] for c in due_fast["cards"]] == [easy_id]
            e2 = _parse_output(await reg.execute("flashcard_review", {"id": easy_id, "grade": "easy"}, ctx))["card"]
            assert (e2["repetitions"], e2["interval_days"], e2["ease_factor"]) == (2, 8, 2.8)

            # Advance to day 7 for good card's third review: round(6 * 2.5) = 15d
            clock.advance(days=3)
            g3 = _parse_output(await reg.execute("flashcard_review", {"id": good_id, "grade": "good"}, ctx))["card"]
            assert (g3["repetitions"], g3["interval_days"], g3["ease_factor"]) == (3, 15, 2.5)

            # Repeated lapses floor ease_factor at MIN_EASE_FACTOR (1.3)
            ef = DEFAULT_EASE_FACTOR
            for _ in range(12):
                reps, interval, ef, _due, lapse = compute_sm2_schedule(
                    repetitions=2,
                    interval_days=6,
                    ease_factor=ef,
                    grade="again",
                    now_utc=_BASE_NOW,
                )
                assert reps == 0
                assert interval == 1
                assert lapse == 1
                assert ef >= MIN_EASE_FACTOR
            assert ef == MIN_EASE_FACTOR
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. EventBus Announcements
# ---------------------------------------------------------------------------


def test_event_bus_announcements_for_mutations_only() -> None:
    async def _run() -> None:
        bus = EventBus()
        bus.bind_loop(asyncio.get_running_loop())
        events: list[Event] = []
        bus.subscribe("flashcard.updated", lambda ev: events.append(ev))

        store = FlashcardStore(":memory:", now_fn=_FakeClock(_BASE_NOW))
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext(bus=bus)

            r_add = await reg.execute("flashcard_add", {"front": "Q", "back": "A", "deck": "Study"}, ctx)
            cid = _parse_output(r_add)["card"]["id"]
            await reg.execute("flashcard_list", {}, ctx)
            await reg.execute("flashcard_due", {}, ctx)
            await reg.execute("flashcard_review", {"id": cid, "grade": "good"}, ctx)
            await reg.execute("flashcard_delete", {"id": cid}, ctx)
            await bus.drain(timeout=2.0)

            assert [e.payload["action"] for e in events] == ["add", "review", "delete"]
            assert all(e.source == "flashcard" for e in events)
            assert all(e.payload["deck"] == "study" for e in events)
            assert events[1].payload["grade"] == "good"
            assert events[1].payload["interval_days"] == 1
            assert events[1].payload["ease_factor"] == 2.5
        finally:
            store.close()
            await bus.shutdown(timeout=1.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Validation Edge Cases
# ---------------------------------------------------------------------------


def test_validation_edge_cases() -> None:
    async def _run() -> None:
        store = FlashcardStore(":memory:", now_fn=_FakeClock(_BASE_NOW))
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            bad_add: list[dict[str, Any]] = [
                {"front": "", "back": "A"},
                {"front": "   \n ", "back": "A"},
                {"front": 123, "back": "A"},
                {"front": "Q", "back": ""},
                {"front": "Q", "back": "   \t "},
                {"front": "Q", "back": 456},
                {"front": "Q", "back": "A", "deck": 99},
                {"front": "Q", "back": "A", "tags": "not-a-list"},
                {"front": "Q", "back": "A", "tags": ["ok", 42]},
            ]
            for payload in bad_add:
                res = await reg.execute("flashcard_add", payload, ctx)
                assert res.ok is False, f"Expected failure for {payload!r}"
                assert _parse_output(res)["ok"] is False

            r_ok = await reg.execute("flashcard_add", {"front": "Q", "back": "A"}, ctx)
            cid = _parse_output(r_ok)["card"]["id"]

            for bad_grade in ("", "perfect", "skip", 5, None):
                res = await reg.execute("flashcard_review", {"id": cid, "grade": bad_grade}, ctx)
                assert res.ok is False

            for bad_id in (9999, 0, -1, True, False, 1.5, "xyz", None):
                assert (await reg.execute("flashcard_review", {"id": bad_id, "grade": "good"}, ctx)).ok is False
                assert (await reg.execute("flashcard_delete", {"id": bad_id}, ctx)).ok is False

            for bad_limit in (True, False, 0, -3, "abc", 2.5):
                assert (await reg.execute("flashcard_list", {"limit": bad_limit}, ctx)).ok is False
                assert (await reg.execute("flashcard_due", {"limit": bad_limit}, ctx)).ok is False

            assert (await reg.execute("flashcard_list", {"deck": 123}, ctx)).ok is False
            assert (await reg.execute("flashcard_list", {"query": 123}, ctx)).ok is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Context-Based Store Resolution
# ---------------------------------------------------------------------------


def test_context_store_resolution(tmp_path: Path) -> None:
    async def _run() -> None:
        reg = _make_registry()

        # ctx.state.flashcard_store
        state_store = FlashcardStore(":memory:", now_fn=_FakeClock(_BASE_NOW))
        try:
            ctx_state = ToolContext(state=SimpleNamespace(flashcard_store=state_store))
            assert (await reg.execute("flashcard_add", {"front": "S", "back": "State"}, ctx_state)).ok is True
            assert len(state_store.list_cards()) == 1
        finally:
            state_store.close()

        # ctx.global_config["flashcard"]["db_path"]
        cfg_db = tmp_path / "custom" / "my_cards.db"
        ctx_cfg = ToolContext(global_config={"flashcard": {"db_path": str(cfg_db)}})
        assert (await reg.execute("flashcard_add", {"front": "C", "back": "Config"}, ctx_cfg)).ok is True
        assert cfg_db.exists()
        assert _parse_output(await reg.execute("flashcard_list", {}, ctx_cfg))["count"] == 1

        # Sibling flashcards.db next to ctx.memory.db_path
        mem_dir = tmp_path / "mem_dir"
        mem_dir.mkdir(parents=True, exist_ok=True)
        ctx_mem = ToolContext(memory=SimpleNamespace(db_path=mem_dir / "memory.db"))
        assert (await reg.execute("flashcard_add", {"front": "M", "back": "Memory"}, ctx_mem)).ok is True
        assert (mem_dir / DEFAULT_FLASHCARD_DB_FILENAME).exists()
        assert _parse_output(await reg.execute("flashcard_list", {}, ctx_mem))["count"] == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Capability Manifest, STATIC_SYSTEM_PROMPT Invariance & main.py Wiring
# ---------------------------------------------------------------------------


def test_capability_manifest_static_prompt_and_main_wiring() -> None:
    prompt_before = STATIC_SYSTEM_PROMPT
    store = FlashcardStore(":memory:", now_fn=_FakeClock(_BASE_NOW))
    try:
        reg = _make_registry(store=store)
        manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
        assert "flashcard" in manifest
        assert STATIC_SYSTEM_PROMPT == prompt_before
        assert isinstance(STATIC_SYSTEM_PROMPT, str) and len(STATIC_SYSTEM_PROMPT) > 0
    finally:
        store.close()

    main_path = Path(__file__).resolve().parents[1] / "main.py"
    main_src = main_path.read_text(encoding="utf-8")
    assert "from core.tools.flashcard_tools import" in main_src
    assert "FlashcardStore(db_path=flashcard_db_path)" in main_src
    assert "register_flashcard_tools(tool_registry, store=flashcard_store)" in main_src
    assert "flashcard_store.close" in main_src
