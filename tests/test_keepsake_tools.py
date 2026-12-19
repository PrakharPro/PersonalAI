from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import STATIC_SYSTEM_PROMPT
from core.self_model import build_static_capability_manifest
from core.tools.keepsake_tools import (
    DEFAULT_KEEPSAKE_DB_FILENAME,
    KeepsakeStore,
    register_keepsake_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


_FIXED_NOW = datetime(2026, 6, 15, 18, 30, 0, tzinfo=timezone.utc)


def _fixed_clock() -> datetime:
    return _FIXED_NOW


def _make_registry(store: KeepsakeStore | None = None, db_path: str | Path | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    register_keepsake_tools(reg, store=store, db_path=db_path)
    return reg


def _parse_output(res: Any) -> dict[str, Any]:
    return json.loads(res.output)


# ---------------------------------------------------------------------------
# 1. Registration & OpenAI Schema Strictness
# ---------------------------------------------------------------------------


def test_registration_metadata_and_openai_schemas() -> None:
    store = KeepsakeStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        specs = {s.name: s for s in reg.list_specs(include_blocked=True)}
        assert {"keepsake_add", "keepsake_list", "keepsake_forget"}.issubset(specs.keys())

        add_spec = specs["keepsake_add"]
        assert add_spec.tier == ToolTier.SAFE_WRITE
        assert add_spec.mutating is True
        assert add_spec.worker_allowed is False
        assert add_spec.source == "keepsake"

        list_spec = specs["keepsake_list"]
        assert list_spec.tier == ToolTier.READ_ONLY
        assert list_spec.mutating is False
        assert list_spec.worker_allowed is True
        assert list_spec.source == "keepsake"

        forget_spec = specs["keepsake_forget"]
        assert forget_spec.tier == ToolTier.SAFE_WRITE
        assert forget_spec.mutating is True
        assert forget_spec.worker_allowed is False
        assert forget_spec.source == "keepsake"

        for name in ("keepsake_add", "keepsake_list", "keepsake_forget"):
            schema = specs[name].to_openai_tool()["function"]["parameters"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert schema["required"] == sorted(schema["properties"].keys())

        chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert chat_names == {"keepsake_add", "keepsake_list", "keepsake_forget"}

        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"keepsake_list"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Trust Mode & Scope Enforcement
# ---------------------------------------------------------------------------


def test_trust_modes_and_worker_scope_enforcement() -> None:
    async def _run() -> None:
        store = KeepsakeStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)

            # full_auto allows all three tools directly
            ctx_auto = ToolContext(trust_mode="full_auto")
            r_add = await reg.execute("keepsake_add", {"moment": "Shared tea after debugging"}, ctx_auto)
            assert r_add.ok is True
            kid = _parse_output(r_add)["keepsake"]["id"]

            r_list = await reg.execute("keepsake_list", {}, ctx_auto)
            assert r_list.ok is True
            assert _parse_output(r_list)["count"] == 1

            # supervised & plan allow keepsake_list, require approval for mutations
            for mode in ("supervised", "plan"):
                ctx_mode = ToolContext(trust_mode=mode)
                r_ro = await reg.execute("keepsake_list", {}, ctx_mode)
                assert r_ro.ok is True

                r_add_denied = await reg.execute("keepsake_add", {"moment": "Should wait"}, ctx_mode)
                assert r_add_denied.ok is False
                assert r_add_denied.denied is True
                assert r_add_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_forget_denied = await reg.execute("keepsake_forget", {"id": kid}, ctx_mode)
                assert r_forget_denied.ok is False
                assert r_forget_denied.denied is True
                assert r_forget_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_add_ok = await reg.execute(
                    "keepsake_add",
                    {"moment": f"Approved in {mode}"},
                    ctx_mode,
                    approved=True,
                )
                assert r_add_ok.ok is True

            # worker scope allows keepsake_list only
            ctx_worker = ToolContext(trust_mode="full_auto")
            rw_list = await reg.execute("keepsake_list", {}, ctx_worker, scope="worker")
            assert rw_list.ok is True

            rw_add = await reg.execute("keepsake_add", {"moment": "Blocked in worker"}, ctx_worker, scope="worker")
            assert rw_add.ok is False
            assert rw_add.denied is True

            rw_forget = await reg.execute("keepsake_forget", {"id": kid}, ctx_worker, scope="worker")
            assert rw_forget.ok is False
            assert rw_forget.denied is True

            # Approved forget works in full_auto
            r_forget = await reg.execute("keepsake_forget", {"id": kid}, ctx_auto)
            assert r_forget.ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. File-Backed SQLite Persistence
# ---------------------------------------------------------------------------


def test_file_backed_persistence_across_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "keepsakes.db"

    async def _run() -> None:
        store1 = KeepsakeStore(db_file, now_fn=_fixed_clock)
        try:
            reg1 = _make_registry(store=store1)
            res = await reg1.execute(
                "keepsake_add",
                {
                    "title": "First Launch",
                    "moment": "Shipped the overlay without regressions.",
                    "tags": ["Milestone", "Desktop"],
                    "date": "2026-06-10",
                },
                ToolContext(),
            )
            assert res.ok is True
            saved_id = _parse_output(res)["keepsake"]["id"]
        finally:
            store1.close()

        assert db_file.exists()

        store2 = KeepsakeStore(db_file, now_fn=_fixed_clock)
        try:
            reg2 = _make_registry(store=store2)
            res_list = await reg2.execute("keepsake_list", {"tag": "milestone"}, ToolContext())
            assert res_list.ok is True
            data = _parse_output(res_list)
            assert data["count"] == 1
            entry = data["keepsakes"][0]
            assert entry["id"] == saved_id
            assert entry["title"] == "First Launch"
            assert entry["tags"] == ["milestone", "desktop"]
            assert entry["date"] == "2026-06-10"
        finally:
            store2.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. keepsake_add Behavior & Input Validation
# ---------------------------------------------------------------------------


def test_keepsake_add_defaults_normalization_and_validation() -> None:
    async def _run() -> None:
        store = KeepsakeStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            # Default UTC date, tag trim/lowercase/dedupe/control-char strip/empty removal
            r1 = await reg.execute(
                "keepsake_add",
                {
                    "title": "  Rainy\tEvening\nSketch  ",
                    "moment": "  Drew a little mascot doodle.\r\nFelt calm.  ",
                    "tags": ["  Art ", "art", "Cozy\nVibes", "   ", "\x07", "Sketch"],
                    "date": None,
                },
                ctx,
            )
            assert r1.ok is True
            k1 = _parse_output(r1)["keepsake"]
            assert k1["date"] == "2026-06-15"
            assert k1["created_at"] == "2026-06-15T18:30:00Z"
            assert k1["title"] == "Rainy Evening Sketch"
            assert k1["moment"] == "Drew a little mascot doodle.\nFelt calm."
            assert k1["tags"] == ["art", "cozy vibes", "sketch"]

            # Explicit valid date and null title/tags
            r2 = await reg.execute(
                "keepsake_add",
                {
                    "moment": "Won our first late-night chess match.",
                    "title": None,
                    "tags": None,
                    "date": "2026-05-01",
                },
                ctx,
            )
            assert r2.ok is True
            k2 = _parse_output(r2)["keepsake"]
            assert k2["date"] == "2026-05-01"
            assert k2["title"] == ""
            assert k2["tags"] == []

            # Validation failures
            bad_cases: list[dict[str, Any]] = [
                {"moment": ""},
                {"moment": "   \n\t  "},
                {"moment": 123},
                {"moment": "ok", "title": 999},
                {"moment": "ok", "date": "2026-02-30"},
                {"moment": "ok", "date": "2026-2-5"},
                {"moment": "ok", "date": "not-a-date"},
                {"moment": "ok", "tags": "art"},
                {"moment": "ok", "tags": {"tag": "art"}},
                {"moment": "ok", "tags": ["valid", 42]},
            ]
            for payload in bad_cases:
                res = await reg.execute("keepsake_add", payload, ctx)
                assert res.ok is False, f"Expected failure for {payload!r}"
                assert _parse_output(res)["ok"] is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. keepsake_list Ordering, Tag Exact Match, Date Ranges, Search & Limit
# ---------------------------------------------------------------------------


def test_keepsake_list_filters_ordering_escaping_and_limits() -> None:
    async def _run() -> None:
        store = KeepsakeStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            entries = [
                {"title": "Old Note", "moment": "Spring walk in the park", "tags": ["outdoor"], "date": "2026-03-01"},
                {"title": "Party Night", "moment": "Celebrated launch with cake", "tags": ["party"], "date": "2026-05-10"},
                {"title": "Gallery Trip", "moment": "Loved the pastel oil painting", "tags": ["art", "weekend"], "date": "2026-05-10"},
                {"title": "Focus 100%", "moment": "Finished foo_bar refactor cleanly", "tags": ["coding"], "date": "2026-06-12"},
                {"title": "Focus 1000", "moment": "Finished fooxbar benchmark", "tags": ["coding"], "date": "2026-06-13"},
            ]
            ids: list[int] = []
            for e in entries:
                r = await reg.execute("keepsake_add", e, ctx)
                assert r.ok is True
                ids.append(_parse_output(r)["keepsake"]["id"])

            # Deterministic ordering: moment_date DESC, id DESC
            all_res = await reg.execute("keepsake_list", {}, ctx)
            assert all_res.ok is True
            got_ids = [item["id"] for item in _parse_output(all_res)["keepsakes"]]
            assert got_ids == [ids[4], ids[3], ids[2], ids[1], ids[0]]

            # Exact case-insensitive tag match ("art" must NOT match "party")
            art_res = await reg.execute("keepsake_list", {"tag": "ART"}, ctx)
            assert art_res.ok is True
            art_items = _parse_output(art_res)["keepsakes"]
            assert [item["id"] for item in art_items] == [ids[2]]

            # Date range inclusive filtering
            range_res = await reg.execute(
                "keepsake_list",
                {"date_from": "2026-05-10", "date_to": "2026-06-12"},
                ctx,
            )
            assert range_res.ok is True
            assert [item["id"] for item in _parse_output(range_res)["keepsakes"]] == [ids[3], ids[2], ids[1]]

            # Inverted date range rejected
            inv_res = await reg.execute(
                "keepsake_list",
                {"date_from": "2026-06-20", "date_to": "2026-05-01"},
                ctx,
            )
            assert inv_res.ok is False

            # Search across title, moment, tags + LIKE wildcard escaping
            q_tag = await reg.execute("keepsake_list", {"query": "WEEKEND"}, ctx)
            assert [item["id"] for item in _parse_output(q_tag)["keepsakes"]] == [ids[2]]

            q_pct = await reg.execute("keepsake_list", {"query": "100%"}, ctx)
            assert [item["id"] for item in _parse_output(q_pct)["keepsakes"]] == [ids[3]]

            q_us = await reg.execute("keepsake_list", {"query": "foo_bar"}, ctx)
            assert [item["id"] for item in _parse_output(q_us)["keepsakes"]] == [ids[3]]

            # Limit enforcement & invalid limit rejections
            lim_res = await reg.execute("keepsake_list", {"limit": 2}, ctx)
            assert lim_res.ok is True
            assert len(_parse_output(lim_res)["keepsakes"]) == 2

            for bad_limit in (True, False, 0, -5, "abc", 2.5):
                bad_res = await reg.execute("keepsake_list", {"limit": bad_limit}, ctx)
                assert bad_res.ok is False, f"Expected failure for limit={bad_limit!r}"
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. keepsake_forget Soft-Delete & ID Validation
# ---------------------------------------------------------------------------


def test_keepsake_forget_soft_delete_and_validation(tmp_path: Path) -> None:
    db_file = tmp_path / "soft_delete.db"

    async def _run() -> None:
        store = KeepsakeStore(db_file, now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            r_add = await reg.execute("keepsake_add", {"moment": "Keep in history"}, ctx)
            kid = _parse_output(r_add)["keepsake"]["id"]

            r_del = await reg.execute("keepsake_forget", {"id": kid}, ctx)
            assert r_del.ok is True
            del_data = _parse_output(r_del)
            assert del_data["forgotten_id"] == kid
            assert del_data["deleted_at"] == "2026-06-15T18:30:00Z"

            # Removed from keepsake_list
            r_list = await reg.execute("keepsake_list", {}, ctx)
            assert _parse_output(r_list)["count"] == 0

            # Still retained in SQLite with is_deleted=1 and non-null deleted_at
            conn = sqlite3.connect(str(db_file))
            try:
                row = conn.execute(
                    "SELECT is_deleted, deleted_at FROM keepsakes WHERE id = ?",
                    (kid,),
                ).fetchone()
            finally:
                conn.close()
            assert row is not None
            assert row[0] == 1
            assert row[1] == "2026-06-15T18:30:00Z"

            # Second forget fails
            r_del2 = await reg.execute("keepsake_forget", {"id": kid}, ctx)
            assert r_del2.ok is False

            # Nonexistent & malformed IDs fail
            for bad_id in (9999, 0, -1, True, False, 1.5, "xyz", None):
                r_bad = await reg.execute("keepsake_forget", {"id": bad_id}, ctx)
                assert r_bad.ok is False, f"Expected failure for id={bad_id!r}"
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Context-Based Store Resolution
# ---------------------------------------------------------------------------


def test_context_store_resolution(tmp_path: Path) -> None:
    async def _run() -> None:
        reg = _make_registry()  # unbound: resolves from ToolContext

        # 7a. ctx.state.keepsake_store
        state_store = KeepsakeStore(":memory:", now_fn=_fixed_clock)
        try:
            ctx_state = ToolContext(state=SimpleNamespace(keepsake_store=state_store))
            r1 = await reg.execute("keepsake_add", {"moment": "From state store"}, ctx_state)
            assert r1.ok is True
            assert len(state_store.list_keepsakes()) == 1
        finally:
            state_store.close()

        # 7b. ctx.global_config["keepsake"]["db_path"]
        cfg_db = tmp_path / "custom" / "my_keepsakes.db"
        ctx_cfg = ToolContext(global_config={"keepsake": {"db_path": str(cfg_db)}})
        r2 = await reg.execute("keepsake_add", {"moment": "From global config"}, ctx_cfg)
        assert r2.ok is True
        assert cfg_db.exists()
        r2_list = await reg.execute("keepsake_list", {}, ctx_cfg)
        assert _parse_output(r2_list)["count"] == 1

        # 7c. Sibling keepsakes.db next to ctx.memory.db_path
        mem_dir = tmp_path / "mem_dir"
        mem_dir.mkdir(parents=True, exist_ok=True)
        mem_stub = SimpleNamespace(db_path=mem_dir / "memory.db")
        ctx_mem = ToolContext(memory=mem_stub)
        r3 = await reg.execute("keepsake_add", {"moment": "Sibling of memory.db"}, ctx_mem)
        assert r3.ok is True
        sibling_db = mem_dir / DEFAULT_KEEPSAKE_DB_FILENAME
        assert sibling_db.exists()
        r3_list = await reg.execute("keepsake_list", {}, ctx_mem)
        assert _parse_output(r3_list)["count"] == 1
    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Non-Regression: Capability Manifest & STATIC_SYSTEM_PROMPT
# ---------------------------------------------------------------------------


def test_capability_manifest_includes_keepsake_source() -> None:
    store = KeepsakeStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
        assert "keepsake" in manifest
        assert isinstance(STATIC_SYSTEM_PROMPT, str)
        assert len(STATIC_SYSTEM_PROMPT) > 0
    finally:
        store.close()
