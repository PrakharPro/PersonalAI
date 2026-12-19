from __future__ import annotations

import asyncio
import ast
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
from core.tools.snippet_tools import (
    DEFAULT_SNIPPET_DB_FILENAME,
    MAX_CODE_CHARS,
    MAX_DESCRIPTION_CHARS,
    MAX_TAGS_PER_SNIPPET,
    SnippetStore,
    register_snippet_tools,
)


_FIXED_NOW = datetime(2026, 6, 15, 18, 30, 0, tzinfo=timezone.utc)


def _fixed_clock() -> datetime:
    return _FIXED_NOW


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


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit_nowait(self, event: Event) -> None:
        self.events.append(event)


class _BrokenBus:
    def emit_nowait(self, event: Event) -> None:
        raise RuntimeError("bus unavailable")


def _make_registry(store: SnippetStore | None = None, db_path: str | Path | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    register_snippet_tools(reg, store=store, db_path=db_path)
    return reg


def _parse_output(res: Any) -> dict[str, Any]:
    return json.loads(res.output)


# ---------------------------------------------------------------------------
# 1. Registration Metadata & OpenAI Strict Schemas
# ---------------------------------------------------------------------------


def test_registration_metadata_and_openai_schemas() -> None:
    store = SnippetStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        specs = {s.name: s for s in reg.list_specs(include_blocked=True)}
        expected = {"snippet_save", "snippet_get", "snippet_list", "snippet_search", "snippet_delete"}
        assert expected.issubset(specs.keys())

        for name in ("snippet_save", "snippet_delete"):
            sp = specs[name]
            assert sp.tier == ToolTier.SAFE_WRITE
            assert sp.mutating is True
            assert sp.worker_allowed is False
            assert sp.source == "snippet"

        for name in ("snippet_get", "snippet_list", "snippet_search"):
            sp = specs[name]
            assert sp.tier == ToolTier.READ_ONLY
            assert sp.mutating is False
            assert sp.worker_allowed is True
            assert sp.source == "snippet"

        for name in expected:
            schema = specs[name].to_openai_tool()["function"]["parameters"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
            assert schema["required"] == sorted(schema["properties"].keys())

        chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
        assert chat_names == expected

        worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
        assert worker_names == {"snippet_get", "snippet_list", "snippet_search"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Trust Modes & Worker Scope Enforcement
# ---------------------------------------------------------------------------


def test_trust_modes_and_worker_scope_enforcement() -> None:
    async def _run() -> None:
        store = SnippetStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)

            ctx_auto = ToolContext(trust_mode="full_auto")
            r_save = await reg.execute(
                "snippet_save",
                {"title": "Hello", "language": "python", "code": "print('hi')"},
                ctx_auto,
            )
            assert r_save.ok is True
            sid = _parse_output(r_save)["snippet"]["id"]

            for tool_name, payload in (
                ("snippet_get", {"id": sid}),
                ("snippet_list", {}),
                ("snippet_search", {"query": "print"}),
            ):
                r_ro = await reg.execute(tool_name, payload, ctx_auto)
                assert r_ro.ok is True

            # supervised & plan allow read-only, gate mutations as APPROVAL_REQUIRED
            for mode in ("supervised", "plan"):
                ctx_mode = ToolContext(trust_mode=mode)
                for tool_name, payload in (
                    ("snippet_get", {"id": sid}),
                    ("snippet_list", {}),
                    ("snippet_search", {"query": "print"}),
                ):
                    r_ro = await reg.execute(tool_name, payload, ctx_mode)
                    assert r_ro.ok is True

                r_save_denied = await reg.execute(
                    "snippet_save",
                    {"title": "Blocked", "language": "py", "code": "x = 1"},
                    ctx_mode,
                )
                assert r_save_denied.ok is False
                assert r_save_denied.denied is True
                assert r_save_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_del_denied = await reg.execute("snippet_delete", {"id": sid}, ctx_mode)
                assert r_del_denied.ok is False
                assert r_del_denied.denied is True
                assert r_del_denied.tier == ToolTier.APPROVAL_REQUIRED

                r_save_ok = await reg.execute(
                    "snippet_save",
                    {"title": f"Approved {mode}", "language": "py", "code": "x = 2"},
                    ctx_mode,
                    approved=True,
                )
                assert r_save_ok.ok is True

            # worker scope allows read-only tools only
            ctx_worker = ToolContext(trust_mode="full_auto")
            for tool_name, payload in (
                ("snippet_get", {"id": sid}),
                ("snippet_list", {}),
                ("snippet_search", {"query": "print"}),
            ):
                rw_ok = await reg.execute(tool_name, payload, ctx_worker, scope="worker")
                assert rw_ok.ok is True

            rw_save = await reg.execute(
                "snippet_save",
                {"title": "Worker Blocked", "language": "py", "code": "pass"},
                ctx_worker,
                scope="worker",
            )
            assert rw_save.ok is False
            assert rw_save.denied is True

            rw_del = await reg.execute("snippet_delete", {"id": sid}, ctx_worker, scope="worker")
            assert rw_del.ok is False
            assert rw_del.denied is True

            # full_auto delete works
            r_del = await reg.execute("snippet_delete", {"id": sid}, ctx_auto)
            assert r_del.ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. CRUD, Upsert-by-Title & EventBus Announcements
# ---------------------------------------------------------------------------


def test_crud_upsert_by_title_and_events(tmp_path: Path) -> None:
    db_file = tmp_path / "crud.db"
    clock = _TickingClock(
        [
            datetime(2026, 6, 10, 8, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 11, 9, 30, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 12, 11, 0, 0, tzinfo=timezone.utc),
        ]
    )

    async def _run() -> None:
        store = SnippetStore(db_file, now_fn=clock)
        try:
            reg = _make_registry(store=store)
            bus = _FakeBus()
            ctx = ToolContext(bus=bus)

            # Create
            r1 = await reg.execute(
                "snippet_save",
                {
                    "title": "Quick Sort",
                    "language": "Python",
                    "code": "def qsort(xs):\n\treturn xs",
                    "tags": ["Algorithms", "OldTag"],
                    "description": "Initial version",
                },
                ctx,
            )
            assert r1.ok is True
            d1 = _parse_output(r1)
            assert d1["action"] == "created"
            assert d1["updated"] is False
            s1 = d1["snippet"]
            assert s1["language"] == "python"
            assert s1["tags"] == ["algorithms", "oldtag"]
            assert s1["created_at"] == "2026-06-10T08:00:00Z"
            assert s1["updated_at"] == "2026-06-10T08:00:00Z"

            # Fetch by id
            r_get = await reg.execute("snippet_get", {"id": s1["id"]}, ctx)
            assert r_get.ok is True
            assert _parse_output(r_get)["snippet"] == s1

            # Update existing title case-insensitively
            r2 = await reg.execute(
                "snippet_save",
                {
                    "title": "quick sort",
                    "language": "TypeScript",
                    "code": "export const qsort = (xs: number[]) => xs;",
                    "tags": ["#algorithms", "ts"],
                    "description": "Ported to TS",
                },
                ctx,
            )
            assert r2.ok is True
            d2 = _parse_output(r2)
            assert d2["action"] == "updated"
            assert d2["updated"] is True
            s2 = d2["snippet"]
            assert s2["id"] == s1["id"]
            assert s2["created_at"] == "2026-06-10T08:00:00Z"
            assert s2["updated_at"] == "2026-06-11T09:30:00Z"
            assert s2["title"] == "quick sort"
            assert s2["language"] == "typescript"
            assert s2["tags"] == ["algorithms", "ts"]
            assert s2["description"] == "Ported to TS"

            # Old tag was replaced in snippet_tags index table
            r_old_tag = await reg.execute("snippet_list", {"tag": "oldtag"}, ctx)
            assert _parse_output(r_old_tag)["count"] == 0
            r_new_tag = await reg.execute("snippet_list", {"tag": "ts"}, ctx)
            assert [it["id"] for it in _parse_output(r_new_tag)["snippets"]] == [s1["id"]]

            # Delete
            r_del = await reg.execute("snippet_delete", {"id": s1["id"]}, ctx)
            assert r_del.ok is True
            assert _parse_output(r_del)["deleted_id"] == s1["id"]

            # Verify cascade cleanup in snippet_tags
            conn = sqlite3.connect(str(db_file))
            try:
                tag_count = conn.execute("SELECT COUNT(*) FROM snippet_tags").fetchone()[0]
            finally:
                conn.close()
            assert tag_count == 0

            # Get and second delete fail cleanly
            assert (await reg.execute("snippet_get", {"id": s1["id"]}, ctx)).ok is False
            assert (await reg.execute("snippet_delete", {"id": s1["id"]}, ctx)).ok is False

            # Re-saving same title creates a new snippet
            r3 = await reg.execute(
                "snippet_save",
                {"title": "Quick Sort", "language": "rust", "code": "fn qsort() {}"},
                ctx,
            )
            assert r3.ok is True
            d3 = _parse_output(r3)
            assert d3["action"] == "created"
            assert d3["updated"] is False
            assert d3["snippet"]["id"] != s1["id"]

            # Check EventBus announcements (no raw code in payload)
            assert [(e.topic, e.source, e.payload["action"]) for e in bus.events] == [
                ("snippet.saved", "snippet", "created"),
                ("snippet.saved", "snippet", "updated"),
                ("snippet.deleted", "snippet", "deleted"),
                ("snippet.saved", "snippet", "created"),
            ]
            for ev in bus.events:
                assert "code" not in ev.payload
                assert {"action", "id", "title", "language", "tags"} == set(ev.payload.keys())

            # Failing bus must not break tool execution
            ctx_broken = ToolContext(bus=_BrokenBus())
            r_ok = await reg.execute(
                "snippet_save",
                {"title": "Resilient", "language": "go", "code": "package main"},
                ctx_broken,
            )
            assert r_ok.ok is True
            r_del_ok = await reg.execute(
                "snippet_delete",
                {"id": _parse_output(r_ok)["snippet"]["id"]},
                ctx_broken,
            )
            assert r_del_ok.ok is True
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Filtering & Literal Substring Search
# ---------------------------------------------------------------------------


def test_list_filters_and_literal_search() -> None:
    clock = _TickingClock(
        [
            datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 2, 10, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 3, 10, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 6, 4, 10, 0, 0, tzinfo=timezone.utc),
        ]
    )

    async def _run() -> None:
        store = SnippetStore(":memory:", now_fn=clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            entries = [
                {
                    "title": "Async Retry",
                    "language": "python",
                    "code": "async def retry(): pass",
                    "tags": ["python", "async"],
                    "description": "Backoff helper",
                },
                {
                    "title": "Format 100% Done",
                    "language": "python",
                    "code": "path = r'C:\\Users\\dev'\npat = r'\\d+'",
                    "tags": ["py", "strings"],
                    "description": "Escaped windows path",
                },
                {
                    "title": "Snake Query",
                    "language": "sql",
                    "code": "SELECT foo_bar FROM items WHERE note = 'only_tag_check';",
                    "tags": ["db", "tagonly"],
                    "description": "Uses literal underscore",
                },
                {
                    "title": "False Wildcard",
                    "language": "sql",
                    "code": "SELECT fooxbar FROM items;",
                    "tags": ["db", "async"],
                    "description": "Format 1000 Done",
                },
            ]
            ids: list[int] = []
            for e in entries:
                r = await reg.execute("snippet_save", e, ctx)
                assert r.ok is True
                ids.append(_parse_output(r)["snippet"]["id"])

            # Ordering: updated_at DESC, id DESC
            all_res = await reg.execute("snippet_list", {}, ctx)
            assert [it["id"] for it in _parse_output(all_res)["snippets"]] == [ids[3], ids[2], ids[1], ids[0]]

            # Exact case-insensitive language filter
            lang_res = await reg.execute("snippet_list", {"language": "SQL"}, ctx)
            assert [it["id"] for it in _parse_output(lang_res)["snippets"]] == [ids[3], ids[2]]

            # Exact case-insensitive tag filter ("py" must NOT match "python"; "#Async" matches "async")
            py_res = await reg.execute("snippet_list", {"tag": "PY"}, ctx)
            assert [it["id"] for it in _parse_output(py_res)["snippets"]] == [ids[1]]

            async_res = await reg.execute("snippet_list", {"tag": "#Async"}, ctx)
            assert [it["id"] for it in _parse_output(async_res)["snippets"]] == [ids[3], ids[0]]

            # Combined language + tag
            combo_res = await reg.execute("snippet_list", {"language": "python", "tag": "async"}, ctx)
            assert [it["id"] for it in _parse_output(combo_res)["snippets"]] == [ids[0]]

            # Limit enforcement
            lim_res = await reg.execute("snippet_list", {"limit": 2}, ctx)
            assert len(_parse_output(lim_res)["snippets"]) == 2

            # Search across title, code, and description
            s_title = await reg.execute("snippet_search", {"query": "retry"}, ctx)
            assert [it["id"] for it in _parse_output(s_title)["snippets"]] == [ids[0]]

            s_code = await reg.execute("snippet_search", {"query": "ASYNC DEF"}, ctx)
            assert [it["id"] for it in _parse_output(s_code)["snippets"]] == [ids[0]]

            s_desc = await reg.execute("snippet_search", {"query": "backoff"}, ctx)
            assert [it["id"] for it in _parse_output(s_desc)["snippets"]] == [ids[0]]

            # Literal LIKE metacharacters (%, _, \)
            s_pct = await reg.execute("snippet_search", {"query": "100%"}, ctx)
            assert [it["id"] for it in _parse_output(s_pct)["snippets"]] == [ids[1]]

            s_us = await reg.execute("snippet_search", {"query": "foo_bar"}, ctx)
            assert [it["id"] for it in _parse_output(s_us)["snippets"]] == [ids[2]]

            s_bs = await reg.execute("snippet_search", {"query": r"C:\Users\dev"}, ctx)
            assert [it["id"] for it in _parse_output(s_bs)["snippets"]] == [ids[1]]

            s_re = await reg.execute("snippet_search", {"query": r"\d+"}, ctx)
            assert [it["id"] for it in _parse_output(s_re)["snippets"]] == [ids[1]]

            # Tags-only string must NOT match search (title, code, description only)
            s_tag_only = await reg.execute("snippet_search", {"query": "tagonly"}, ctx)
            assert _parse_output(s_tag_only)["count"] == 0

            # Search combined with language / tag / limit
            s_filtered = await reg.execute(
                "snippet_search",
                {"query": "select", "language": "sql", "tag": "async"},
                ctx,
            )
            assert [it["id"] for it in _parse_output(s_filtered)["snippets"]] == [ids[3]]

            s_lim = await reg.execute("snippet_search", {"query": "select", "limit": 1}, ctx)
            assert [it["id"] for it in _parse_output(s_lim)["snippets"]] == [ids[3]]
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Validation Edge Cases
# ---------------------------------------------------------------------------


def test_validation_caps_and_normalization() -> None:
    async def _run() -> None:
        store = SnippetStore(":memory:", now_fn=_fixed_clock)
        try:
            reg = _make_registry(store=store)
            ctx = ToolContext()

            # Code length cap boundary: exact MAX_CODE_CHARS succeeds, +1 fails
            ok_max = await reg.execute(
                "snippet_save",
                {"title": "MaxCode", "language": "txt", "code": "a" * MAX_CODE_CHARS},
                ctx,
            )
            assert ok_max.ok is True

            over_max = await reg.execute(
                "snippet_save",
                {"title": "TooLong", "language": "txt", "code": "a" * (MAX_CODE_CHARS + 1)},
                ctx,
            )
            assert over_max.ok is False

            # Whitespace preservation in code + CRLF normalization + control char removal
            raw_code = "  def f():\r\n\t\treturn 'x'\x00\x07\r\n"
            r_norm = await reg.execute(
                "snippet_save",
                {
                    "title": "  Spaced\tTitle\n",
                    "language": "  Python  ",
                    "code": raw_code,
                    "tags": [
                        "  #Tag1 ",
                        "tag1",
                        "   ",
                        "\x07",
                        "Multi\nWord",
                        *[f"t{i}" for i in range(20)],
                    ],
                    "description": "Line 1\r\nLine 2 " + ("d" * MAX_DESCRIPTION_CHARS),
                },
                ctx,
            )
            assert r_norm.ok is True
            sn = _parse_output(r_norm)["snippet"]
            assert sn["title"] == "Spaced Title"
            assert sn["language"] == "python"
            assert sn["code"] == "  def f():\n\t\treturn 'x'\n"
            assert sn["tags"][0] == "tag1"
            assert sn["tags"][1] == "multi word"
            assert len(sn["tags"]) == MAX_TAGS_PER_SNIPPET
            assert len(sn["description"]) <= MAX_DESCRIPTION_CHARS
            assert sn["description"].startswith("Line 1\nLine 2 ")

            # Invalid save inputs
            bad_saves: list[dict[str, Any]] = [
                {"title": "", "language": "py", "code": "x=1"},
                {"title": "   \t ", "language": "py", "code": "x=1"},
                {"title": 123, "language": "py", "code": "x=1"},
                {"title": "ok", "language": "", "code": "x=1"},
                {"title": "ok", "language": "   ", "code": "x=1"},
                {"title": "ok", "language": None, "code": "x=1"},
                {"title": "ok", "language": "py", "code": ""},
                {"title": "ok", "language": "py", "code": "  \n\t  "},
                {"title": "ok", "language": "py", "code": 99},
                {"title": "ok", "language": "py", "code": "x=1", "description": 42},
                {"title": "ok", "language": "py", "code": "x=1", "tags": "py"},
                {"title": "ok", "language": "py", "code": "x=1", "tags": {"a": 1}},
                {"title": "ok", "language": "py", "code": "x=1", "tags": ["ok", 42]},
            ]
            for payload in bad_saves:
                res = await reg.execute("snippet_save", payload, ctx)
                assert res.ok is False, f"Expected failure for {payload!r}"

            # Invalid search query
            for bad_q in ("", "   \n", None, 123):
                assert (await reg.execute("snippet_search", {"query": bad_q}, ctx)).ok is False

            # Invalid IDs for get and delete
            for bad_id in (9999, 0, -1, True, False, 1.5, "xyz", None):
                assert (await reg.execute("snippet_get", {"id": bad_id}, ctx)).ok is False
                assert (await reg.execute("snippet_delete", {"id": bad_id}, ctx)).ok is False

            # Invalid limits for list and search
            for bad_limit in (True, False, 0, -5, "abc", 2.5):
                assert (await reg.execute("snippet_list", {"limit": bad_limit}, ctx)).ok is False
                assert (
                    await reg.execute("snippet_search", {"query": "def", "limit": bad_limit}, ctx)
                ).ok is False
        finally:
            store.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Persistence Across Reopen & Context Store Resolution
# ---------------------------------------------------------------------------


def test_file_backed_persistence_across_reopen(tmp_path: Path) -> None:
    db_file = tmp_path / "snippets.db"

    async def _run() -> None:
        store1 = SnippetStore(db_file, now_fn=_fixed_clock)
        try:
            reg1 = _make_registry(store=store1)
            r1 = await reg1.execute(
                "snippet_save",
                {
                    "title": "Binary Search",
                    "language": "python",
                    "code": "import bisect",
                    "tags": ["Algo", "Search"],
                    "description": "Stdlib helper",
                },
                ToolContext(),
            )
            assert r1.ok is True
            sid1 = _parse_output(r1)["snippet"]["id"]

            r_tmp = await reg1.execute(
                "snippet_save",
                {"title": "Temp", "language": "bash", "code": "echo hi"},
                ToolContext(),
            )
            sid_tmp = _parse_output(r_tmp)["snippet"]["id"]
            assert (await reg1.execute("snippet_delete", {"id": sid_tmp}, ToolContext())).ok is True
        finally:
            store1.close()

        assert db_file.exists()

        store2 = SnippetStore(db_file, now_fn=_fixed_clock)
        try:
            reg2 = _make_registry(store=store2)
            r_list = await reg2.execute("snippet_list", {"tag": "algo"}, ToolContext())
            data = _parse_output(r_list)
            assert data["count"] == 1
            entry = data["snippets"][0]
            assert entry["id"] == sid1
            assert entry["title"] == "Binary Search"
            assert entry["tags"] == ["algo", "search"]

            assert (await reg2.execute("snippet_get", {"id": sid_tmp}, ToolContext())).ok is False
        finally:
            store2.close()

    asyncio.run(_run())


def test_context_store_resolution(tmp_path: Path) -> None:
    async def _run() -> None:
        reg = _make_registry()

        # ctx.state.snippet_store
        state_store = SnippetStore(":memory:", now_fn=_fixed_clock)
        try:
            ctx_state = ToolContext(state=SimpleNamespace(snippet_store=state_store))
            r1 = await reg.execute(
                "snippet_save",
                {"title": "StateSnip", "language": "py", "code": "pass"},
                ctx_state,
            )
            assert r1.ok is True
            assert len(state_store.list_snippets()) == 1
        finally:
            state_store.close()

        # ctx.global_config["snippet"]["db_path"]
        cfg_db = tmp_path / "custom" / "my_snippets.db"
        ctx_cfg = ToolContext(global_config={"snippet": {"db_path": str(cfg_db)}})
        r2 = await reg.execute(
            "snippet_save",
            {"title": "CfgSnip", "language": "py", "code": "pass"},
            ctx_cfg,
        )
        assert r2.ok is True
        assert cfg_db.exists()
        assert _parse_output(await reg.execute("snippet_list", {}, ctx_cfg))["count"] == 1

        # Sibling snippets.db next to ctx.memory.db_path
        mem_dir = tmp_path / "mem_dir"
        mem_dir.mkdir(parents=True, exist_ok=True)
        ctx_mem = ToolContext(memory=SimpleNamespace(db_path=mem_dir / "memory.db"))
        r3 = await reg.execute(
            "snippet_save",
            {"title": "MemSibling", "language": "py", "code": "pass"},
            ctx_mem,
        )
        assert r3.ok is True
        assert (mem_dir / DEFAULT_SNIPPET_DB_FILENAME).exists()
        assert _parse_output(await reg.execute("snippet_list", {}, ctx_mem))["count"] == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Non-Regression: Manifest, STATIC_SYSTEM_PROMPT & main.py Wiring
# ---------------------------------------------------------------------------


def test_manifest_prompt_invariance_and_main_wiring() -> None:
    prompt_before = STATIC_SYSTEM_PROMPT
    store = SnippetStore(":memory:", now_fn=_fixed_clock)
    try:
        reg = _make_registry(store=store)
        manifest = build_static_capability_manifest(reg, {"memory": {"enabled": True}}, {})
        assert "snippet" in manifest
        assert STATIC_SYSTEM_PROMPT == prompt_before
        assert STATIC_SYSTEM_PROMPT.startswith("You are Kiri, ")
    finally:
        store.close()

    main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(main_src)
    assert tree is not None
    assert "DEFAULT_SNIPPET_DB_FILENAME" in main_src
    assert "SnippetStore" in main_src
    assert "register_snippet_tools" in main_src
    assert "snippet_store.close" in main_src
