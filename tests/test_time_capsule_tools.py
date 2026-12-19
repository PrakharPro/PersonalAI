from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

from core.brain import STATIC_SYSTEM_PROMPT
from core.bus import Event
from core.self_model import build_static_capability_manifest
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.time_capsule_tools import (
    DEFAULT_TIME_CAPSULE_DB_FILENAME,
    TimeCapsuleStore,
    register_time_capsule_tools,
)


class _MutableClock:
    """Deterministic injectable UTC clock for time capsule tests."""

    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def set(self, dt: datetime) -> None:
        self.current = dt


class _RecordingBus:
    """Minimal EventBus stub recording emitted events synchronously."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


def _make_registry(
    store: TimeCapsuleStore | None = None,
    db_path: str | Path | None = None,
    now_fn: Any = None,
) -> ToolRegistry:
    reg = ToolRegistry()
    register_time_capsule_tools(reg, store=store, db_path=db_path, now_fn=now_fn)
    return reg


def _parse_output(res: Any) -> dict[str, Any]:
    return json.loads(res.output)


# ---------------------------------------------------------------------------
# 1. Registration & OpenAI Schema Strictness
# ---------------------------------------------------------------------------


def test_registration_metadata_and_openai_schemas() -> None:
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))
    store = TimeCapsuleStore(":memory:", now_fn=clock)
    try:
        reg = _make_registry(store=store)
        expected_names = {"capsule_seal", "capsule_list", "capsule_open", "capsule_remove"}
        specs = {s.name: s for s in reg.list_specs(include_blocked=True)}
        assert expected_names.issubset(specs.keys())

        seal_spec = specs["capsule_seal"]
        assert seal_spec.tier == ToolTier.SAFE_WRITE
        assert seal_spec.mutating is True
        assert seal_spec.worker_allowed is False
        assert seal_spec.source == "time_capsule"

        list_spec = specs["capsule_list"]
        assert list_spec.tier == ToolTier.READ_ONLY
        assert list_spec.mutating is False
        assert list_spec.worker_allowed is True
        assert list_spec.source == "time_capsule"

        open_spec = specs["capsule_open"]
        assert open_spec.tier == ToolTier.READ_ONLY
        assert open_spec.mutating is False
        assert open_spec.worker_allowed is True
        assert open_spec.source == "time_capsule"

        remove_spec = specs["capsule_remove"]
        assert remove_spec.tier == ToolTier.SAFE_WRITE
        assert remove_spec.mutating is True
        assert remove_spec.worker_allowed is False
        assert remove_spec.source == "time_capsule"

        for name in expected_names:
            schema = specs[name].to_openai_tool()["function"]["parameters"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert schema["required"] == sorted(schema["properties"].keys())

        chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert chat_names == expected_names

        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"capsule_list", "capsule_open"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Trust Mode & Worker Scope Enforcement
# ---------------------------------------------------------------------------


def test_trust_modes_and_worker_scope_enforcement() -> None:
    async def _run() -> None:
        clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))
        store = TimeCapsuleStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)

            ctx_auto = ToolContext(trust_mode="full_auto")
            r_seal = await reg.execute(
                "capsule_seal",
                {
                    "title": "Future Note",
                    "message": "Hello from June 1",
                    "unlock_date": "2026-06-05",
                },
                ctx_auto,
            )
            assert r_seal.ok is True
            cid = _parse_output(r_seal)["capsule"]["id"]

            r_list = await reg.execute("capsule_list", {}, ctx_auto)
            assert r_list.ok is True
            assert _parse_output(r_list)["count"] == 1

            for mode in ("supervised", "plan"):
                ctx_mode = ToolContext(trust_mode=mode)
                r_ro = await reg.execute("capsule_list", {}, ctx_mode)
                assert r_ro.ok is True

                r_open_ro = await reg.execute("capsule_open", {"id": cid}, ctx_mode)
                assert r_open_ro.denied is False
                assert r_open_ro.ok is False  # locked, not policy-denied
                assert _parse_output(r_open_ro)["locked"] is True

                r_seal_denied = await reg.execute(
                    "capsule_seal",
                    {"title": "Wait", "message": "Secret", "unlock_date": "2026-06-10"},
                    ctx_mode,
                )
                assert r_seal_denied.ok is False
                assert r_seal_denied.denied is True
                assert r_seal_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_rem_denied = await reg.execute("capsule_remove", {"id": cid}, ctx_mode)
                assert r_rem_denied.ok is False
                assert r_rem_denied.denied is True
                assert r_rem_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_seal_ok = await reg.execute(
                    "capsule_seal",
                    {"title": f"Approved {mode}", "message": "OK", "unlock_date": "2026-06-10"},
                    ctx_mode,
                    approved=True,
                )
                assert r_seal_ok.ok is True

            ctx_worker = ToolContext(trust_mode="full_auto")
            rw_list = await reg.execute("capsule_list", {}, ctx_worker, scope="worker")
            assert rw_list.ok is True

            rw_open = await reg.execute("capsule_open", {"id": cid}, ctx_worker, scope="worker")
            assert rw_open.denied is False
            assert _parse_output(rw_open)["locked"] is True

            rw_seal = await reg.execute(
                "capsule_seal",
                {"title": "Blocked", "message": "No", "unlock_date": "2026-06-10"},
                ctx_worker,
                scope="worker",
            )
            assert rw_seal.ok is False
            assert rw_seal.denied is True

            rw_rem = await reg.execute("capsule_remove", {"id": cid}, ctx_worker, scope="worker")
            assert rw_rem.ok is False
            assert rw_rem.denied is True

            r_rem = await reg.execute("capsule_remove", {"id": cid}, ctx_auto)
            assert r_rem.ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Full Seal -> List -> Open -> Remove Lifecycle with Clock Progression
# ---------------------------------------------------------------------------


def test_full_lifecycle_across_unlock_date(tmp_path: Path) -> None:
    db_file = tmp_path / "lifecycle.db"
    clock = _MutableClock(datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc))

    async def _run() -> None:
        store = TimeCapsuleStore(db_file, now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            # Seal for 2026-06-10 (9 days out)
            r_seal = await reg.execute(
                "capsule_seal",
                {
                    "title": "Midyear Check-in",
                    "message": "Hope you kept taking walks.",
                    "unlock_date": "2026-06-10",
                    "tags": ["Reflection", "Summer"],
                },
                ctx,
            )
            assert r_seal.ok is True
            sealed = _parse_output(r_seal)["capsule"]
            cid = sealed["id"]
            assert sealed["status"] == "locked"
            assert sealed["is_unlocked"] is False
            assert sealed["days_until_unlock"] == 9
            assert sealed["sealed_at"] == "2026-06-01T09:00:00Z"
            assert sealed["opened_at"] is None
            assert "message" not in sealed

            # 1 day before unlock: singular "day remaining"
            clock.set(datetime(2026, 6, 9, 23, 59, 0, tzinfo=timezone.utc))
            r_list_1d = await reg.execute("capsule_list", {}, ctx)
            item_1d = _parse_output(r_list_1d)["capsules"][0]
            assert item_1d["status"] == "locked"
            assert item_1d["days_until_unlock"] == 1
            assert "message" not in item_1d

            r_open_1d = await reg.execute("capsule_open", {"id": cid}, ctx)
            assert r_open_1d.ok is False
            d_1d = _parse_output(r_open_1d)
            assert d_1d["locked"] is True
            assert d_1d["days_until_unlock"] == 1
            assert "1 day remaining" in d_1d["error"]

            # Exact unlock date: unlocked, opened_at recorded
            clock.set(datetime(2026, 6, 10, 0, 0, 0, tzinfo=timezone.utc))
            r_list_due = await reg.execute("capsule_list", {}, ctx)
            item_due = _parse_output(r_list_due)["capsules"][0]
            assert item_due["status"] == "unlocked"
            assert item_due["is_unlocked"] is True
            assert item_due["days_until_unlock"] == 0
            assert item_due["opened_at"] is None
            assert "message" not in item_due

            r_open_due = await reg.execute("capsule_open", {"id": cid}, ctx)
            assert r_open_due.ok is True
            opened = _parse_output(r_open_due)["capsule"]
            assert opened["status"] == "unlocked"
            assert opened["message"] == "Hope you kept taking walks."
            assert opened["opened_at"] == "2026-06-10T00:00:00Z"

            # Subsequent open after unlock date preserves original opened_at
            clock.set(datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc))
            r_open_again = await reg.execute("capsule_open", {"id": cid}, ctx)
            assert r_open_again.ok is True
            opened_again = _parse_output(r_open_again)["capsule"]
            assert opened_again["opened_at"] == "2026-06-10T00:00:00Z"
            assert opened_again["message"] == "Hope you kept taking walks."

            # Remove soft-deletes and retains row in SQLite
            r_rem = await reg.execute("capsule_remove", {"id": cid}, ctx)
            assert r_rem.ok is True
            rem_data = _parse_output(r_rem)
            assert rem_data["removed_id"] == cid
            assert rem_data["deleted_at"] == "2026-06-15T12:00:00Z"

            r_list_empty = await reg.execute("capsule_list", {}, ctx)
            assert _parse_output(r_list_empty)["count"] == 0

            r_open_gone = await reg.execute("capsule_open", {"id": cid}, ctx)
            assert r_open_gone.ok is False

            r_rem_again = await reg.execute("capsule_remove", {"id": cid}, ctx)
            assert r_rem_again.ok is False

            conn = sqlite3.connect(str(db_file))
            try:
                row = conn.execute(
                    "SELECT is_deleted, deleted_at, opened_at FROM time_capsules WHERE id = ?",
                    (cid,),
                ).fetchone()
            finally:
                conn.close()
            assert row == (1, "2026-06-15T12:00:00Z", "2026-06-10T00:00:00Z")
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Locked-State Body Non-Disclosure (Including Query Side-Channel & Events)
# ---------------------------------------------------------------------------


def test_locked_body_never_disclosed() -> None:
    secret_body = "ULTRA_SECRET_TOKEN_987654_DO_NOT_LEAK"
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))
    bus = _RecordingBus()

    async def _run() -> None:
        store = TimeCapsuleStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext(bus=bus)

            r_seal = await reg.execute(
                "capsule_seal",
                {
                    "title": "Top Secret Capsule",
                    "message": secret_body,
                    "unlock_date": "2026-12-31",
                    "tags": ["private"],
                },
                ctx,
            )
            assert r_seal.ok is True
            assert secret_body not in r_seal.output
            assert secret_body not in r_seal.summary
            cid = _parse_output(r_seal)["capsule"]["id"]

            r_list = await reg.execute("capsule_list", {}, ctx)
            assert r_list.ok is True
            assert secret_body not in r_list.output
            assert "message" not in _parse_output(r_list)["capsules"][0]

            # Search query MUST NOT match against sealed message body
            r_side = await reg.execute("capsule_list", {"query": "ULTRA_SECRET_TOKEN"}, ctx)
            assert r_side.ok is True
            assert _parse_output(r_side)["count"] == 0

            # Locked open returns friendly error without message body
            r_open = await reg.execute("capsule_open", {"id": cid}, ctx)
            assert r_open.ok is False
            assert secret_body not in r_open.output
            assert secret_body not in r_open.summary
            open_data = _parse_output(r_open)
            assert open_data["locked"] is True
            assert "2026-12-31" in open_data["error"]
            assert "message" not in open_data

            # Remove does not disclose message body
            r_rem = await reg.execute("capsule_remove", {"id": cid}, ctx)
            assert r_rem.ok is True
            assert secret_body not in r_rem.output
            assert secret_body not in r_rem.summary

            # No EventBus payload ever contains message body
            for ev in bus.events:
                serialized = json.dumps(ev.payload, ensure_ascii=False)
                assert secret_body not in serialized
                assert "message" not in ev.payload
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Date Validation, Input Validation & Normalization
# ---------------------------------------------------------------------------


def test_date_and_input_validation_and_normalization() -> None:
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))

    async def _run() -> None:
        store = TimeCapsuleStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            r_ok = await reg.execute(
                "capsule_seal",
                {
                    "title": "  New\tYear\nLetter  ",
                    "message": "  Line one.\r\nLine two.\x07  ",
                    "unlock_date": " 2027-01-01 ",
                    "tags": ["  Goal ", "goal", "Year\nEnd", "   ", "\x07", "Hope"],
                },
                ctx,
            )
            assert r_ok.ok is True
            cap = _parse_output(r_ok)["capsule"]
            assert cap["title"] == "New Year Letter"
            assert cap["unlock_date"] == "2027-01-01"
            assert cap["tags"] == ["goal", "year end", "hope"]

            stored = store.get(cap["id"])
            assert stored is not None
            assert stored.message == "Line one.\nLine two."

            bad_seal_cases: list[dict[str, Any]] = [
                {"title": "", "message": "hi", "unlock_date": "2027-01-01"},
                {"title": "   \t\n  ", "message": "hi", "unlock_date": "2027-01-01"},
                {"title": 123, "message": "hi", "unlock_date": "2027-01-01"},
                {"title": "ok", "message": "", "unlock_date": "2027-01-01"},
                {"title": "ok", "message": "   \n ", "unlock_date": "2027-01-01"},
                {"title": "ok", "message": 456, "unlock_date": "2027-01-01"},
                {"title": "ok", "message": "hi", "unlock_date": "2026-02-30"},
                {"title": "ok", "message": "hi", "unlock_date": "2026-2-5"},
                {"title": "ok", "message": "hi", "unlock_date": "not-a-date"},
                {"title": "ok", "message": "hi", "unlock_date": ""},
                {"title": "ok", "message": "hi", "unlock_date": None},
                {"title": "ok", "message": "hi", "unlock_date": 20270101},
                {"title": "ok", "message": "hi", "unlock_date": "2027-01-01", "tags": "goal"},
                {"title": "ok", "message": "hi", "unlock_date": "2027-01-01", "tags": {"a": 1}},
                {"title": "ok", "message": "hi", "unlock_date": "2027-01-01", "tags": ["ok", 42]},
            ]
            for payload in bad_seal_cases:
                res = await reg.execute("capsule_seal", payload, ctx)
                assert res.ok is False, f"Expected failure for {payload!r}"
                assert _parse_output(res)["ok"] is False

            for bad_id in (9999, 0, -1, True, False, 1.5, "xyz", None):
                r_op = await reg.execute("capsule_open", {"id": bad_id}, ctx)
                assert r_op.ok is False, f"Expected capsule_open failure for id={bad_id!r}"
                r_rm = await reg.execute("capsule_remove", {"id": bad_id}, ctx)
                assert r_rm.ok is False, f"Expected capsule_remove failure for id={bad_id!r}"

            for bad_status in ("sealed", "open", 123):
                r_st = await reg.execute("capsule_list", {"status": bad_status}, ctx)
                assert r_st.ok is False, f"Expected failure for status={bad_status!r}"

            for bad_limit in (True, False, 0, -3, "abc", 2.5):
                r_lim = await reg.execute("capsule_list", {"limit": bad_limit}, ctx)
                assert r_lim.ok is False, f"Expected failure for limit={bad_limit!r}"
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. capsule_list Filtering, Ordering, LIKE Escaping & Limit
# ---------------------------------------------------------------------------


def test_capsule_list_filters_ordering_escaping_and_limits() -> None:
    clock = _MutableClock(datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc))

    async def _run() -> None:
        store = TimeCapsuleStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            entries = [
                {"title": "Past Note", "message": "m1", "unlock_date": "2026-06-01", "tags": ["art"]},
                {"title": "Today Note", "message": "m2", "unlock_date": "2026-06-10", "tags": ["party"]},
                {"title": "Focus 100%", "message": "m3", "unlock_date": "2026-06-15", "tags": ["coding"]},
                {"title": "Focus 1000 foo_bar", "message": "m4", "unlock_date": "2026-06-15", "tags": ["weekend"]},
                {"title": "Focus 1000 fooxbar", "message": "m5", "unlock_date": "2026-07-01", "tags": ["coding"]},
            ]
            ids: list[int] = []
            for e in entries:
                r = await reg.execute("capsule_seal", e, ctx)
                assert r.ok is True
                ids.append(_parse_output(r)["capsule"]["id"])

            # Deterministic ordering: unlock_date ASC, id ASC
            all_res = await reg.execute("capsule_list", {}, ctx)
            assert [c["id"] for c in _parse_output(all_res)["capsules"]] == ids

            # Status filtering
            unlocked_res = await reg.execute("capsule_list", {"status": "UNLOCKED"}, ctx)
            assert [c["id"] for c in _parse_output(unlocked_res)["capsules"]] == [ids[0], ids[1]]

            locked_res = await reg.execute("capsule_list", {"status": "locked"}, ctx)
            assert [c["id"] for c in _parse_output(locked_res)["capsules"]] == [ids[2], ids[3], ids[4]]

            # Exact case-insensitive tag match ("art" must NOT match "party")
            art_res = await reg.execute("capsule_list", {"tag": "ART"}, ctx)
            assert [c["id"] for c in _parse_output(art_res)["capsules"]] == [ids[0]]

            # Tag query + LIKE wildcard escaping
            q_tag = await reg.execute("capsule_list", {"query": "WEEKEND"}, ctx)
            assert [c["id"] for c in _parse_output(q_tag)["capsules"]] == [ids[3]]

            q_pct = await reg.execute("capsule_list", {"query": "100%"}, ctx)
            assert [c["id"] for c in _parse_output(q_pct)["capsules"]] == [ids[2]]

            q_us = await reg.execute("capsule_list", {"query": "foo_bar"}, ctx)
            assert [c["id"] for c in _parse_output(q_us)["capsules"]] == [ids[3]]

            # Limit enforcement
            lim_res = await reg.execute("capsule_list", {"limit": 2}, ctx)
            assert [c["id"] for c in _parse_output(lim_res)["capsules"]] == [ids[0], ids[1]]
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. EventBus Announcements
# ---------------------------------------------------------------------------


def test_event_bus_announcements() -> None:
    clock = _MutableClock(datetime(2026, 6, 1, 8, 0, 0, tzinfo=timezone.utc))
    bus = _RecordingBus()

    async def _run() -> None:
        store = TimeCapsuleStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext(bus=bus)

            r_seal = await reg.execute(
                "capsule_seal",
                {"title": "Birthday Wish", "message": "Secret wish", "unlock_date": "2026-06-05"},
                ctx,
            )
            cid = _parse_output(r_seal)["capsule"]["id"]
            assert len(bus.events) == 1
            assert bus.events[0].topic == "time_capsule.updated"
            assert bus.events[0].source == "time_capsule"
            assert bus.events[0].payload == {
                "action": "seal",
                "id": cid,
                "title": "Birthday Wish",
                "unlock_date": "2026-06-05",
                "status": "locked",
            }

            # Locked open must NOT emit an event
            await reg.execute("capsule_open", {"id": cid}, ctx)
            assert len(bus.events) == 1

            # Unlocked open emits action="open"
            clock.set(datetime(2026, 6, 5, 8, 0, 0, tzinfo=timezone.utc))
            await reg.execute("capsule_open", {"id": cid}, ctx)
            assert len(bus.events) == 2
            assert bus.events[1].payload["action"] == "open"
            assert bus.events[1].payload["status"] == "unlocked"
            assert "message" not in bus.events[1].payload

            # Remove emits action="remove"
            await reg.execute("capsule_remove", {"id": cid}, ctx)
            assert len(bus.events) == 3
            assert bus.events[2].payload["action"] == "remove"
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. File-Backed SQLite Persistence Across Reopen
# ---------------------------------------------------------------------------


def test_file_backed_persistence_across_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "time_capsules.db"
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))

    async def _run() -> None:
        store1 = TimeCapsuleStore(db_file, now_fn=clock)
        try:
            reg1 = _make_registry(store=store1)
            res = await reg1.execute(
                "capsule_seal",
                {
                    "title": "Autumn Note",
                    "message": "Remember how quiet this morning was.",
                    "unlock_date": "2026-09-01",
                    "tags": ["Memory", "Autumn"],
                },
                ToolContext(),
            )
            assert res.ok is True
            saved_id = _parse_output(res)["capsule"]["id"]
        finally:
            store1.close()

        assert db_file.exists()

        # Reopen before unlock date -> still locked
        store2 = TimeCapsuleStore(db_file, now_fn=clock)
        try:
            reg2 = _make_registry(store=store2)
            r_list = await reg2.execute("capsule_list", {"tag": "memory"}, ToolContext())
            data = _parse_output(r_list)
            assert data["count"] == 1
            assert data["capsules"][0]["id"] == saved_id
            assert data["capsules"][0]["status"] == "locked"
            assert "message" not in data["capsules"][0]

            r_locked = await reg2.execute("capsule_open", {"id": saved_id}, ToolContext())
            assert r_locked.ok is False
            assert _parse_output(r_locked)["locked"] is True
        finally:
            store2.close()

        # Reopen on unlock date -> opens and persists opened_at
        clock.set(datetime(2026, 9, 1, 7, 30, 0, tzinfo=timezone.utc))
        store3 = TimeCapsuleStore(db_file, now_fn=clock)
        try:
            reg3 = _make_registry(store=store3)
            r_open = await reg3.execute("capsule_open", {"id": saved_id}, ToolContext())
            assert r_open.ok is True
            cap = _parse_output(r_open)["capsule"]
            assert cap["message"] == "Remember how quiet this morning was."
            assert cap["opened_at"] == "2026-09-01T07:30:00Z"
        finally:
            store3.close()

        # Reopen again -> opened_at preserved
        clock.set(datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc))
        store4 = TimeCapsuleStore(db_file, now_fn=clock)
        try:
            rec = store4.get(saved_id)
            assert rec is not None
            assert rec.opened_at == "2026-09-01T07:30:00Z"
        finally:
            store4.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Context-Based Store Resolution
# ---------------------------------------------------------------------------


def test_context_store_resolution(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))

    async def _run() -> None:
        reg = _make_registry(now_fn=clock)

        # 9a. ctx.state.time_capsule_store
        state_store = TimeCapsuleStore(":memory:", now_fn=clock)
        try:
            ctx_state = ToolContext(state=SimpleNamespace(time_capsule_store=state_store))
            r1 = await reg.execute(
                "capsule_seal",
                {"title": "State Store", "message": "Hello", "unlock_date": "2026-06-02"},
                ctx_state,
            )
            assert r1.ok is True
            assert len(state_store.list_capsules()) == 1
        finally:
            state_store.close()

        # 9b. ctx.global_config["time_capsule"]["db_path"]
        cfg_db = tmp_path / "custom" / "my_capsules.db"
        ctx_cfg = ToolContext(global_config={"time_capsule": {"db_path": str(cfg_db)}})
        r2 = await reg.execute(
            "capsule_seal",
            {"title": "Config DB", "message": "Hi", "unlock_date": "2026-06-02"},
            ctx_cfg,
        )
        assert r2.ok is True
        assert cfg_db.exists()
        r2_list = await reg.execute("capsule_list", {}, ctx_cfg)
        assert _parse_output(r2_list)["count"] == 1

        # 9c. Sibling time_capsules.db next to ctx.memory.db_path
        mem_dir = tmp_path / "mem_dir"
        mem_dir.mkdir(parents=True, exist_ok=True)
        mem_stub = SimpleNamespace(db_path=mem_dir / "memory.db")
        ctx_mem = ToolContext(memory=mem_stub)
        r3 = await reg.execute(
            "capsule_seal",
            {"title": "Sibling DB", "message": "Yo", "unlock_date": "2026-06-02"},
            ctx_mem,
        )
        assert r3.ok is True
        assert (mem_dir / DEFAULT_TIME_CAPSULE_DB_FILENAME).exists()
        r3_list = await reg.execute("capsule_list", {}, ctx_mem)
        assert _parse_output(r3_list)["count"] == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 10. Non-Regression: Capability Manifest & STATIC_SYSTEM_PROMPT Invariance
# ---------------------------------------------------------------------------


def test_capability_manifest_and_static_system_prompt_invariance() -> None:
    prompt_before = STATIC_SYSTEM_PROMPT
    clock = _MutableClock(datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc))
    store = TimeCapsuleStore(":memory:", now_fn=clock)
    try:
        reg = _make_registry(store=store)
        manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
        assert "time_capsule" in manifest
        assert STATIC_SYSTEM_PROMPT == prompt_before
        assert isinstance(STATIC_SYSTEM_PROMPT, str)
        assert len(STATIC_SYSTEM_PROMPT) > 0
        assert "time_capsule" not in STATIC_SYSTEM_PROMPT
        assert "capsule_seal" not in STATIC_SYSTEM_PROMPT
    finally:
        store.close()
