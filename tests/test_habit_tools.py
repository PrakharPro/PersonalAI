from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

from core.brain import STATIC_SYSTEM_PROMPT
from core.bus import Event
from core.self_model import build_static_capability_manifest
from core.tools.habit_tools import (
    DEFAULT_HABIT_DB_FILENAME,
    HabitStore,
    compute_habit_metrics,
    register_habit_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


_FIXED_NOW = datetime(2026, 6, 15, 18, 30, 0, tzinfo=timezone.utc)


def _fixed_clock() -> datetime:
    return _FIXED_NOW


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


def _make_registry(store: HabitStore | None = None, db_path: str | Path | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    register_habit_tools(reg, store=store, db_path=db_path)
    return reg


def _parse_output(res: Any) -> dict[str, Any]:
    return json.loads(res.output)


# ---------------------------------------------------------------------------
# 1. Registration Metadata & OpenAI Schema Strictness
# ---------------------------------------------------------------------------


def test_registration_metadata_and_openai_schemas() -> None:
    store = HabitStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        expected_names = {
            "habit_add",
            "habit_list",
            "habit_log",
            "habit_stats",
            "habit_archive",
            "habit_remove",
        }
        specs = {s.name: s for s in reg.list_specs(include_blocked=True)}
        assert expected_names.issubset(specs.keys())

        expected_meta = {
            "habit_add": (ToolTier.SAFE_WRITE, True, False),
            "habit_list": (ToolTier.READ_ONLY, False, True),
            "habit_log": (ToolTier.SAFE_WRITE, True, False),
            "habit_stats": (ToolTier.READ_ONLY, False, True),
            "habit_archive": (ToolTier.SAFE_WRITE, True, False),
            "habit_remove": (ToolTier.SAFE_WRITE, True, False),
        }
        for name, (tier, mutating, worker_allowed) in expected_meta.items():
            sp = specs[name]
            assert sp.tier == tier
            assert sp.mutating is mutating
            assert sp.worker_allowed is worker_allowed
            assert sp.source == "habit"

            schema = sp.to_openai_tool()["function"]["parameters"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert schema["required"] == sorted(schema["properties"].keys())

        chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert chat_names == expected_names

        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"habit_list", "habit_stats"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Trust Modes & Worker Scope Enforcement
# ---------------------------------------------------------------------------


def test_trust_modes_and_worker_scope_enforcement() -> None:
    async def _run() -> None:
        store = HabitStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx_auto = ToolContext(trust_mode="full_auto")

            r_add = await reg.execute("habit_add", {"name": "Read 20 pages"}, ctx_auto)
            assert r_add.ok is True
            hid = _parse_output(r_add)["habit"]["id"]

            for ro_tool, ro_args in (("habit_list", {}), ("habit_stats", {"id": hid, "as_of": "2026-06-15"})):
                r_ro = await reg.execute(ro_tool, ro_args, ctx_auto)
                assert r_ro.ok is True

            # supervised & plan allow read-only tools and require approval for mutations
            for mode in ("supervised", "plan"):
                ctx_mode = ToolContext(trust_mode=mode)
                assert (await reg.execute("habit_list", {}, ctx_mode)).ok is True
                assert (await reg.execute("habit_stats", {"id": hid, "as_of": "2026-06-15"}, ctx_mode)).ok is True

                for mut_tool, mut_args in (
                    ("habit_add", {"name": f"New {mode}"}),
                    ("habit_log", {"id": hid, "date": "2026-06-15"}),
                    ("habit_archive", {"id": hid}),
                    ("habit_remove", {"id": hid}),
                ):
                    r_denied = await reg.execute(mut_tool, mut_args, ctx_mode)
                    assert r_denied.ok is False, f"Expected denial for {mut_tool} in {mode}"
                    assert r_denied.denied is True
                    assert r_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_approved = await reg.execute("habit_log", {"id": hid, "date": "2026-06-14"}, ctx_mode, approved=True)
                assert r_approved.ok is True

            # worker scope allows read-only tools only
            ctx_worker = ToolContext(trust_mode="full_auto")
            assert (await reg.execute("habit_list", {}, ctx_worker, scope="worker")).ok is True
            assert (await reg.execute("habit_stats", {}, ctx_worker, scope="worker")).ok is True

            for mut_tool, mut_args in (
                ("habit_add", {"name": "Blocked"}),
                ("habit_log", {"id": hid, "date": "2026-06-15"}),
                ("habit_archive", {"id": hid}),
                ("habit_remove", {"id": hid}),
            ):
                rw_denied = await reg.execute(mut_tool, mut_args, ctx_worker, scope="worker")
                assert rw_denied.ok is False
                assert rw_denied.denied is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. CRUD Lifecycle, Cascade Delete & EventBus Announcements
# ---------------------------------------------------------------------------


def test_crud_cascade_delete_and_eventbus_announcements(tmp_path: Path) -> None:
    db_file = tmp_path / "crud.db"

    async def _run() -> None:
        store = HabitStore(db_file, now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            bus = _FakeBus()
            ctx = ToolContext(bus=bus)

            # Add
            r_add = await reg.execute(
                "habit_add",
                {
                    "name": "  Morning\tStretch  ",
                    "description": "  10 min mobility.\r\nFocus on shoulders.  ",
                    "tags": ["  Health ", "health", "Morning\nRoutine", "   ", "\x07"],
                },
                ctx,
            )
            assert r_add.ok is True
            habit = _parse_output(r_add)["habit"]
            hid = habit["id"]
            assert habit["name"] == "Morning Stretch"
            assert habit["description"] == "10 min mobility.\nFocus on shoulders."
            assert habit["tags"] == ["health", "morning routine"]
            assert habit["created_at"] == "2026-06-15T18:30:00Z"
            assert habit["is_archived"] is False

            # Log
            r_log = await reg.execute(
                "habit_log",
                {"id": hid, "date": "2026-06-15", "note": "Felt loose"},
                ctx,
            )
            assert r_log.ok is True
            log_data = _parse_output(r_log)
            assert log_data["created"] is True
            assert log_data["log"]["already_logged"] is False
            assert log_data["log"]["date"] == "2026-06-15"

            # Read tools emit NO events
            pre_read_count = len(bus.events)
            assert (await reg.execute("habit_list", {}, ctx)).ok is True
            assert (await reg.execute("habit_stats", {"id": hid, "as_of": "2026-06-15"}, ctx)).ok is True
            assert len(bus.events) == pre_read_count

            # Error paths emit NO events
            assert (await reg.execute("habit_add", {"name": "   "}, ctx)).ok is False
            assert (await reg.execute("habit_archive", {"id": 9999}, ctx)).ok is False
            assert (await reg.execute("habit_remove", {"id": 9999}, ctx)).ok is False
            assert len(bus.events) == pre_read_count

            # Archive
            r_arch = await reg.execute("habit_archive", {"id": hid}, ctx)
            assert r_arch.ok is True
            arch_data = _parse_output(r_arch)
            assert arch_data["archived_id"] == hid
            assert arch_data["archived_at"] == "2026-06-15T18:30:00Z"
            assert arch_data["habit"]["is_archived"] is True

            # Second archive fails
            assert (await reg.execute("habit_archive", {"id": hid}, ctx)).ok is False

            # Hidden from default list, visible with include_archived=True
            assert _parse_output(await reg.execute("habit_list", {}, ctx))["count"] == 0
            assert _parse_output(await reg.execute("habit_list", {"include_archived": True}, ctx))["count"] == 1

            # Logging an archived habit fails
            assert (await reg.execute("habit_log", {"id": hid, "date": "2026-06-16"}, ctx)).ok is False

            # Remove cascades to habit_logs and habit_tags
            r_rem = await reg.execute("habit_remove", {"id": hid}, ctx)
            assert r_rem.ok is True
            assert _parse_output(r_rem)["removed_id"] == hid

            # Second remove fails
            assert (await reg.execute("habit_remove", {"id": hid}, ctx)).ok is False

            conn = sqlite3.connect(str(db_file))
            try:
                assert conn.execute("SELECT COUNT(*) FROM habits").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM habit_logs").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM habit_tags").fetchone()[0] == 0
            finally:
                conn.close()

            # Verify exact EventBus announcements
            assert [(e.topic, e.source, e.payload["action"], e.payload["habit_id"]) for e in bus.events] == [
                ("habit.updated", "habit", "add", hid),
                ("habit.updated", "habit", "log", hid),
                ("habit.updated", "habit", "archive", hid),
                ("habit.updated", "habit", "remove", hid),
            ]
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. List Filtering, Wildcard Escaping & Limits
# ---------------------------------------------------------------------------


def test_list_filters_wildcard_escaping_and_limits() -> None:
    async def _run() -> None:
        store = HabitStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            entries = [
                {"name": "Walk Outside", "description": "Fresh air", "tags": ["outdoor"]},
                {"name": "Party Cleanup", "description": "Quick tidy", "tags": ["party"]},
                {"name": "Art Practice", "description": "Sketch hands", "tags": ["art", "evening"]},
                {"name": "Hit 100%", "description": "Zero foo_bar skips", "tags": ["focus"]},
                {"name": "Hit 1000", "description": "Track fooxbar metrics", "tags": ["focus"]},
            ]
            ids: list[int] = []
            for entry in entries:
                r = await reg.execute("habit_add", entry, ctx)
                assert r.ok is True
                ids.append(_parse_output(r)["habit"]["id"])

            # Archive one habit
            assert (await reg.execute("habit_archive", {"id": ids[0]}, ctx)).ok is True

            # Default list excludes archived, ordered newest id first
            res_all = await reg.execute("habit_list", {}, ctx)
            assert [h["id"] for h in _parse_output(res_all)["habits"]] == [ids[4], ids[3], ids[2], ids[1]]

            # include_archived=True puts active first, archived after
            res_inc = await reg.execute("habit_list", {"include_archived": True}, ctx)
            assert [h["id"] for h in _parse_output(res_inc)["habits"]] == [ids[4], ids[3], ids[2], ids[1], ids[0]]

            # Exact case-insensitive tag match ("art" must NOT match "party")
            res_art = await reg.execute("habit_list", {"tag": "ART"}, ctx)
            assert [h["id"] for h in _parse_output(res_art)["habits"]] == [ids[2]]

            # Search across tag and LIKE wildcard escaping
            res_q_tag = await reg.execute("habit_list", {"query": "EVENING"}, ctx)
            assert [h["id"] for h in _parse_output(res_q_tag)["habits"]] == [ids[2]]

            res_pct = await reg.execute("habit_list", {"query": "100%"}, ctx)
            assert [h["id"] for h in _parse_output(res_pct)["habits"]] == [ids[3]]

            res_us = await reg.execute("habit_list", {"query": "foo_bar"}, ctx)
            assert [h["id"] for h in _parse_output(res_us)["habits"]] == [ids[3]]

            # Limit enforcement
            res_lim = await reg.execute("habit_list", {"limit": 2}, ctx)
            assert len(_parse_output(res_lim)["habits"]) == 2
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Idempotent Logging & Missing/Archived Handling
# ---------------------------------------------------------------------------


def test_idempotent_habit_log() -> None:
    async def _run() -> None:
        store = HabitStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            hid = _parse_output(await reg.execute("habit_add", {"name": "Hydrate"}, ctx))["habit"]["id"]

            # Default date uses injected clock (2026-06-15)
            r1 = await reg.execute("habit_log", {"id": hid, "note": "First glass"}, ctx)
            assert r1.ok is True
            d1 = _parse_output(r1)
            assert d1["created"] is True
            assert d1["log"]["already_logged"] is False
            assert d1["log"]["date"] == "2026-06-15"
            assert d1["log"]["note"] == "First glass"

            # Duplicate log on same date is idempotent and preserves original row
            r2 = await reg.execute("habit_log", {"id": hid, "date": "2026-06-15", "note": "Duplicate"}, ctx)
            assert r2.ok is True
            d2 = _parse_output(r2)
            assert d2["created"] is False
            assert d2["log"]["already_logged"] is True
            assert d2["log"]["date"] == "2026-06-15"
            assert d2["log"]["note"] == "First glass"

            assert len(store.list_logs(hid)) == 1
            stats = store.get_stats(hid, as_of="2026-06-15")
            assert stats is not None
            assert stats.total_completions == 1
            assert stats.current_streak == 1
            assert stats.longest_streak == 1
            assert stats.weekly_completions == 1
            assert stats.weekly_completion_rate == round(1 / 7, 4)

            # Missing habit returns error
            r_miss = await reg.execute("habit_log", {"id": 9999, "date": "2026-06-15"}, ctx)
            assert r_miss.ok is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Deterministic Streak Math & Weekly Completion Rate
# ---------------------------------------------------------------------------


def test_streak_math_gaps_duplicates_boundaries_and_weekly_rate() -> None:
    # Empty habit
    empty = compute_habit_metrics([], as_of=date(2026, 6, 15))
    assert empty == {
        "as_of": "2026-06-15",
        "current_streak": 0,
        "longest_streak": 0,
        "weekly_completions": 0,
        "weekly_window_days": 7,
        "weekly_completion_rate": 0.0,
        "total_completions": 0,
        "completed_today": False,
        "last_completed_date": None,
    }

    # Consecutive streak ending on as_of (7/7 weekly rate)
    perfect_week = [
        "2026-06-09",
        "2026-06-10",
        "2026-06-11",
        "2026-06-12",
        "2026-06-13",
        "2026-06-14",
        "2026-06-15",
    ]
    m_perf = compute_habit_metrics(perfect_week, as_of=date(2026, 6, 15))
    assert m_perf["current_streak"] == 7
    assert m_perf["longest_streak"] == 7
    assert m_perf["weekly_completions"] == 7
    assert m_perf["weekly_completion_rate"] == 1.0
    assert m_perf["completed_today"] is True
    assert m_perf["last_completed_date"] == "2026-06-15"

    # Active streak carried from yesterday (as_of - 1 day), completed_today=False
    m_yday = compute_habit_metrics(["2026-06-12", "2026-06-13", "2026-06-14"], as_of=date(2026, 6, 15))
    assert m_yday["current_streak"] == 3
    assert m_yday["longest_streak"] == 3
    assert m_yday["completed_today"] is False
    assert m_yday["weekly_completions"] == 3
    assert m_yday["weekly_completion_rate"] == round(3 / 7, 4)

    # Full missed day breaks current_streak, preserves longest_streak
    m_broken = compute_habit_metrics(["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-13"], as_of=date(2026, 6, 15))
    assert m_broken["current_streak"] == 0
    assert m_broken["longest_streak"] == 3
    assert m_broken["completed_today"] is False
    assert m_broken["weekly_completions"] == 1

    # Multiple streaks with gaps, duplicates, out-of-window old date, and future date after as_of
    mixed = [
        "2026-05-01",
        "2026-05-02",
        "2026-05-03",
        "2026-05-04",  # longest = 4
        "2026-06-08",  # exactly 7 days before 2026-06-15 -> outside [2026-06-09, 2026-06-15]
        "2026-06-09",  # in window
        "2026-06-10",  # in window
        "2026-06-12",  # gap on 06-11; in window
        "2026-06-12",  # duplicate
        "2026-06-14",  # gap on 06-13; in window
        "2026-06-15",  # in window -> current streak = 2 (06-14, 06-15)
        "2026-06-16",  # future relative to as_of -> ignored
    ]
    m_mixed = compute_habit_metrics(mixed, as_of=date(2026, 6, 15))
    assert m_mixed["current_streak"] == 2
    assert m_mixed["longest_streak"] == 4
    assert m_mixed["weekly_completions"] == 5
    assert m_mixed["weekly_completion_rate"] == round(5 / 7, 4)
    assert m_mixed["total_completions"] == 10
    assert m_mixed["last_completed_date"] == "2026-06-15"

    # Leap-year boundary (2024 is a leap year)
    m_leap = compute_habit_metrics(["2024-02-28", "2024-02-29", "2024-03-01"], as_of=date(2024, 3, 1))
    assert m_leap["current_streak"] == 3
    assert m_leap["longest_streak"] == 3

    # Year boundary
    m_year = compute_habit_metrics(["2025-12-30", "2025-12-31", "2026-01-01"], as_of=date(2026, 1, 1))
    assert m_year["current_streak"] == 3
    assert m_year["longest_streak"] == 3


def test_habit_stats_tool_single_missing_and_all() -> None:
    async def _run() -> None:
        store = HabitStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            h1 = _parse_output(await reg.execute("habit_add", {"name": "Journal"}, ctx))["habit"]["id"]
            h2 = _parse_output(await reg.execute("habit_add", {"name": "Guitar"}, ctx))["habit"]["id"]

            for d in ("2026-06-13", "2026-06-14", "2026-06-15"):
                assert (await reg.execute("habit_log", {"id": h1, "date": d}, ctx)).ok is True
            assert (await reg.execute("habit_log", {"id": h2, "date": "2026-06-10"}, ctx)).ok is True
            assert (await reg.execute("habit_archive", {"id": h2}, ctx)).ok is True

            # Single habit stats
            r_single = await reg.execute("habit_stats", {"id": h1, "as_of": "2026-06-15"}, ctx)
            assert r_single.ok is True
            d_single = _parse_output(r_single)
            assert d_single["as_of"] == "2026-06-15"
            assert d_single["stats"]["current_streak"] == 3
            assert d_single["stats"]["weekly_completion_rate"] == round(3 / 7, 4)

            # Missing habit ID returns error
            assert (await reg.execute("habit_stats", {"id": 9999, "as_of": "2026-06-15"}, ctx)).ok is False

            # All habits excluding archived
            r_all = await reg.execute("habit_stats", {"as_of": "2026-06-15"}, ctx)
            assert r_all.ok is True
            d_all = _parse_output(r_all)
            assert d_all["count"] == 1
            assert d_all["stats"][0]["habit_id"] == h1

            # All habits including archived
            r_all_arch = await reg.execute(
                "habit_stats",
                {"as_of": "2026-06-15", "include_archived": True},
                ctx,
            )
            assert r_all_arch.ok is True
            d_all_arch = _parse_output(r_all_arch)
            assert d_all_arch["count"] == 2
            assert {s["habit_id"] for s in d_all_arch["stats"]} == {h1, h2}
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Validation Edge Cases Across All 6 Tools
# ---------------------------------------------------------------------------


def test_validation_edge_cases() -> None:
    async def _run() -> None:
        store = HabitStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            hid = _parse_output(await reg.execute("habit_add", {"name": "Valid"}, ctx))["habit"]["id"]

            bad_adds: list[dict[str, Any]] = [
                {"name": ""},
                {"name": "   \t\n  "},
                {"name": 123},
                {"name": "ok", "description": 999},
                {"name": "ok", "tags": "health"},
                {"name": "ok", "tags": {"a": 1}},
                {"name": "ok", "tags": ["valid", 42]},
            ]
            for payload in bad_adds:
                res = await reg.execute("habit_add", payload, ctx)
                assert res.ok is False, f"Expected habit_add failure for {payload!r}"

            bad_lists: list[dict[str, Any]] = [
                {"tag": 123},
                {"query": 123},
                {"include_archived": "yes"},
                {"include_archived": 1},
                {"limit": True},
                {"limit": False},
                {"limit": 0},
                {"limit": -5},
                {"limit": 2.5},
                {"limit": "abc"},
            ]
            for payload in bad_lists:
                res = await reg.execute("habit_list", payload, ctx)
                assert res.ok is False, f"Expected habit_list failure for {payload!r}"

            bad_logs: list[dict[str, Any]] = [
                {"id": 0},
                {"id": -1},
                {"id": True},
                {"id": 1.5},
                {"id": "xyz"},
                {"id": None},
                {"id": hid, "date": "2026-02-30"},
                {"id": hid, "date": "2026-6-5"},
                {"id": hid, "date": "not-a-date"},
                {"id": hid, "date": 20260615},
                {"id": hid, "note": 123},
            ]
            for payload in bad_logs:
                res = await reg.execute("habit_log", payload, ctx)
                assert res.ok is False, f"Expected habit_log failure for {payload!r}"

            bad_stats: list[dict[str, Any]] = [
                {"id": True},
                {"id": 0},
                {"id": 1.5},
                {"id": "bad"},
                {"as_of": "2026-02-30"},
                {"as_of": "invalid"},
                {"as_of": 123},
                {"include_archived": "true"},
            ]
            for payload in bad_stats:
                res = await reg.execute("habit_stats", payload, ctx)
                assert res.ok is False, f"Expected habit_stats failure for {payload!r}"

            for tool_name in ("habit_archive", "habit_remove"):
                for bad_id in (9999, 0, -1, True, False, 1.5, "xyz", None):
                    res = await reg.execute(tool_name, {"id": bad_id}, ctx)
                    assert res.ok is False, f"Expected {tool_name} failure for id={bad_id!r}"
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. File-Backed Persistence & Context Store Resolution
# ---------------------------------------------------------------------------


def test_file_backed_persistence_and_context_resolution(tmp_path: Path) -> None:
    db_file = tmp_path / "habits.db"

    async def _run() -> None:
        store1 = HabitStore(db_file, now_fn=_fixed_clock)
        try:
            reg1 = _make_registry(store=store1)
            r_add = await reg1.execute(
                "habit_add",
                {"name": "Meditate", "description": "15m breathing", "tags": ["Mind", "Daily"]},
                ToolContext(),
            )
            assert r_add.ok is True
            hid = _parse_output(r_add)["habit"]["id"]
            assert (await reg1.execute("habit_log", {"id": hid, "date": "2026-06-14"}, ToolContext())).ok is True
            assert (await reg1.execute("habit_log", {"id": hid, "date": "2026-06-15"}, ToolContext())).ok is True
        finally:
            store1.close()

        assert db_file.exists()

        store2 = HabitStore(db_file, now_fn=_fixed_clock)
        try:
            reg2 = _make_registry(store=store2)
            r_list = await reg2.execute("habit_list", {"tag": "mind"}, ToolContext())
            assert _parse_output(r_list)["count"] == 1
            r_stats = await reg2.execute("habit_stats", {"id": hid, "as_of": "2026-06-15"}, ToolContext())
            stats = _parse_output(r_stats)["stats"]
            assert stats["current_streak"] == 2
            assert stats["longest_streak"] == 2
            assert stats["weekly_completions"] == 2
        finally:
            store2.close()

        # Context-based store resolution (unbound registry)
        reg_unbound = _make_registry()

        # 8a. ctx.state.habit_store
        state_store = HabitStore(":memory:", now_fn=_fixed_clock)
        try:
            ctx_state = ToolContext(state=SimpleNamespace(habit_store=state_store))
            assert (await reg_unbound.execute("habit_add", {"name": "From state"}, ctx_state)).ok is True
            assert len(state_store.list_habits()) == 1
        finally:
            state_store.close()

        # 8b. ctx.global_config["habit"]["db_path"]
        cfg_db = tmp_path / "custom" / "my_habits.db"
        ctx_cfg = ToolContext(global_config={"habit": {"db_path": str(cfg_db)}})
        assert (await reg_unbound.execute("habit_add", {"name": "From global config"}, ctx_cfg)).ok is True
        assert cfg_db.exists()
        assert _parse_output(await reg_unbound.execute("habit_list", {}, ctx_cfg))["count"] == 1

        # 8c. Sibling habits.db next to ctx.memory.db_path
        mem_dir = tmp_path / "mem_dir"
        mem_dir.mkdir(parents=True, exist_ok=True)
        ctx_mem = ToolContext(memory=SimpleNamespace(db_path=mem_dir / "memory.db"))
        assert (await reg_unbound.execute("habit_add", {"name": "Sibling of memory.db"}, ctx_mem)).ok is True
        assert (mem_dir / DEFAULT_HABIT_DB_FILENAME).exists()
        assert _parse_output(await reg_unbound.execute("habit_list", {}, ctx_mem))["count"] == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Non-Regression: Capability Manifest & STATIC_SYSTEM_PROMPT Invariance
# ---------------------------------------------------------------------------


def test_capability_manifest_and_static_prompt_invariance() -> None:
    prompt_before = STATIC_SYSTEM_PROMPT
    store = HabitStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
        assert "habit" in manifest
        assert STATIC_SYSTEM_PROMPT == prompt_before
        assert isinstance(STATIC_SYSTEM_PROMPT, str)
        assert len(STATIC_SYSTEM_PROMPT) > 0
    finally:
        store.close()
