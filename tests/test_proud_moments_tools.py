from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.brain import STATIC_SYSTEM_PROMPT
from core.bus import Event
from core.self_model import build_static_capability_manifest
from core.tools.proud_moments_tools import (
    DEFAULT_DB_PATH,
    ProudMomentsLedger,
    get_proud_moments_ledger,
    register_proud_moments_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


class _TickingClock:
    def __init__(self, timestamps: list[datetime]) -> None:
        self._timestamps = list(timestamps)
        self._idx = 0

    def __call__(self) -> datetime:
        if self._idx >= len(self._timestamps):
            return self._timestamps[-1]
        ts = self._timestamps[self._idx]
        self._idx += 1
        return ts


def test_ledger_crud_persistence_and_soft_delete(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "proud_moments.db"
    clock = _TickingClock(
        [
            datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 12, 30, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 12, 18, 45, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 13, 8, 15, 0, tzinfo=timezone.utc),
        ]
    )
    ledger = ProudMomentsLedger(db_file, now_fn=clock)

    assert not db_file.exists()  # Lazy init: file not created before first operation

    m1 = ledger.add(
        title="  Shipped\tfirst   module\n",
        category="milestone",
        reflection="Clean tests on first run.",
        tags=["Python", "  release ", "python"],
        impact=5,
        achieved_at="2026-12-10",
    )
    m2 = ledger.add(
        title="Kept study streak alive",
        category="habit",
        tags=["focus"],
        impact=3,
        achieved_at="2026-12-12T08:00:00+05:30",  # 02:30:00Z
    )
    m3 = ledger.add(
        title="Fixed subtle race condition",
        category="breakthrough",
        achieved_at="2026-12-12T02:30:00Z",  # ties with m2 -> higher id wins
    )

    assert m1.title == "Shipped first module"
    assert m1.tags == ("python", "release")
    assert m1.achieved_at == "2026-12-10T00:00:00Z"
    assert m1.created_at == "2026-12-10T09:00:00Z"
    assert m2.achieved_at == "2026-12-12T02:30:00Z"
    assert m3.category == "win" or m3.category == "breakthrough"
    assert m3.impact == 3
    assert db_file.exists()

    # Reopen from disk to prove SQLite persistence
    reopened = ProudMomentsLedger(db_file, now_fn=clock)
    items, total = reopened.list_moments()
    assert total == 3
    assert [m.id for m in items] == [m3.id, m2.id, m1.id]
    assert reopened.count_active() == 3

    forgotten = reopened.forget(m2.id)
    assert forgotten is not None
    assert forgotten.id == m2.id
    assert forgotten.is_deleted is True
    assert forgotten.deleted_at == "2026-12-13T08:15:00Z"

    # Double forget returns None and active count drops
    assert reopened.forget(m2.id) is None
    assert reopened.count_active() == 2
    assert reopened.get(m2.id) is None

    soft_row = reopened.get(m2.id, include_deleted=True)
    assert soft_row is not None
    assert soft_row.is_deleted is True
    assert soft_row.deleted_at == "2026-12-13T08:15:00Z"

    remaining, total_after = reopened.list_moments()
    assert total_after == 2
    assert [m.id for m in remaining] == [m3.id, m1.id]


def test_ledger_filtering_tags_query_and_wildcard_escaping(tmp_path: Path) -> None:
    db_file = tmp_path / "filter.db"
    fixed_now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
    ledger = ProudMomentsLedger(db_file, now_fn=lambda: fixed_now)

    ledger.add(
        title="Hit 100% test_coverage goal",
        category="milestone",
        reflection="Zero skipped cases across core.",
        tags=["goals", "testing"],
        impact=5,
        achieved_at="2026-12-01",
    )
    ledger.add(
        title="Quick Go prototype",
        category="win",
        reflection="Learned channels and select.",
        tags=["go", "backend"],
        impact=2,
        achieved_at="2026-12-02",
    )
    ledger.add(
        title="Deep reflection on pacing",
        category="reflection",
        reflection="Rest days prevented burnout.",
        tags=["wellness", "goals"],
        impact=4,
        achieved_at="2026-12-03",
    )
    ledger.add(
        title="Refactored parser_v2",
        category="breakthrough",
        reflection="Cut latency in half.",
        tags=["backend"],
        impact=4,
        achieved_at="2026-12-04",
    )

    by_cat, cat_total = ledger.list_moments(category="milestone")
    assert cat_total == 1
    assert by_cat[0].title == "Hit 100% test_coverage goal"

    all_items, all_total = ledger.list_moments(category="all")
    assert all_total == 4
    assert len(all_items) == 4

    # Exact tag matching: 'go' must NOT match 'goals'
    go_items, go_total = ledger.list_moments(tag="GO")
    assert go_total == 1
    assert go_items[0].title == "Quick Go prototype"

    # Case-insensitive query across title, reflection, and tags
    burnout_items, _ = ledger.list_moments(query="BURNOUT")
    assert [m.category for m in burnout_items] == ["reflection"]

    tag_query_items, _ = ledger.list_moments(query="testing")
    assert [m.title for m in tag_query_items] == ["Hit 100% test_coverage goal"]

    # Literal SQL wildcard escaping for '%' and '_'
    pct_items, pct_total = ledger.list_moments(query="100%")
    assert pct_total == 1
    assert pct_items[0].title == "Hit 100% test_coverage goal"

    underscore_items, underscore_total = ledger.list_moments(query="test_cov")
    assert underscore_total == 1
    assert underscore_items[0].title == "Hit 100% test_coverage goal"

    no_match_wildcard, no_match_total = ledger.list_moments(query="testXcov")
    assert no_match_total == 0
    assert no_match_wildcard == []

    # min_impact + limit preserves accurate total_matching
    high_items, high_total = ledger.list_moments(min_impact=4, limit=2)
    assert high_total == 3
    assert len(high_items) == 2
    assert [m.achieved_at for m in high_items] == [
        "2026-12-04T00:00:00Z",
        "2026-12-03T00:00:00Z",
    ]


def test_tool_registration_tiers_worker_eligibility_and_openai_schemas(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_proud_moments_tools(reg, db_path=tmp_path / "schema.db")

    add_spec = reg.get("proud_add")
    list_spec = reg.get("proud_list")
    forget_spec = reg.get("proud_forget")
    assert add_spec is not None and list_spec is not None and forget_spec is not None

    assert add_spec.tier == ToolTier.SAFE_WRITE
    assert add_spec.mutating is True
    assert add_spec.worker_allowed is False
    assert add_spec.source == "proud_moments"
    assert reg.is_worker_eligible(add_spec) is False

    assert list_spec.tier == ToolTier.READ_ONLY
    assert list_spec.mutating is False
    assert list_spec.worker_allowed is True
    assert list_spec.source == "proud_moments"
    assert reg.is_worker_eligible(list_spec) is True

    assert forget_spec.tier == ToolTier.SAFE_WRITE
    assert forget_spec.mutating is True
    assert forget_spec.worker_allowed is False
    assert forget_spec.source == "proud_moments"
    assert reg.is_worker_eligible(forget_spec) is False

    for spec in (add_spec, list_spec, forget_spec):
        schema = spec.to_openai_tool()["function"]["parameters"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema["required"] == sorted(schema["properties"].keys())

    # Optional fields must accept null for strict OpenAI schema compliance
    add_props = add_spec.to_openai_tool()["function"]["parameters"]["properties"]
    assert add_props["title"]["type"] == "string"
    for opt_key in ("category", "reflection", "tags", "impact", "achieved_at"):
        assert isinstance(add_props[opt_key]["type"], list)
        assert "null" in add_props[opt_key]["type"]
    assert None in add_props["category"]["enum"]

    list_props = list_spec.to_openai_tool()["function"]["parameters"]["properties"]
    for opt_key in ("category", "tag", "query", "min_impact", "limit"):
        assert isinstance(list_props[opt_key]["type"], list)
        assert "null" in list_props[opt_key]["type"]
    assert None in list_props["category"]["enum"]


async def test_tool_execution_lifecycle_and_event_bus(tmp_path: Path) -> None:
    db_file = tmp_path / "tools.db"
    fixed_now = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
    ledger = ProudMomentsLedger(db_file, now_fn=lambda: fixed_now)

    reg1 = ToolRegistry()
    register_proud_moments_tools(reg1, ledger=ledger)
    bus = _FakeBus()
    ctx = ToolContext(bus=bus)

    add_res = await reg1.execute(
        "proud_add",
        {
            "title": "Finished capstone demo",
            "category": "milestone",
            "reflection": "Nailed the live Q&A.",
            "tags": ["school", "demo"],
            "impact": 5,
            "achieved_at": "2026-12-19",
        },
        ctx,
    )
    assert add_res.ok is True
    add_payload = json.loads(add_res.output)
    assert add_payload["ok"] is True
    moment_id = add_payload["moment"]["id"]
    assert add_payload["moment"]["achieved_at"] == "2026-12-19T00:00:00Z"
    assert len(bus.events) == 1
    assert bus.events[0].topic == "proud_moments.updated"
    assert bus.events[0].payload == {"action": "add", "id": moment_id, "category": "milestone"}

    # Second ToolRegistry bound only by db_path reads the persisted record
    reg2 = ToolRegistry()
    register_proud_moments_tools(reg2, db_path=db_file)
    list_res = await reg2.execute("proud_list", {"category": "milestone", "tag": "demo"}, ctx)
    assert list_res.ok is True
    list_payload = json.loads(list_res.output)
    assert list_payload["count"] == 1
    assert list_payload["total_matching"] == 1
    assert list_payload["moments"][0]["id"] == moment_id
    # Read-only list emits no update event
    assert len(bus.events) == 1

    forget_res = await reg2.execute("proud_forget", {"id": moment_id}, ctx)
    assert forget_res.ok is True
    forget_payload = json.loads(forget_res.output)
    assert forget_payload == {
        "ok": True,
        "forgotten_id": moment_id,
        "title": "Finished capstone demo",
        "category": "milestone",
    }
    assert len(bus.events) == 2
    assert bus.events[1].topic == "proud_moments.updated"
    assert bus.events[1].payload == {"action": "forget", "id": moment_id, "category": "milestone"}

    # Second forget returns ok=False
    forget_again = await reg2.execute("proud_forget", {"id": moment_id}, ctx)
    assert forget_again.ok is False
    assert json.loads(forget_again.output)["ok"] is False


async def test_trust_modes_and_worker_scope_enforcement(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_proud_moments_tools(reg, db_path=tmp_path / "policy.db")

    # full_auto allows all 3 without explicit approval
    ctx_auto = ToolContext(trust_mode="full_auto")
    r_add = await reg.execute("proud_add", {"title": "Auto win"}, ctx_auto)
    assert r_add.ok is True
    mid = json.loads(r_add.output)["moment"]["id"]
    r_list = await reg.execute("proud_list", {}, ctx_auto)
    assert r_list.ok is True

    # supervised and plan allow proud_list, gate proud_add/proud_forget behind approval
    for mode in ("supervised", "plan"):
        ctx_mode = ToolContext(trust_mode=mode)
        assert (await reg.execute("proud_list", {}, ctx_mode)).ok is True

        denied_add = await reg.execute("proud_add", {"title": "Blocked write"}, ctx_mode)
        assert denied_add.ok is False and denied_add.denied is True

        denied_forget = await reg.execute("proud_forget", {"id": mid}, ctx_mode)
        assert denied_forget.ok is False and denied_forget.denied is True

        approved_add = await reg.execute(
            "proud_add",
            {"title": f"Approved in {mode}"},
            ctx_mode,
            approved=True,
        )
        assert approved_add.ok is True

    # worker scope permits proud_list only
    worker_list = await reg.execute("proud_list", {}, ctx_auto, scope="worker")
    assert worker_list.ok is True

    worker_add = await reg.execute("proud_add", {"title": "No worker write"}, ctx_auto, scope="worker")
    assert worker_add.ok is False and worker_add.denied is True

    worker_forget = await reg.execute("proud_forget", {"id": mid}, ctx_auto, scope="worker")
    assert worker_forget.ok is False and worker_forget.denied is True


async def test_input_validation_edge_cases(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_proud_moments_tools(reg, db_path=tmp_path / "validation.db")
    ctx = ToolContext()

    bad_adds: list[dict[str, Any]] = [
        {"title": "   "},
        {"title": "Valid", "category": "nonsense"},
        {"title": "Valid", "impact": True},
        {"title": "Valid", "impact": 0},
        {"title": "Valid", "impact": 6},
        {"title": "Valid", "tags": "not-a-list"},
        {"title": "Valid", "tags": [123]},
        {"title": "Valid", "achieved_at": "not-a-date"},
        {"title": "Valid", "achieved_at": 20261219},
    ]
    for payload in bad_adds:
        res = await reg.execute("proud_add", payload, ctx)
        assert res.ok is False, f"Expected failure for {payload!r}"
        assert json.loads(res.output)["ok"] is False

    # Valid date-only and offset timestamps normalize to UTC 'Z'
    r_date = await reg.execute("proud_add", {"title": "Date only", "achieved_at": "2026-11-05"}, ctx)
    assert r_date.ok is True
    assert json.loads(r_date.output)["moment"]["achieved_at"] == "2026-11-05T00:00:00Z"

    r_tz = await reg.execute(
        "proud_add",
        {"title": "Offset ts", "achieved_at": "2026-11-05T15:30:00+02:00"},
        ctx,
    )
    assert r_tz.ok is True
    assert json.loads(r_tz.output)["moment"]["achieved_at"] == "2026-11-05T13:30:00Z"

    for bad_list in (
        {"category": "unknown"},
        {"min_impact": 0},
        {"min_impact": 6},
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
    ):
        res = await reg.execute("proud_list", bad_list, ctx)
        assert res.ok is False, f"Expected failure for {bad_list!r}"

    for bad_id in (0, -3, True, "abc", None, 99999):
        res = await reg.execute("proud_forget", {"id": bad_id}, ctx)
        assert res.ok is False, f"Expected failure for id={bad_id!r}"


def test_ledger_resolution_order_and_memory_cleanup(tmp_path: Path) -> None:
    explicit = ProudMomentsLedger(":memory:")
    state_ledger = ProudMomentsLedger(":memory:")
    cfg_db = tmp_path / "cfg_proud.db"
    mem_dir = tmp_path / "mem_dir"
    mem_dir.mkdir()
    mem_db = mem_dir / "memory.db"

    ctx_all = ToolContext(
        state=SimpleNamespace(proud_moments_ledger=state_ledger),
        config={"proud_moments": {"db_path": str(cfg_db)}},
        memory=SimpleNamespace(db_path=str(mem_db)),
    )

    assert get_proud_moments_ledger(ctx_all, explicit_ledger=explicit) is explicit
    assert get_proud_moments_ledger(ctx_all) is state_ledger

    ctx_cfg = ToolContext(
        config={"proud_moments": {"db_path": str(cfg_db)}},
        memory=SimpleNamespace(db_path=str(mem_db)),
    )
    assert get_proud_moments_ledger(ctx_cfg).db_path == cfg_db

    ctx_mem = ToolContext(memory=SimpleNamespace(db_path=str(mem_db)))
    assert get_proud_moments_ledger(ctx_mem).db_path == mem_dir.resolve() / "proud_moments.db"

    ctx_mem_in_memory = ToolContext(memory=SimpleNamespace(db_path=":memory:"))
    assert get_proud_moments_ledger(ctx_mem_in_memory).db_path == DEFAULT_DB_PATH

    with ProudMomentsLedger(":memory:") as mem_ledger:
        created = mem_ledger.add(title="In-memory win")
        assert mem_ledger.count_active() == 1
        assert mem_ledger.get(created.id) is not None
    # After close(), fresh table is initialized cleanly
    assert explicit.count_active() == 0
    explicit.close()
    state_ledger.close()


def test_main_wiring_capability_manifest_and_static_prompt_invariance(tmp_path: Path) -> None:
    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert "from core.tools.proud_moments_tools import register_proud_moments_tools" in main_src
    assert "register_proud_moments_tools(tool_registry)" in main_src

    reg = ToolRegistry()
    register_proud_moments_tools(reg, db_path=tmp_path / "manifest.db")
    manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
    assert "proud_moments" in manifest
    assert str(tmp_path) not in manifest

    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")
