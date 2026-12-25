from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import Event, EventBus
from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.steward import StewardEngine
from core.web_server import (
    WorkbenchContext,
    build_workbench_app,
    format_command_center_activity_event,
    format_sse_event,
)


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip() or block.strip().startswith(":"):
            continue
        ev_type = "message"
        ev_id: str | None = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev_type = line[len("event:") :].strip()
            elif line.startswith("id:"):
                ev_id = line[len("id:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if data_lines:
            frames.append(
                {
                    "event": ev_type,
                    "id": ev_id,
                    "data": json.loads("\n".join(data_lines)),
                }
            )
    return frames


def test_format_command_center_activity_event_categories_and_sanitization() -> None:
    secret_key = "sk-testSecretKeyValue1234567890"
    bearer = "Bearer superSecretTokenValue9876"

    steward_ev = format_command_center_activity_event(
        "steward.action.handled",
        {
            "id": "act-1",
            "title": f"Quarantined stale log with {bearer}",
            "summary": f"Moved file containing {secret_key}",
            "ring": 0,
            "nested": {"token": bearer},
        },
        ts=1735000000.0,
    )
    assert steward_ev["category"] == "steward"
    assert steward_ev["id"] == "steward:act-1"
    assert steward_ev["status"] == "ok"
    assert "superSecretTokenValue9876" not in steward_ev["title"]
    assert secret_key not in steward_ev["summary"]
    assert "superSecretTokenValue9876" not in json.dumps(steward_ev["details"])

    rag_tool_ev = format_command_center_activity_event(
        "chat.tool_trace",
        {
            "trace_id": "tr-rag-1",
            "tool_name": "knowledge_search",
            "status": "ok",
            "summary": "Searched RAG index",
            "output_preview": json.dumps(
                {
                    "ok": True,
                    "query": "telemetry sse",
                    "scope": "workspace",
                    "count": 1,
                    "results": [
                        {
                            "file_path": "core/web_server.py",
                            "symbol": "api_command_center_activity_stream",
                            "start_line": 100,
                            "end_line": 160,
                            "score": 0.91,
                            "snippet": "def stream(): pass",
                        }
                    ],
                }
            ),
        },
        ts=1735000010.0,
    )
    assert rag_tool_ev["category"] == "self_rag"
    assert rag_tool_ev["id"] == "tool:tr-rag-1"
    assert "1 hits" in rag_tool_ev["title"]
    assert rag_tool_ev["details"]["hit_count"] == 1
    assert len(rag_tool_ev["details"]["chunks"]) == 1

    mem_tool_ev = format_command_center_activity_event(
        "chat.tool_trace",
        {"trace_id": "tr-mem-1", "tool_name": "memory_add", "status": "ok", "summary": "Saved pref"},
        ts=1735000015.0,
    )
    assert mem_tool_ev["category"] == "memory"

    run_tool_ev = format_command_center_activity_event(
        "chat.tool_trace",
        {"trace_id": "tr-1", "tool_name": "read_file", "status": "running", "args_preview": "README.md"},
    )
    assert run_tool_ev["category"] == "tool"
    assert run_tool_ev["status"] == "running"

    err_tool_ev = format_command_center_activity_event(
        "chat.tool_trace",
        {"trace_id": "tr-2", "tool_name": "run_shell", "status": "err", "error": "timeout"},
    )
    assert err_tool_ev["category"] == "tool"
    assert err_tool_ev["status"] == "error"

    mem_ev = format_command_center_activity_event(
        "memory.written",
        {"id": 42, "category": "facts", "content": "User likes dark mode"},
    )
    assert mem_ev["category"] == "memory"
    assert "facts" in mem_ev["title"]

    idx_ev = format_command_center_activity_event(
        "indexer.progress",
        {"seq": 7, "status": "indexed", "file_path": "src/app.py", "chunks_indexed": 4},
    )
    assert idx_ev["category"] == "self_rag"
    assert "app.py" in idx_ev["title"]

    turn_ev = format_command_center_activity_event(
        "telemetry.turn.recorded",
        {
            "id": 9,
            "provider": "gemini",
            "model": "gemini-flash",
            "task_kind": "coding",
            "total_ms": 420.5,
            "input_tokens": 1200,
            "cached_tokens": 800,
            "output_tokens": 150,
            "ok": True,
        },
    )
    assert turn_ev["category"] == "tool"
    assert turn_ev["status"] == "ok"
    assert "gemini" in turn_ev["title"]
    assert "800 cached" in turn_ev["summary"]


def test_format_sse_event_wire_format() -> None:
    frame = format_sse_event({"hello": "world"}, event="activity\r\n", event_id="ev-1\n")
    assert frame.endswith("\n\n")
    assert "id: ev-1\n" in frame
    assert "event: activity\n" in frame
    assert 'data: {"hello":"world"}\n\n' in frame
    parsed = _parse_sse_frames(frame)
    assert parsed == [{"event": "activity", "id": "ev-1", "data": {"hello": "world"}}]


def test_command_center_overview_normalizes_rag_status(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "sample.py").write_text("def alpha_search_target():\n    return 'telemetry ok'\n", encoding="utf-8")

    embedder = HashingEmbedder(dim=256)
    mem = MemoryStore(db_path=tmp_path / "mem.db", embedder=embedder)
    mem.initialize()
    idx = KnowledgeIndexer(db_path=tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace")
    try:
        app = build_workbench_app(
            WorkbenchContext(bus=EventBus(), state=CompanionState(), memory=mem, indexer=idx, repo_root=ws)
        )
        client = TestClient(app)
        resp = client.get("/api/command-center/overview")
        assert resp.status_code == 200
        ks = resp.json()["knowledge_status"]
        assert ks["chunks"] > 0
        assert ks["total_chunks"] == ks["chunks"]
        assert ks["files"] >= 1
        assert ks["total_files"] == ks["files"]
    finally:
        idx.close()
        mem.close()


def test_command_center_activity_snapshot_and_live_rest_emissions(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "helper.py").write_text("def self_rag_needle():\n    return 'command center live'\n", encoding="utf-8")

    embedder = HashingEmbedder(dim=256)
    bus = EventBus()
    state = CompanionState()
    mem = MemoryStore(db_path=tmp_path / "mem.db", embedder=embedder)
    mem.initialize()
    idx = KnowledgeIndexer(db_path=tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace", bus=bus)

    steward = StewardEngine(
        state_path=tmp_path / "steward.json",
        quarantine_dir=tmp_path / "quarantine",
        bus=bus,
        state=state,
    )
    steward._record_ledger(
        ring=0,
        kind="quarantine",
        title="Quarantined tmp artifact",
        summary="Moved old.tmp to quarantine",
    )
    steward._stage_proposal(
        kind="cleanup",
        dedupe_key="cleanup:test",
        title="Prune stale cache",
        summary="Found unused cache folder",
        payload={},
    )

    mem.add_memory("facts", "Kiri streams telemetry live", provenance="user_explicit", importance=7)
    mem.log_activity("memory_add", "Added telemetry fact")
    mem.append_thread_message(
        "default",
        role="assistant",
        content="Checked file",
        tool_traces=[{"trace_id": "tr-msg-1", "tool_name": "read_file", "status": "ok", "summary": "Read helper.py"}],
    )
    brain_stub = SimpleNamespace(stats={"tool_calls_executed": 5, "requests": 2})

    try:
        app = build_workbench_app(
            WorkbenchContext(
                bus=bus,
                state=state,
                memory=mem,
                brain=brain_stub,
                indexer=idx,
                steward_engine=steward,
                repo_root=ws,
            )
        )
        client = TestClient(app)

        r_all = client.get("/api/command-center/activity", params={"limit": 40})
        assert r_all.status_code == 200
        body = r_all.json()
        assert body["ok"] is True
        cats = {e["category"] for e in body["events"]}
        assert {"self_rag", "steward", "memory", "tool"}.issubset(cats)
        assert body["counts"]["all"] == len(body["events"])
        assert body["self_rag"]["chunks"] > 0
        assert body["brain_stats"]["tool_calls_executed"] == 5

        r_st = client.get("/api/command-center/activity", params={"category": "steward", "limit": 5})
        assert r_st.status_code == 200
        assert all(e["category"] == "steward" for e in r_st.json()["events"])
        assert len(r_st.json()["events"]) >= 2

        # Trigger live REST mutations and confirm events appear in subsequent activity snapshot
        r_search = client.post("/api/knowledge/search", json={"query": "self_rag_needle", "scope": "workspace"})
        assert r_search.status_code == 200
        r_mem = client.post("/api/memory", json={"category": "facts", "content": "Live REST memory write", "importance": 6})
        assert r_mem.status_code == 200

        r_after = client.get("/api/command-center/activity", params={"limit": 50})
        assert r_after.status_code == 200
        topics = {e["topic"] for e in r_after.json()["events"]}
        assert "self_rag.retrieval" in topics
        assert "memory.written" in topics
        rag_ev = next(e for e in r_after.json()["events"] if e["topic"] == "self_rag.retrieval")
        assert len(rag_ev["details"].get("chunks", [])) >= 1
    finally:
        idx.close()
        mem.close()


@pytest.mark.asyncio
async def test_command_center_activity_sse_once_and_live_streaming(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    mem = MemoryStore(db_path=tmp_path / "sse.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        app = build_workbench_app(WorkbenchContext(bus=bus, state=state, memory=mem, repo_root=tmp_path))

        # 1. One-shot SSE handshake returns snapshot frame cleanly
        client = TestClient(app)
        r_once = client.get("/api/command-center/activity/stream", params={"once": "1"})
        assert r_once.status_code == 200
        assert "text/event-stream" in r_once.headers.get("content-type", "")
        assert "no-cache" in r_once.headers.get("cache-control", "")
        once_frames = _parse_sse_frames(r_once.text)
        assert len(once_frames) == 1
        assert once_frames[0]["event"] == "snapshot"
        assert once_frames[0]["data"]["ok"] is True

        # 2. Live streaming receives events published after snapshot and cleans up subscriptions
        base_subs = len(bus._subs)
        received: list[dict[str, Any]] = []
        status_code_box: list[int] = []

        async def _consume() -> None:
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/command-center/activity/stream",
                "raw_path": b"/api/command-center/activity/stream",
                "query_string": b"max_events=3&heartbeat_s=5",
                "headers": [],
                "client": ("127.0.0.1", 50000),
                "server": ("testserver", 80),
            }
            buf = ""
            snapshot_seen = False

            async def _receive() -> dict[str, Any]:
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            async def _send(message: dict[str, Any]) -> None:
                nonlocal buf, snapshot_seen
                if message["type"] == "http.response.start":
                    status_code_box.append(int(message["status"]))
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        buf += body.decode("utf-8")
                        while "\n\n" in buf:
                            raw_block, buf = buf.split("\n\n", 1)
                            for fr in _parse_sse_frames(raw_block + "\n\n"):
                                received.append(fr)
                                if fr["event"] == "snapshot" and not snapshot_seen:
                                    snapshot_seen = True
                                    bus.emit_nowait(
                                        Event(
                                            topic="steward.action.handled",
                                            payload={"id": "live-s1", "title": "Auto-reaped orphan", "summary": "PID 999"},
                                            source="steward",
                                        )
                                    )
                                    bus.emit_nowait(
                                        Event(
                                            topic="self_rag.retrieval",
                                            payload={
                                                "query": "live query",
                                                "hit_count": 1,
                                                "chunks": [{"file_path": "core/brain.py", "start_line": 1, "end_line": 5}],
                                            },
                                            source="indexer",
                                        )
                                    )
                                    bus.emit_nowait(
                                        Event(
                                            topic="chat.tool_trace",
                                            payload={"trace_id": "live-t1", "tool_name": "grep_search", "status": "ok", "summary": "Matched 2"},
                                            source="brain_chat",
                                        )
                                    )

            await app(scope, _receive, _send)

        await asyncio.wait_for(_consume(), timeout=5.0)
        assert status_code_box == [200]
        assert received[0]["event"] == "snapshot"
        live_frames = [f for f in received if f["event"] == "activity"]
        assert len(live_frames) == 3
        live_cats = {f["data"]["category"] for f in live_frames}
        assert live_cats == {"steward", "self_rag", "tool"}
        assert len(bus._subs) == base_subs
    finally:
        await bus.shutdown()
        mem.close()
