from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.brain import STATIC_SYSTEM_PROMPT
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from core.tools.scratchpad_tools import (
    MAX_LIST_LIMIT,
    ScratchpadStore,
    get_scratchpad_store,
    normalize_tags,
    register_scratchpad_tools,
)


def _make_registry_with_store(store: ScratchpadStore) -> ToolRegistry:
    reg = ToolRegistry()
    register_scratchpad_tools(reg, store=store)
    return reg


def test_sqlite_persistence_across_reopen_and_memory_isolation(tmp_path: Path) -> None:
    db_file = tmp_path / "vault" / "scratchpad.db"
    store1 = ScratchpadStore(db_file)
    try:
        n1 = store1.add_note(
            "Ship local-first scratchpad",
            title="Vault Idea",
            tags=["#Idea", "  Web App ", "idea", ""],
            pinned=True,
        )
        n2 = store1.add_note("Buy coffee beans", tags="errands, home, #errands")
        assert n1.tags == ("idea", "web-app")
        assert n2.tags == ("errands", "home")
        assert store1.count_notes() == 2
        assert store1.count_notes(pinned_only=True) == 1
    finally:
        store1.close()

    assert db_file.exists()

    with ScratchpadStore(db_file) as store2:
        notes = store2.list_notes()
        assert [n.id for n in notes] == [n1.id, n2.id]
        fetched = store2.get_note(n1.id)
        assert fetched is not None
        assert fetched.title == "Vault Idea"
        assert fetched.pinned is True
        assert fetched.tags == ("idea", "web-app")

    # Separate :memory: store is completely isolated and does not see disk rows.
    with ScratchpadStore(":memory:") as mem_a, ScratchpadStore(":memory:") as mem_b:
        mem_a.add_note("only in A")
        assert mem_a.count_notes() == 1
        assert mem_b.count_notes() == 0


def test_normalize_tags_rules() -> None:
    assert normalize_tags(None) == []
    assert normalize_tags(["#Idea", "  Web App ", "idea", "", "###"]) == ["idea", "web-app"]
    assert normalize_tags("alpha, beta  #Gamma\nalpha") == ["alpha", "beta", "gamma"]
    with pytest.raises(ValueError):
        normalize_tags(123)


async def test_scratchpad_add_validation_and_sanitization() -> None:
    with ScratchpadStore(":memory:") as store:
        reg = _make_registry_with_store(store)
        ctx = ToolContext()

        res = await reg.execute(
            "scratchpad_add",
            {
                "content": "Line 1\x00\nLine 2  ",
                "title": "  Multi\nline\tTitle  ",
                "tags": ["#Idea", "  Web App ", "idea", ""],
                "pinned": True,
            },
            ctx,
        )
        assert res.ok is True
        payload = json.loads(res.output)
        assert payload["ok"] is True
        note = payload["note"]
        assert note["content"] == "Line 1\nLine 2"
        assert note["title"] == "Multi line Title"
        assert note["tags"] == ["idea", "web-app"]
        assert note["pinned"] is True
        assert store.count_notes() == 1

        # Empty / whitespace-only / non-string content must fail without inserting.
        for bad_args in (
            {"content": ""},
            {"content": "   \n\t  "},
            {"content": "\x00\x00"},
            {"content": None},
            {"content": "valid", "pinned": "yes"},
            {"content": "valid", "title": 123},
            {"content": "valid", "tags": 42},
        ):
            bad_res = await reg.execute("scratchpad_add", bad_args, ctx)
            assert bad_res.ok is False, f"Expected failure for {bad_args!r}"
        assert store.count_notes() == 1


async def test_scratchpad_list_ordering_filters_and_literal_search() -> None:
    with ScratchpadStore(":memory:") as store:
        reg = _make_registry_with_store(store)
        ctx = ToolContext()

        empty_res = await reg.execute("scratchpad_list", {}, ctx)
        assert empty_res.ok is True
        assert json.loads(empty_res.output) == {"ok": True, "count": 0, "notes": []}

        # Insert unpinned and pinned items in mixed order.
        await reg.execute("scratchpad_add", {"content": "unpinned old", "tags": ["idea"], "pinned": False}, ctx)
        await reg.execute("scratchpad_add", {"content": "pinned old", "title": "First Pin", "tags": ["idea", "core"], "pinned": True}, ctx)
        await reg.execute("scratchpad_add", {"content": "unpinned new 100%_exact", "title": "Literal Check", "tags": ["misc"], "pinned": False}, ctx)
        await reg.execute("scratchpad_add", {"content": "pinned new", "title": "Second Pin", "tags": ["web"], "pinned": True}, ctx)

        # Deterministic ordering: pinned DESC, id DESC.
        all_res = await reg.execute("scratchpad_list", {}, ctx)
        assert all_res.ok is True
        all_notes = json.loads(all_res.output)["notes"]
        assert [n["content"] for n in all_notes] == [
            "pinned new",
            "pinned old",
            "unpinned new 100%_exact",
            "unpinned old",
        ]

        # Tag filter strips leading '#' and is case-insensitive.
        tag_res = await reg.execute("scratchpad_list", {"tag": "#IDEA"}, ctx)
        tag_notes = json.loads(tag_res.output)["notes"]
        assert [n["content"] for n in tag_notes] == ["pinned old", "unpinned old"]

        # pinned_only filter.
        pin_res = await reg.execute("scratchpad_list", {"pinned_only": True}, ctx)
        pin_notes = json.loads(pin_res.output)["notes"]
        assert [n["content"] for n in pin_notes] == ["pinned new", "pinned old"]

        # Query matches title, content, and tags case-insensitively.
        q_title = json.loads((await reg.execute("scratchpad_list", {"query": "first pin"}, ctx)).output)["notes"]
        assert [n["content"] for n in q_title] == ["pinned old"]
        q_tag = json.loads((await reg.execute("scratchpad_list", {"query": "CORE"}, ctx)).output)["notes"]
        assert [n["content"] for n in q_tag] == ["pinned old"]

        # Literal '%' and '_' must NOT act as SQL LIKE wildcards.
        q_pct = json.loads((await reg.execute("scratchpad_list", {"query": "%_"}, ctx)).output)["notes"]
        assert [n["content"] for n in q_pct] == ["unpinned new 100%_exact"]
        q_wild = json.loads((await reg.execute("scratchpad_list", {"query": "%"}, ctx)).output)["notes"]
        assert len(q_wild) == 1
        assert q_wild[0]["content"] == "unpinned new 100%_exact"

        # Limit applies after filtering and is clamped.
        lim_res = json.loads((await reg.execute("scratchpad_list", {"tag": "idea", "limit": 1}, ctx)).output)
        assert lim_res["count"] == 1
        assert lim_res["notes"][0]["content"] == "pinned old"

        clamped_hi = json.loads((await reg.execute("scratchpad_list", {"limit": MAX_LIST_LIMIT + 500}, ctx)).output)
        assert clamped_hi["count"] == 4
        clamped_lo = json.loads((await reg.execute("scratchpad_list", {"limit": -5}, ctx)).output)
        assert clamped_lo["count"] == 1


async def test_scratchpad_delete_and_invalid_ids() -> None:
    with ScratchpadStore(":memory:") as store:
        reg = _make_registry_with_store(store)
        ctx = ToolContext()

        add_res = json.loads(
            (await reg.execute("scratchpad_add", {"content": "ephemeral", "title": "Temp"}, ctx)).output
        )
        note_id = add_res["note"]["id"]

        del_res = await reg.execute("scratchpad_delete", {"id": note_id}, ctx)
        assert del_res.ok is True
        del_payload = json.loads(del_res.output)
        assert del_payload["ok"] is True
        assert del_payload["deleted_id"] == note_id
        assert del_payload["note"]["title"] == "Temp"
        assert store.count_notes() == 0

        # Re-deleting or deleting a missing ID returns ok=False.
        miss_res = await reg.execute("scratchpad_delete", {"id": note_id}, ctx)
        assert miss_res.ok is False

        for bad_id in (0, -5, True, False, "xyz", None, 1.5):
            bad_res = await reg.execute("scratchpad_delete", {"id": bad_id}, ctx)
            assert bad_res.ok is False, f"Expected failure for id={bad_id!r}"


async def test_tool_tiers_schemas_trust_modes_and_worker_scope() -> None:
    with ScratchpadStore(":memory:") as store:
        reg = _make_registry_with_store(store)

        add_spec = reg.get("scratchpad_add")
        list_spec = reg.get("scratchpad_list")
        del_spec = reg.get("scratchpad_delete")
        assert add_spec is not None and list_spec is not None and del_spec is not None

        assert add_spec.tier == ToolTier.SAFE_WRITE
        assert add_spec.mutating is True
        assert add_spec.worker_allowed is False
        assert add_spec.source == "scratchpad"
        assert reg.is_worker_eligible(add_spec) is False

        assert del_spec.tier == ToolTier.SAFE_WRITE
        assert del_spec.mutating is True
        assert del_spec.worker_allowed is False
        assert del_spec.source == "scratchpad"
        assert reg.is_worker_eligible(del_spec) is False

        assert list_spec.tier == ToolTier.READ_ONLY
        assert list_spec.mutating is False
        assert list_spec.worker_allowed is True
        assert list_spec.source == "scratchpad"
        assert reg.is_worker_eligible(list_spec) is True

        # Strict OpenAI schemas.
        for tool in reg.get_openai_tools(scope="chat"):
            params = tool["function"]["parameters"]
            assert params["type"] == "object"
            assert params["additionalProperties"] is False
            assert params["required"] == sorted(params["properties"].keys())

        # Effective policy tiers across trust modes.
        assert reg.resolve_effective_tier("scratchpad_add", {}, trust_mode="full_auto") == ToolTier.SAFE_WRITE
        assert reg.resolve_effective_tier("scratchpad_delete", {}, trust_mode="full_auto") == ToolTier.SAFE_WRITE
        assert reg.resolve_effective_tier("scratchpad_list", {}, trust_mode="full_auto") == ToolTier.READ_ONLY

        assert reg.resolve_effective_tier("scratchpad_add", {}, trust_mode="supervised") == ToolTier.APPROVAL_REQUIRED
        assert reg.resolve_effective_tier("scratchpad_delete", {}, trust_mode="supervised") == ToolTier.APPROVAL_REQUIRED
        assert reg.resolve_effective_tier("scratchpad_list", {}, trust_mode="supervised") == ToolTier.READ_ONLY

        assert reg.resolve_effective_tier("scratchpad_add", {}, trust_mode="plan") == ToolTier.APPROVAL_REQUIRED
        assert reg.resolve_effective_tier("scratchpad_delete", {}, trust_mode="plan") == ToolTier.APPROVAL_REQUIRED
        assert reg.resolve_effective_tier("scratchpad_list", {}, trust_mode="plan") == ToolTier.READ_ONLY

        # Worker scope permits only scratchpad_list.
        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"scratchpad_list"}

        ctx = ToolContext()
        w_list = await reg.execute("scratchpad_list", {}, ctx, scope="worker")
        assert w_list.ok is True
        w_add = await reg.execute("scratchpad_add", {"content": "blocked"}, ctx, scope="worker")
        assert w_add.ok is False and w_add.denied is True
        w_del = await reg.execute("scratchpad_delete", {"id": 1}, ctx, scope="worker")
        assert w_del.ok is False and w_del.denied is True


def test_get_scratchpad_store_resolution_priority(tmp_path: Path) -> None:
    state_store = ScratchpadStore(":memory:")
    cfg_db = tmp_path / "cfg_scratchpad.db"
    mem_db = tmp_path / "mem_dir" / "memory.db"
    mem_db.parent.mkdir(parents=True, exist_ok=True)

    try:
        # 1. ctx.state.scratchpad_store wins over everything else.
        ctx_state = ToolContext(
            state=SimpleNamespace(scratchpad_store=state_store),
            config={"scratchpad_db_path": str(cfg_db)},
            memory=SimpleNamespace(db_path=str(mem_db)),
        )
        assert get_scratchpad_store(ctx_state) is state_store
        assert not cfg_db.exists()

        # 2. ctx.config["scratchpad_db_path"] wins over memory.db_path.
        ctx_cfg = ToolContext(
            state=SimpleNamespace(),
            config={"scratchpad_db_path": str(cfg_db)},
            memory=SimpleNamespace(db_path=str(mem_db)),
        )
        resolved_cfg = get_scratchpad_store(ctx_cfg)
        assert Path(resolved_cfg.db_path) == cfg_db
        assert cfg_db.exists()
        assert ctx_cfg.state.scratchpad_store is resolved_cfg

        # 3. File-backed memory.db_path places scratchpad.db beside it.
        ctx_mem_file = ToolContext(
            state=SimpleNamespace(),
            memory=SimpleNamespace(db_path=str(mem_db)),
        )
        resolved_mem_file = get_scratchpad_store(ctx_mem_file)
        expected_beside = mem_db.resolve().parent / "scratchpad.db"
        assert Path(resolved_mem_file.db_path) == expected_beside
        assert expected_beside.exists()

        # 4. :memory: memory.db_path stays strictly in memory and reuses store.
        fake_mem = SimpleNamespace(db_path=":memory:")
        ctx_mem_ram = ToolContext(memory=fake_mem)
        ram_1 = get_scratchpad_store(ctx_mem_ram)
        ram_2 = get_scratchpad_store(ctx_mem_ram)
        assert ram_1 is ram_2
        assert ram_1.db_path == ":memory:"
        ram_1.close()
    finally:
        state_store.close()


def test_prompt_and_main_wiring_non_regression() -> None:
    assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")
    main_src = Path("main.py").read_text(encoding="utf-8")
    assert "from core.tools.scratchpad_tools import register_scratchpad_tools" in main_src
    assert "register_scratchpad_tools(tool_registry)" in main_src
