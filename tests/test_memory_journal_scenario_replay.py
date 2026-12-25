from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from core.bus import EventBus
from core.indexer import KnowledgeIndexer
from core.memory import MemoryStore
from core.state import CompanionState
from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
MEMORY_VIEW_TSX = REPO_ROOT / "web" / "src" / "views" / "MemoryJournalView.tsx"
HELPERS_START = "// --- PURE REPLAY HELPERS START ---"
HELPERS_END = "// --- PURE REPLAY HELPERS END ---"


def _make_app(
    mem: MemoryStore | None,
    *,
    indexer: KnowledgeIndexer | None = None,
    tmp_path: Path,
) -> TestClient:
    fake_dist = tmp_path / "dist"
    fake_dist.mkdir(exist_ok=True)
    (fake_dist / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    app = build_workbench_app(
        WorkbenchContext(
            bus=EventBus(),
            state=CompanionState(),
            memory=mem,
            config={},
            indexer=indexer,
            web_dist_dir=fake_dist,
            repo_root=tmp_path,
        )
    )
    return TestClient(app)


def _extract_pure_replay_helpers_ts() -> str:
    src = MEMORY_VIEW_TSX.read_text(encoding="utf-8")
    start_idx = src.index(HELPERS_START)
    end_idx = src.index(HELPERS_END)
    assert start_idx < end_idx
    return src[start_idx + len(HELPERS_START) : end_idx].strip()


def test_memory_replay_assembles_turns_chunks_tools_reasoning_and_related(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "replay.db")
    mem.initialize()
    idx = KnowledgeIndexer(db_path=tmp_path / "knowledge_index.db")

    code_file = tmp_path / "sqlite_wal_config.py"
    code_file.write_text(
        "def configure_sqlite_wal(conn):\n"
        "    \"\"\"Enable WAL mode for Kiri memory database concurrency.\"\"\"\n"
        "    conn.execute('PRAGMA journal_mode=WAL')\n"
        "    return True\n",
        encoding="utf-8",
    )
    idx.index_file(code_file, kind="workspace", root_path=tmp_path)

    base_dt = datetime(2026, 12, 20, 14, 30, 0, tzinfo=timezone.utc)
    base_ts = base_dt.timestamp()
    date_key = "2026-12-20"

    rec = mem.add_memory(
        category="decisions",
        content="Use SQLite WAL mode for Kiri memory database concurrency",
        provenance="user_explicit",
        importance=8,
        now=base_ts,
    )
    sibling = mem.add_memory(
        category="facts",
        content="Keep workbench REST API stateless and event-driven",
        provenance="user_explicit",
        importance=6,
        now=base_ts + 600,
    )
    other_day = mem.add_memory(
        category="facts",
        content="Unrelated note from another day",
        provenance="user_explicit",
        importance=4,
        now=base_ts - 3 * 86400,
    )

    th = mem.create_thread(title="SQLite Concurrency Session", workspace_path=str(tmp_path))
    tid = th["id"]
    mem.append_thread_message(
        tid,
        role="user",
        content="Should we enable WAL mode on the Kiri memory database?",
        created_at="2026-12-20T14:25:00Z",
    )
    rag_preview = json.dumps(
        {
            "query": "sqlite wal mode",
            "results": [
                {
                    "file_path": "core/memory.py",
                    "symbol": "MemoryStore.initialize",
                    "start_line": 120,
                    "end_line": 140,
                    "content": "conn.execute('PRAGMA journal_mode=WAL')",
                    "score": 0.91,
                }
            ],
        }
    )
    mem.append_thread_message(
        tid,
        role="assistant",
        content="Yes, enabling WAL mode allows concurrent reads while writing memories.",
        subvocal="Verify WAL pragma and save this architecture decision.",
        provider="openai",
        model="gpt-test",
        tool_traces=[
            {
                "trace_id": "tr-rag-1",
                "tool_name": "knowledge_search",
                "status": "ok",
                "args_preview": '{"query":"sqlite wal mode"}',
                "summary": "Found WAL pragma in core/memory.py",
                "output_preview": rag_preview,
                "duration_ms": 42,
            },
            {
                "trace_id": "tr-mem-1",
                "tool_name": "memory_add",
                "status": "ok",
                "args_preview": '{"category":"decisions","content":"Use SQLite WAL mode"}',
                "summary": f"Added decisions memory #{rec.id}",
                "output_preview": json.dumps({"ok": True, "id": rec.id}),
                "duration_ms": 18,
            },
        ],
        created_at="2026-12-20T14:30:05Z",
    )
    mem.append_thread_message(
        tid,
        role="user",
        content="Great, let's lock that in.",
        created_at="2026-12-20T14:32:00Z",
    )

    mem.log_activity(
        "memory_add",
        f"Saved decision #{rec.id} for SQLite WAL mode",
        target_ids=[rec.id],
        trigger_source="user_chat",
        now=base_ts + 5,
    )
    mem.upsert_episodic_diary(
        diary_date=date_key,
        entry_text="Decided to enable SQLite WAL mode for concurrent reads and writes.",
        now=base_ts + 120,
    )

    client = _make_app(mem, indexer=idx, tmp_path=tmp_path)
    resp = client.get(f"/api/memory/replay/{rec.id}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["memory"]["id"] == rec.id
    assert data["memory"]["date_key"] == date_key
    assert data["thread"]["id"] == tid

    turns = data["turns"]
    assert len(turns) == 3
    assert [t["role"] for t in turns] == ["user", "assistant", "user"]
    assert sum(1 for t in turns if t["is_anchor"]) == 1
    assert turns[1]["is_anchor"] is True

    chunk_sources = {c["source"] for c in data["retrieved_chunks"]}
    assert "turn_trace" in chunk_sources
    assert "knowledge_indexer" in chunk_sources

    tool_names = [tc["tool_name"] for tc in data["tool_calls"]]
    assert "knowledge_search" in tool_names
    assert "memory_add" in tool_names

    trace = data["reasoning_trace"]
    assert [s["step"] for s in trace] == list(range(1, len(trace) + 1))
    trace_kinds = {s["kind"] for s in trace}
    for expected_kind in (
        "provenance",
        "subvocal",
        "tool_reasoning",
        "memory_event",
        "diary_context",
        "rag_retrieval",
    ):
        assert expected_kind in trace_kinds, f"Missing {expected_kind} in {trace_kinds}"

    related_ids = [r["id"] for r in data["related_memories"]]
    assert sibling.id in related_ids
    assert rec.id not in related_ids
    assert other_day.id not in related_ids

    stats = data["stats"]
    assert stats["turn_count"] == len(turns)
    assert stats["chunk_count"] == len(data["retrieved_chunks"])
    assert stats["tool_call_count"] == len(data["tool_calls"])
    assert stats["reasoning_step_count"] == len(trace)

    idx.close()
    mem.close()


def test_memory_replay_prioritizes_metadata_thread_id(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "meta.db")
    mem.initialize()
    base_ts = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc).timestamp()

    th_a = mem.create_thread(title="Thread Alpha")
    th_b = mem.create_thread(title="Thread Beta")
    mem.append_thread_message(th_a["id"], role="user", content="Alpha discussion", created_at="2026-12-21T10:00:00Z")
    mem.append_thread_message(th_b["id"], role="user", content="Beta discussion", created_at="2026-12-21T10:00:00Z")

    rec = mem.add_memory(
        category="facts",
        content="Note tied specifically to beta thread",
        provenance="user_explicit",
        importance=6,
        metadata={"thread_id": th_b["id"]},
        now=base_ts,
    )

    client = _make_app(mem, tmp_path=tmp_path)
    resp = client.get(f"/api/memory/replay/{rec.id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["thread"]["id"] == th_b["id"]
    assert data["turns"][0]["content"] == "Beta discussion"
    mem.close()


def test_memory_replay_degrades_gracefully_without_turns_or_indexer(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "empty_ctx.db")
    mem.initialize()
    rec = mem.add_memory(
        category="preferences",
        content="Prefer concise code reviews",
        provenance="user_explicit",
        importance=7,
    )

    client = _make_app(mem, indexer=None, tmp_path=tmp_path)
    resp = client.get(f"/api/memory/replay/{rec.id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["turns"] == []
    assert data["retrieved_chunks"] == []
    assert data["tool_calls"] == []
    assert any(s["kind"] == "provenance" for s in data["reasoning_trace"])
    assert not (tmp_path / "knowledge_index.db").exists()
    mem.close()


def test_memory_replay_validation_and_error_codes(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "val.db")
    mem.initialize()
    client = _make_app(mem, tmp_path=tmp_path)

    assert client.get("/api/memory/replay/notanint").status_code == 400
    assert client.get("/api/memory/replay/0").status_code == 400
    assert client.get("/api/memory/replay/-3").status_code == 400
    assert client.get("/api/memory/replay/1?window_minutes=abc").status_code == 400
    assert client.get("/api/memory/replay/99999").status_code == 404
    mem.close()

    client_no_mem = _make_app(None, tmp_path=tmp_path)
    assert client_no_mem.get("/api/memory/replay/1").status_code == 503


def test_existing_memory_routes_remain_functional(tmp_path: Path) -> None:
    mem = MemoryStore(tmp_path / "crud.db")
    mem.initialize()
    client = _make_app(mem, tmp_path=tmp_path)

    created = client.post("/api/memory", json={"category": "facts", "content": "Likes dark mode", "importance": 6})
    assert created.status_code == 200
    mid = created.json()["memory"]["id"]

    listed = client.get("/api/memory")
    assert listed.status_code == 200
    assert any(m["id"] == mid for m in listed.json()["memories"])

    patched = client.patch(f"/api/memory/{mid}", json={"content": "Prefers obsidian dark mode", "pinned": True})
    assert patched.status_code == 200
    assert patched.json()["memory"]["content"] == "Prefers obsidian dark mode"

    deleted = client.delete(f"/api/memory/{mid}")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True

    restored = client.post(f"/api/memory/{mid}/restore", json={})
    assert restored.status_code == 200
    assert restored.json()["ok"] is True
    mem.close()


def test_date_filter_and_drawer_state_logic_via_node(tmp_path: Path) -> None:
    helpers_ts = _extract_pure_replay_helpers_ts()
    mod_path = tmp_path / "replay_helpers.ts"
    mod_path.write_text(helpers_ts, encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  toMemoryDateKey,
  collectMemoryDateChips,
  filterMemoriesByDate,
  INITIAL_REPLAY_DRAWER_STATE,
  replayDrawerReducer,
}} from {json.dumps(mod_path.as_uri())};

const secTs = Date.UTC(2026, 11, 25, 12, 0, 0) / 1000;
const msTs = Date.UTC(2026, 11, 24, 9, 30, 0);
const isoTs = "2026-12-10T08:15:00Z";
const oldIsoTs = "2026-11-01T00:00:00Z";

assert.equal(toMemoryDateKey(secTs), "2026-12-25");
assert.equal(toMemoryDateKey(msTs), "2026-12-24");
assert.equal(toMemoryDateKey(isoTs), "2026-12-10");
assert.equal(toMemoryDateKey(undefined), "");

const memories = [
  {{ id: 1, content: "a", created_at: secTs }},
  {{ id: 2, content: "b", created_at: msTs }},
  {{ id: 3, content: "c", created_at: secTs + 3600 }},
  {{ id: 4, content: "d", created_at: isoTs }},
  {{ id: 5, content: "e", created_at: oldIsoTs }},
];

const chips = collectMemoryDateChips(memories);
assert.deepEqual(
  chips.map((c) => [c.key, c.count]),
  [
    ["2026-12-25", 2],
    ["2026-12-24", 1],
    ["2026-12-10", 1],
    ["2026-11-01", 1],
  ]
);
assert.equal(chips[0].label, "Dec 25");

const nowMs = Date.UTC(2026, 11, 25, 20, 0, 0);
assert.equal(filterMemoriesByDate(memories, "all", nowMs).length, 5);
assert.deepEqual(filterMemoriesByDate(memories, "today", nowMs).map((m) => m.id), [1, 3]);
assert.deepEqual(filterMemoriesByDate(memories, "7d", nowMs).map((m) => m.id), [1, 2, 3]);
assert.deepEqual(filterMemoriesByDate(memories, "30d", nowMs).map((m) => m.id), [1, 2, 3, 4]);
assert.deepEqual(filterMemoriesByDate(memories, "2026-12-24", nowMs).map((m) => m.id), [2]);

const s1 = replayDrawerReducer(INITIAL_REPLAY_DRAWER_STATE, {{
  type: "OPEN",
  memory: {{ id: 1, content: "a" }},
}});
assert.equal(s1.open, true);
assert.equal(s1.loading, true);
assert.equal(s1.activeTab, "conversation");

const s2 = replayDrawerReducer(s1, {{
  type: "LOAD_SUCCESS",
  data: {{
    memory: {{ id: 1, content: "a", date_key: "2026-12-25" }},
    thread: null,
    turns: [],
    retrieved_chunks: [],
    tool_calls: [],
    reasoning_trace: [],
    related_memories: [],
    stats: {{ turn_count: 0, chunk_count: 0, tool_call_count: 0, reasoning_step_count: 0 }},
  }},
}});
assert.equal(s2.loading, false);
assert.equal(s2.error, null);
assert.equal(s2.memory?.date_key, "2026-12-25");

const s3 = replayDrawerReducer(s2, {{ type: "SET_TAB", tab: "tools" }});
assert.equal(s3.activeTab, "tools");

const s4 = replayDrawerReducer(s3, {{ type: "CLOSE" }});
assert.equal(s4.open, false);
assert.equal(s4.memory, null);

const e1 = replayDrawerReducer(s1, {{ type: "LOAD_ERROR", error: "HTTP 500" }});
assert.equal(e1.loading, false);
assert.equal(e1.error, "HTTP 500");
assert.equal(e1.open, true);

const e2 = replayDrawerReducer(e1, {{ type: "CLOSE" }});
assert.equal(e2.open, false);
assert.equal(e2.error, null);

console.log(JSON.stringify({{ ok: true }}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        shell=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert json.loads(proc.stdout)["ok"] is True


def test_memory_journal_view_wiring_and_zero_polling() -> None:
    src = MEMORY_VIEW_TSX.read_text(encoding="utf-8")
    assert "setInterval" not in src
    for snippet in (
        "function MemoryReplayDrawer",
        'role="dialog"',
        'aria-modal="true"',
        'aria-label="Close replay drawer"',
        'aria-label="Timeline date filter"',
        'e.key === "Escape"',
        "/api/memory/replay/",
        "AbortController",
        "Replay memory",
        "openReplay(",
        "collectMemoryDateChips",
        "filterMemoriesByDate",
        "replayDrawerReducer",
    ):
        assert snippet in src, f"Missing expected wiring {snippet!r} in MemoryJournalView.tsx"
    assert re.search(r"onClick=\{\(\) => \{\s*if \(!isEditing\) void openReplay\(m\);\s*\}\}", src)


def test_web_typecheck_passes() -> None:
    if not (REPO_ROOT / "web" / "node_modules").is_dir():
        return
    npm_cmd = (
        ["cmd.exe", "/c", "npm", "run", "typecheck"]
        if sys.platform == "win32"
        else ["npm", "run", "typecheck"]
    )
    proc = subprocess.run(
        npm_cmd,
        cwd=str(REPO_ROOT / "web"),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc.returncode == 0, f"npm run typecheck failed:\n{proc.stdout}\n{proc.stderr}"
