from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import STATIC_SYSTEM_PROMPT
from core.self_model import build_static_capability_manifest
from core.tools.expense_tools import (
    DEFAULT_EXPENSE_DB_FILENAME,
    ExpenseStore,
    register_expense_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


_FIXED_NOW = datetime(2026, 6, 15, 18, 30, 0, tzinfo=timezone.utc)


def _fixed_clock() -> datetime:
    return _FIXED_NOW


def _make_registry(store: ExpenseStore | None = None, db_path: str | Path | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    register_expense_tools(reg, store=store, db_path=db_path)
    return reg


def _parse_output(res: Any) -> dict[str, Any]:
    return json.loads(res.output)


class _RecordingBus:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[Any] = []
        self._fail = fail

    def emit_nowait(self, event: Any) -> None:
        if self._fail:
            raise RuntimeError("bus failure")
        self.events.append(event)


# ---------------------------------------------------------------------------
# 1. Registration & OpenAI Schema Strictness
# ---------------------------------------------------------------------------


def test_registration_metadata_and_openai_schemas() -> None:
    store = ExpenseStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        expected_all = {
            "expense_add",
            "expense_list",
            "expense_summary",
            "budget_set",
            "expense_delete",
        }
        specs = {s.name: s for s in reg.list_specs(include_blocked=True)}
        assert expected_all.issubset(specs.keys())

        for mut_name in ("expense_add", "budget_set", "expense_delete"):
            spec = specs[mut_name]
            assert spec.tier == ToolTier.SAFE_WRITE
            assert spec.mutating is True
            assert spec.worker_allowed is False
            assert spec.source == "expense"

        for ro_name in ("expense_list", "expense_summary"):
            spec = specs[ro_name]
            assert spec.tier == ToolTier.READ_ONLY
            assert spec.mutating is False
            assert spec.worker_allowed is True
            assert spec.source == "expense"

        for name in expected_all:
            schema = specs[name].to_openai_tool()["function"]["parameters"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert schema["required"] == sorted(schema["properties"].keys())

        chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert chat_names == expected_all

        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"expense_list", "expense_summary"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Trust Mode & Worker Scope Enforcement
# ---------------------------------------------------------------------------


def test_trust_modes_and_worker_scope_enforcement() -> None:
    async def _run() -> None:
        store = ExpenseStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)

            ctx_auto = ToolContext(trust_mode="full_auto")
            r_add = await reg.execute("expense_add", {"amount": "14.50", "category": "Food"}, ctx_auto)
            assert r_add.ok is True
            eid = _parse_output(r_add)["expense"]["id"]

            r_list = await reg.execute("expense_list", {}, ctx_auto)
            assert r_list.ok is True
            assert _parse_output(r_list)["count"] == 1

            r_sum = await reg.execute("expense_summary", {}, ctx_auto)
            assert r_sum.ok is True

            for mode in ("supervised", "plan"):
                ctx_mode = ToolContext(trust_mode=mode)
                assert (await reg.execute("expense_list", {}, ctx_mode)).ok is True
                assert (await reg.execute("expense_summary", {}, ctx_mode)).ok is True

                for tool_name, payload in (
                    ("expense_add", {"amount": 5, "category": "misc"}),
                    ("budget_set", {"monthly_limit": 200, "category": "food"}),
                    ("expense_delete", {"id": eid}),
                ):
                    r_denied = await reg.execute(tool_name, payload, ctx_mode)
                    assert r_denied.ok is False
                    assert r_denied.denied is True
                    assert r_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_approved = await reg.execute(
                    "expense_add",
                    {"amount": "2.25", "category": "tea", "note": f"Approved in {mode}"},
                    ctx_mode,
                    approved=True,
                )
                assert r_approved.ok is True

            ctx_worker = ToolContext(trust_mode="full_auto")
            assert (await reg.execute("expense_list", {}, ctx_worker, scope="worker")).ok is True
            assert (await reg.execute("expense_summary", {}, ctx_worker, scope="worker")).ok is True
            for tool_name, payload in (
                ("expense_add", {"amount": 5, "category": "misc"}),
                ("budget_set", {"monthly_limit": 100, "category": None}),
                ("expense_delete", {"id": eid}),
            ):
                r_w = await reg.execute(tool_name, payload, ctx_worker, scope="worker")
                assert r_w.ok is False
                assert r_w.denied is True

            assert (await reg.execute("expense_delete", {"id": eid}, ctx_auto)).ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. CRUD, Normalization, Filtering, Ordering & Soft-Delete
# ---------------------------------------------------------------------------


def test_crud_filters_ordering_and_soft_delete(tmp_path: Path) -> None:
    db_file = tmp_path / "crud.db"

    async def _run() -> None:
        store = ExpenseStore(db_file, now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            entries = [
                {"amount": "12.00", "category": "  Food\t", "note": "Lunch\r\nSandwich", "date": "2026-05-01"},
                {"amount": 25, "category": "Transport", "note": "Metro pass 100%", "date": "2026-06-10"},
                {"amount": "8.50", "category": "food", "note": "foo_bar cafe latte", "date": "2026-06-10"},
                {"amount": "4.25", "category": "Coffee", "note": "fooxbar espresso 1000", "date": None},
            ]
            ids: list[int] = []
            for e in entries:
                r = await reg.execute("expense_add", e, ctx)
                assert r.ok is True
                ids.append(_parse_output(r)["expense"]["id"])

            # Verify default UTC date & normalization
            r_all = await reg.execute("expense_list", {}, ctx)
            items = _parse_output(r_all)["expenses"]
            assert [i["id"] for i in items] == [ids[3], ids[2], ids[1], ids[0]]
            assert items[0]["date"] == "2026-06-15"
            assert items[0]["created_at"] == "2026-06-15T18:30:00Z"
            assert items[3]["category"] == "food"
            assert items[3]["note"] == "Lunch\nSandwich"

            # Category filter (case-insensitive)
            r_cat = await reg.execute("expense_list", {"category": "FOOD"}, ctx)
            assert [i["id"] for i in _parse_output(r_cat)["expenses"]] == [ids[2], ids[0]]

            # Month filter
            r_month = await reg.execute("expense_list", {"month": "2026-05"}, ctx)
            assert [i["id"] for i in _parse_output(r_month)["expenses"]] == [ids[0]]

            # Date range filter
            r_range = await reg.execute(
                "expense_list",
                {"date_from": "2026-06-01", "date_to": "2026-06-10"},
                ctx,
            )
            assert [i["id"] for i in _parse_output(r_range)["expenses"]] == [ids[2], ids[1]]

            # LIKE wildcard escaping
            r_pct = await reg.execute("expense_list", {"query": "100%"}, ctx)
            assert [i["id"] for i in _parse_output(r_pct)["expenses"]] == [ids[1]]

            r_us = await reg.execute("expense_list", {"query": "foo_bar"}, ctx)
            assert [i["id"] for i in _parse_output(r_us)["expenses"]] == [ids[2]]

            # Limit
            r_lim = await reg.execute("expense_list", {"limit": 2}, ctx)
            assert len(_parse_output(r_lim)["expenses"]) == 2

            # Soft delete & SQLite retention verification
            r_del = await reg.execute("expense_delete", {"id": ids[1]}, ctx)
            assert r_del.ok is True
            del_data = _parse_output(r_del)
            assert del_data["deleted_id"] == ids[1]
            assert del_data["deleted_at"] == "2026-06-15T18:30:00Z"

            r_after = await reg.execute("expense_list", {}, ctx)
            assert [i["id"] for i in _parse_output(r_after)["expenses"]] == [ids[3], ids[2], ids[0]]

            conn = sqlite3.connect(str(db_file))
            try:
                row = conn.execute(
                    "SELECT is_deleted, deleted_at FROM expenses WHERE id = ?",
                    (ids[1],),
                ).fetchone()
            finally:
                conn.close()
            assert row == (1, "2026-06-15T18:30:00Z")

            # Double delete fails
            assert (await reg.execute("expense_delete", {"id": ids[1]}, ctx)).ok is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Decimal Summary Math & Float-Drift Immunity
# ---------------------------------------------------------------------------


def test_decimal_math_summary_and_deleted_exclusion() -> None:
    async def _run() -> None:
        store = ExpenseStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            # Classic float drift: 0.10 + 0.20 == 0.30 (exact 30 cents)
            await reg.execute("expense_add", {"amount": 0.10, "category": "snacks", "date": "2026-06-01"}, ctx)
            await reg.execute("expense_add", {"amount": 0.20, "category": "snacks", "date": "2026-06-02"}, ctx)
            # 19.99 * 3 == 59.97
            for d in ("2026-05-03", "2026-05-10", "2026-06-05"):
                await reg.execute("expense_add", {"amount": "19.99", "category": "books", "date": d}, ctx)
            # Add then delete an expense so it must not count in totals
            r_drop = await reg.execute("expense_add", {"amount": "100.00", "category": "books", "date": "2026-06-06"}, ctx)
            await reg.execute("expense_delete", {"id": _parse_output(r_drop)["expense"]["id"]}, ctx)

            res = await reg.execute("expense_summary", {}, ctx)
            assert res.ok is True
            s = _parse_output(res)["summary"]
            assert s["count"] == 5
            assert s["total"] == "60.27"
            assert s["total_cents"] == 6027

            by_cat = {c["category"]: c for c in s["by_category"]}
            assert by_cat["books"]["total"] == "59.97"
            assert by_cat["books"]["total_cents"] == 5997
            assert by_cat["books"]["count"] == 3
            assert by_cat["snacks"]["total"] == "0.30"
            assert by_cat["snacks"]["total_cents"] == 30
            assert by_cat["snacks"]["count"] == 2
            # Sorted by total_cents DESC
            assert [c["category"] for c in s["by_category"]] == ["books", "snacks"]

            by_month = {m["month"]: m for m in s["by_month"]}
            assert by_month["2026-06"]["total"] == "20.29"
            assert by_month["2026-05"]["total"] == "39.98"
            # Sorted by month DESC
            assert [m["month"] for m in s["by_month"]] == ["2026-06", "2026-05"]
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Budget Under / At Limit / Over Status & Upsert
# ---------------------------------------------------------------------------


def test_budget_under_at_limit_over_and_upsert() -> None:
    async def _run() -> None:
        store = ExpenseStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            # Overall via category=None, then updated via category="overall"
            b1 = await reg.execute("budget_set", {"monthly_limit": "50.00", "category": None}, ctx)
            assert b1.ok is True
            assert _parse_output(b1)["budget"]["scope"] == "overall"
            assert _parse_output(b1)["budget"]["category"] is None

            b2 = await reg.execute("budget_set", {"monthly_limit": "100.00", "category": "overall"}, ctx)
            assert b2.ok is True
            assert _parse_output(b2)["budget"]["monthly_limit"] == "100.00"

            await reg.execute("budget_set", {"monthly_limit": "60.00", "category": "Food"}, ctx)
            await reg.execute("budget_set", {"monthly_limit": "25.00", "category": "transit"}, ctx)
            await reg.execute("budget_set", {"monthly_limit": "40.00", "category": "gym"}, ctx)

            # June spending: food = 75.50 (over), transit = 25.00 (at_limit), gym = 0.00 (under), total = 100.50 (over)
            await reg.execute("expense_add", {"amount": "45.25", "category": "food", "date": "2026-06-02"}, ctx)
            await reg.execute("expense_add", {"amount": "30.25", "category": "food", "date": "2026-06-04"}, ctx)
            await reg.execute("expense_add", {"amount": "25.00", "category": "transit", "date": "2026-06-05"}, ctx)
            # May spending must not affect June budget_status
            await reg.execute("expense_add", {"amount": "500.00", "category": "food", "date": "2026-05-20"}, ctx)

            res = await reg.execute("expense_summary", {"month": "2026-06"}, ctx)
            assert res.ok is True
            bs = _parse_output(res)["summary"]["budget_status"]
            assert bs["any_over_budget"] is True

            ov = bs["overall"]
            assert ov["spent"] == "100.50"
            assert ov["remaining"] == "-0.50"
            assert ov["utilization_pct"] == 100.5
            assert ov["status"] == "over"
            assert ov["over_budget"] is True

            by_cat = {c["category"]: c for c in bs["by_category"]}
            assert by_cat["food"]["status"] == "over"
            assert by_cat["food"]["remaining"] == "-15.50"
            assert by_cat["food"]["over_budget"] is True

            assert by_cat["transit"]["status"] == "at_limit"
            assert by_cat["transit"]["remaining"] == "0.00"
            assert by_cat["transit"]["utilization_pct"] == 100.0
            assert by_cat["transit"]["over_budget"] is False

            assert by_cat["gym"]["status"] == "under"
            assert by_cat["gym"]["spent"] == "0.00"
            assert by_cat["gym"]["remaining"] == "40.00"
            assert by_cat["gym"]["utilization_pct"] == 0.0
            assert by_cat["gym"]["over_budget"] is False

            # Raise budgets so everything is under
            await reg.execute("budget_set", {"monthly_limit": "200.00", "category": "overall"}, ctx)
            await reg.execute("budget_set", {"monthly_limit": "100.00", "category": "food"}, ctx)
            res2 = await reg.execute("expense_summary", {"month": "2026-06", "category": "food"}, ctx)
            s2 = _parse_output(res2)["summary"]
            assert s2["budget_status"]["overall"]["status"] == "under"
            assert [c["category"] for c in s2["budget_status"]["by_category"]] == ["food"]
            assert s2["budget_status"]["by_category"][0]["status"] == "under"
            assert s2["budget_status"]["any_over_budget"] is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Validation Edge Cases
# ---------------------------------------------------------------------------


def test_validation_edge_cases() -> None:
    async def _run() -> None:
        store = ExpenseStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            bad_amounts: list[Any] = [
                0,
                -5,
                "-0.01",
                True,
                False,
                None,
                float("nan"),
                float("inf"),
                float("-inf"),
                "NaN",
                "Infinity",
                "-Infinity",
                "12.345",
                0.001,
                "10.500",
                "$10",
                "1_000",
                "abc",
                "",
                1e15,
            ]
            for amt in bad_amounts:
                r = await reg.execute("expense_add", {"amount": amt, "category": "food"}, ctx)
                assert r.ok is False, f"Expected failure for amount={amt!r}"
                assert _parse_output(r)["ok"] is False

                rb = await reg.execute("budget_set", {"monthly_limit": amt, "category": "food"}, ctx)
                assert rb.ok is False, f"Expected failure for monthly_limit={amt!r}"

            # Bad categories, notes, dates
            bad_adds: list[dict[str, Any]] = [
                {"amount": "10.00", "category": ""},
                {"amount": "10.00", "category": "   "},
                {"amount": "10.00", "category": "overall"},
                {"amount": "10.00", "category": "__overall__"},
                {"amount": "10.00", "category": 123},
                {"amount": "10.00", "category": "food", "note": 99},
                {"amount": "10.00", "category": "food", "date": "2026-02-30"},
                {"amount": "10.00", "category": "food", "date": "2026-2-5"},
                {"amount": "10.00", "category": "food", "date": "not-a-date"},
            ]
            for payload in bad_adds:
                r = await reg.execute("expense_add", payload, ctx)
                assert r.ok is False, f"Expected failure for payload={payload!r}"

            # Reserved key rejected in budget_set
            assert (await reg.execute("budget_set", {"monthly_limit": 50, "category": "__overall__"}, ctx)).ok is False

            # Bad filters & months & limits
            for bad_month in ("2026-13", "2026-00", "2026-6", "2026/06", 202606):
                assert (await reg.execute("expense_list", {"month": bad_month}, ctx)).ok is False
                assert (await reg.execute("expense_summary", {"month": bad_month}, ctx)).ok is False

            assert (
                await reg.execute("expense_list", {"date_from": "2026-06-20", "date_to": "2026-06-01"}, ctx)
            ).ok is False
            assert (
                await reg.execute("expense_summary", {"date_from": "2026-06-20", "date_to": "2026-06-01"}, ctx)
            ).ok is False

            for bad_limit in (True, False, 0, -3, "abc", 2.5):
                assert (await reg.execute("expense_list", {"limit": bad_limit}, ctx)).ok is False

            for bad_id in (9999, 0, -1, True, False, 1.5, "xyz", None):
                assert (await reg.execute("expense_delete", {"id": bad_id}, ctx)).ok is False

            # Decimal instance accepted directly by store
            rec = store.add(amount=Decimal("12.34"), category="misc")
            assert rec.amount_cents == 1234
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. EventBus Announcements
# ---------------------------------------------------------------------------


def test_event_bus_announcements_and_fault_tolerance() -> None:
    async def _run() -> None:
        store = ExpenseStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            bus = _RecordingBus()
            ctx = ToolContext(bus=bus)

            r_add = await reg.execute("expense_add", {"amount": "9.99", "category": "music"}, ctx)
            assert r_add.ok is True
            eid = _parse_output(r_add)["expense"]["id"]

            r_bud = await reg.execute("budget_set", {"monthly_limit": "50.00", "category": "music"}, ctx)
            assert r_bud.ok is True

            # Read-only calls must emit nothing
            assert (await reg.execute("expense_list", {}, ctx)).ok is True
            assert (await reg.execute("expense_summary", {}, ctx)).ok is True

            r_del = await reg.execute("expense_delete", {"id": eid}, ctx)
            assert r_del.ok is True

            topics = [ev.topic for ev in bus.events]
            assert topics == ["expense.added", "expense.budget_set", "expense.deleted"]
            assert all(ev.source == "expense" for ev in bus.events)
            assert bus.events[0].payload["amount"] == "9.99"
            assert bus.events[1].payload["monthly_limit"] == "50.00"
            assert bus.events[2].payload["id"] == eid

            # Failing bus must not break tool execution
            ctx_fail = ToolContext(bus=_RecordingBus(fail=True))
            r_ok = await reg.execute("expense_add", {"amount": "1.00", "category": "gum"}, ctx_fail)
            assert r_ok.ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Persistence Across Reopen & Context Store Resolution
# ---------------------------------------------------------------------------


def test_file_backed_persistence_and_context_resolution(tmp_path: Path) -> None:
    db_file = tmp_path / "expenses.db"

    async def _run() -> None:
        store1 = ExpenseStore(db_file, now_fn=_fixed_clock)
        try:
            reg1 = _make_registry(store=store1)
            r_add = await reg1.execute(
                "expense_add",
                {"amount": "42.75", "category": "groceries", "note": "Weekly market", "date": "2026-06-12"},
                ToolContext(),
            )
            assert r_add.ok is True
            saved_id = _parse_output(r_add)["expense"]["id"]
            assert (
                await reg1.execute("budget_set", {"monthly_limit": "300.00", "category": "groceries"}, ToolContext())
            ).ok is True
        finally:
            store1.close()

        assert db_file.exists()

        store2 = ExpenseStore(db_file, now_fn=_fixed_clock)
        try:
            reg2 = _make_registry(store=store2)
            r_list = await reg2.execute("expense_list", {"category": "groceries"}, ToolContext())
            items = _parse_output(r_list)["expenses"]
            assert len(items) == 1
            assert items[0]["id"] == saved_id
            assert items[0]["amount"] == "42.75"

            r_sum = await reg2.execute("expense_summary", {"month": "2026-06"}, ToolContext())
            bs = _parse_output(r_sum)["summary"]["budget_status"]
            assert bs["by_category"][0]["category"] == "groceries"
            assert bs["by_category"][0]["monthly_limit"] == "300.00"
            assert bs["by_category"][0]["spent"] == "42.75"
            assert bs["by_category"][0]["status"] == "under"
        finally:
            store2.close()

        # Context resolution: state > global_config > memory sibling
        reg_unbound = _make_registry()

        state_store = ExpenseStore(":memory:", now_fn=_fixed_clock)
        try:
            ctx_state = ToolContext(state=SimpleNamespace(expense_store=state_store))
            assert (await reg_unbound.execute("expense_add", {"amount": "5.00", "category": "tea"}, ctx_state)).ok is True
            assert len(state_store.list_expenses()) == 1
        finally:
            state_store.close()

        cfg_db = tmp_path / "custom" / "my_expenses.db"
        ctx_cfg = ToolContext(global_config={"expense": {"db_path": str(cfg_db)}})
        assert (await reg_unbound.execute("expense_add", {"amount": "7.00", "category": "tea"}, ctx_cfg)).ok is True
        assert cfg_db.exists()

        mem_dir = tmp_path / "mem_dir"
        mem_dir.mkdir(parents=True, exist_ok=True)
        ctx_mem = ToolContext(memory=SimpleNamespace(db_path=mem_dir / "memory.db"))
        assert (await reg_unbound.execute("expense_add", {"amount": "3.00", "category": "tea"}, ctx_mem)).ok is True
        assert (mem_dir / DEFAULT_EXPENSE_DB_FILENAME).exists()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Non-Regression: Capability Manifest & STATIC_SYSTEM_PROMPT Invariance
# ---------------------------------------------------------------------------


def test_capability_manifest_and_static_prompt_invariance() -> None:
    before_bytes = STATIC_SYSTEM_PROMPT.encode("utf-8")
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    store = ExpenseStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
        assert "expense" in manifest

        after_bytes = STATIC_SYSTEM_PROMPT.encode("utf-8")
        assert after_bytes == before_bytes
        assert hashlib.sha256(after_bytes).hexdigest() == before_sha
    finally:
        store.close()
