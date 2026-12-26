from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from core.brain import STATIC_SYSTEM_PROMPT, BrainConfig, BrainContext, HybridBrain
from core.bus import Event, EventBus
from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.tools.rag_tools import register_rag_tools
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.web_server import (
    WorkbenchContext,
    aggregate_rag_traces,
    build_workbench_app,
    format_command_center_activity_event,
)


def _make_brain(monkeypatch: pytest.MonkeyPatch, handler: Any) -> HybridBrain:
    env_key = "TEST_RAG_STREAM_API_KEY"
    monkeypatch.setenv(env_key, "sk-testRagStreamSecret9999")
    cfg = BrainConfig(
        primary_provider="deepseek",
        api_key_env=env_key,
        local_fallback_policy="never",
        deepseek_retry_429_attempts=0,
    )
    return HybridBrain(cfg, transport=httpx.MockTransport(handler))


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


@pytest.mark.asyncio
async def test_brain_prehydration_emits_rag_trace_lifecycle_and_scrubs_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_val = "sk-leakInCodeSnippet1234567890"
    (ws / "rag_target.py").write_text(
        f'def streaming_context_needle():\n    token = "{secret_val}"\n    return "live rag ok"\n',
        encoding="utf-8",
    )

    embedder = HashingEmbedder(dim=256)
    idx = KnowledgeIndexer(db_path=tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace")

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    bus_events: list[tuple[str, dict[str, Any]]] = []
    cb_events: list[dict[str, Any]] = []
    bus.subscribe("self_rag.*", lambda ev: bus_events.append((ev.topic, dict(ev.payload))))

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Found it."}}]},
        )

    brain = _make_brain(monkeypatch, _handler)
    try:
        reg = ToolRegistry()
        state = CompanionState()
        state.indexer = idx  # type: ignore[attr-defined]
        tctx = ToolContext(bus=bus, state=state, brain=brain, registry=reg, active_workspace_path=str(ws))

        resp = await brain.respond_with_tools(
            "streaming_context_needle",
            context=BrainContext(
                surface="chat_window",
                workspace_path=str(ws),
                context_refs=("@codebase",),
                stream_mode=True,
                thread_id="rag_t1",
            ),
            registry=reg,
            tool_ctx=tctx,
            on_rag_trace=cb_events.append,
        )
        await asyncio.sleep(0.05)

        assert resp.bubble == "Found it."
        assert [t for t, _ in bus_events] == [
            "self_rag.retrieval_start",
            "self_rag.chunks_fetched",
            "self_rag.citation_ready",
        ]
        assert [e["stage"] for e in cb_events] == [
            "retrieval_start",
            "chunks_fetched",
            "citation_ready",
        ]
        trace_ids = {p["trace_id"] for _, p in bus_events}
        assert len(trace_ids) == 1

        chunks_payload = bus_events[1][1]
        assert chunks_payload["hit_count"] >= 1
        top_chunk = chunks_payload["chunks"][0]
        assert top_chunk["file_path"].endswith("rag_target.py")
        assert isinstance(top_chunk["score"], float)
        assert top_chunk["start_line"] >= 1
        assert top_chunk["end_line"] >= top_chunk["start_line"]
        assert secret_val not in json.dumps(bus_events)
        assert secret_val not in json.dumps(cb_events)

        cites_payload = bus_events[2][1]
        assert cites_payload["citation_count"] >= 1
        assert cites_payload["citations"][0]["citation_id"] == "S1"
        assert cites_payload["citations"][0]["source_type"] == "file"
    finally:
        await brain.close()
        await bus.shutdown()
        idx.close()


@pytest.mark.asyncio
async def test_brain_recalled_memories_emit_clickable_memory_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    bus_events: list[tuple[str, dict[str, Any]]] = []
    bus.subscribe("self_rag.*", lambda ev: bus_events.append((ev.topic, dict(ev.payload))))

    brain = _make_brain(
        monkeypatch,
        lambda _req: httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Noted."}}]},
        ),
    )
    try:
        reg = ToolRegistry()
        tctx = ToolContext(bus=bus, state=CompanionState(), brain=brain, registry=reg)
        await brain.respond_with_tools(
            "What theme do I prefer?",
            context=BrainContext(
                surface="chat_window",
                retrieved_memories=("id=42 [facts] User prefers dark obsidian theme",),
                thread_id="mem_t1",
            ),
            registry=reg,
            tool_ctx=tctx,
        )
        await asyncio.sleep(0.05)

        assert [t for t, _ in bus_events] == [
            "self_rag.retrieval_start",
            "self_rag.chunks_fetched",
            "self_rag.citation_ready",
        ]
        cite = bus_events[2][1]["citations"][0]
        assert cite["source_type"] == "memory"
        assert cite["memory_id"] == 42
        assert cite["category"] == "facts"
        assert cite["citation_id"] == "M1"
        assert "obsidian theme" in cite["snippet"]
    finally:
        await brain.close()
        await bus.shutdown()


@pytest.mark.asyncio
async def test_brain_tool_loop_knowledge_and_memory_search_emit_rag_traces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "search_mod.py").write_text("def parallel_rag_probe():\n    return 123\n", encoding="utf-8")

    embedder = HashingEmbedder(dim=256)
    idx = KnowledgeIndexer(db_path=tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace")

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    bus_events: list[tuple[str, dict[str, Any]]] = []
    cb_events: list[dict[str, Any]] = []
    bus.subscribe("self_rag.*", lambda ev: bus_events.append((ev.topic, dict(ev.payload))))

    call_num = [0]

    def _handler(_req: httpx.Request) -> httpx.Response:
        call_num[0] += 1
        if call_num[0] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_ks_1",
                                        "type": "function",
                                        "function": {
                                            "name": "knowledge_search",
                                            "arguments": json.dumps({"query": "parallel_rag_probe", "scope": "workspace"}),
                                        },
                                    },
                                    {
                                        "id": "call_ms_1",
                                        "type": "function",
                                        "function": {
                                            "name": "memory_search",
                                            "arguments": json.dumps({"query": "dark theme"}),
                                        },
                                    },
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Combined result."}}]},
        )

    brain = _make_brain(monkeypatch, _handler)
    try:
        reg = ToolRegistry()
        register_rag_tools(reg, idx)

        async def _fake_mem_search(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            return ToolResult(
                ok=True,
                output=json.dumps(
                    {
                        "ok": True,
                        "query": "dark theme",
                        "memories": [
                            {
                                "id": 7,
                                "category": "preferences",
                                "content": "Always use obsidian dark theme",
                                "score": 0.88,
                            }
                        ],
                    }
                ),
            )

        reg.register(
            ToolSpec(
                name="memory_search",
                description="Test memory search",
                parameters={"type": "object", "properties": {"query": {"type": "string"}}},
                tier=ToolTier.READ_ONLY,
                handler=_fake_mem_search,
            )
        )
        tctx = ToolContext(bus=bus, state=CompanionState(), brain=brain, registry=reg, active_workspace_path=str(ws))
        resp = await brain.respond_with_tools(
            "Check code and memory",
            context=BrainContext(surface="chat_window", workspace_path=str(ws), thread_id="tool_rag_1"),
            registry=reg,
            tool_ctx=tctx,
            on_rag_trace=cb_events.append,
        )
        await asyncio.sleep(0.05)

        assert resp.bubble == "Combined result."
        assert len(cb_events) == 6
        assert len(bus_events) == 6
        by_trace: dict[str, list[str]] = {}
        for topic, payload in bus_events:
            by_trace.setdefault(str(payload["trace_id"]), []).append(topic)
        assert by_trace["call_ks_1"] == [
            "self_rag.retrieval_start",
            "self_rag.chunks_fetched",
            "self_rag.citation_ready",
        ]
        assert by_trace["call_ms_1"] == [
            "self_rag.retrieval_start",
            "self_rag.chunks_fetched",
            "self_rag.citation_ready",
        ]
        ks_cite = next(p for t, p in bus_events if t == "self_rag.citation_ready" and p["trace_id"] == "call_ks_1")
        assert isinstance(ks_cite["citations"][0]["score"], float)
        ms_cite = next(p for t, p in bus_events if t == "self_rag.citation_ready" and p["trace_id"] == "call_ms_1")
        assert ms_cite["citations"][0]["memory_id"] == 7
        assert ms_cite["citations"][0]["score"] == 0.88
    finally:
        await brain.close()
        await bus.shutdown()
        idx.close()


def test_web_server_formats_and_aggregates_rag_traces() -> None:
    secret_key = "sk-ragFormatterSecret987654321"
    e_start = format_command_center_activity_event(
        "self_rag.retrieval_start",
        {
            "trace_id": "tr_agg_1",
            "query": f"find token {secret_key}",
            "scope": "workspace",
            "thread_id": "default",
        },
        ts=1735100000.0,
    )
    e_chunks = format_command_center_activity_event(
        "self_rag.chunks_fetched",
        {
            "trace_id": "tr_agg_1",
            "query": "find token",
            "scope": "workspace",
            "hit_count": 1,
            "duration_ms": 42,
            "chunks": [
                {
                    "citation_id": "S1",
                    "source_type": "file",
                    "file_path": "core/brain.py",
                    "start_line": 10,
                    "end_line": 22,
                    "symbol": "HybridBrain",
                    "score": 0.9123,
                    "snippet": f"secret {secret_key}",
                }
            ],
        },
        ts=1735100000.05,
    )
    e_cite = format_command_center_activity_event(
        "self_rag.citation_ready",
        {
            "trace_id": "tr_agg_1",
            "scope": "workspace",
            "citation_count": 1,
            "citations": [
                {
                    "citation_id": "S1",
                    "source_type": "file",
                    "label": "brain.py:10-22",
                    "file_path": "core/brain.py",
                    "start_line": 10,
                    "end_line": 22,
                    "score": 0.9123,
                    "snippet": "class HybridBrain",
                }
            ],
        },
        ts=1735100000.08,
    )

    assert e_start["id"] == "rag:start:tr_agg_1"
    assert e_chunks["id"] == "rag:chunks:tr_agg_1"
    assert e_cite["id"] == "rag:cite:tr_agg_1"
    assert e_start["status"] == "running"
    assert e_chunks["status"] == "ok"
    assert e_cite["status"] == "ok"
    assert secret_key not in json.dumps([e_start, e_chunks, e_cite])

    traces = aggregate_rag_traces([e_cite, e_start, e_chunks], limit=10)
    assert len(traces) == 1
    tr = traces[0]
    assert tr["trace_id"] == "tr_agg_1"
    assert tr["stages"] == ["retrieval_start", "chunks_fetched", "citation_ready"]
    assert tr["status"] == "ready"
    assert tr["duration_ms"] == 42
    assert tr["chunks"][0]["score"] == 0.9123
    assert tr["citations"][0]["label"] == "brain.py:10-22"


@pytest.mark.asyncio
async def test_command_center_sse_and_ws_forward_live_rag_traces_and_open_sources(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    src_file = ws / "demo.py"
    src_file.write_text("line1 = 1\ndef cited_fn():\n    return 'verified'\n", encoding="utf-8")

    embedder = HashingEmbedder(dim=256)
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    state = CompanionState()
    state.active_workspace_path = str(ws)
    mem = MemoryStore(db_path=tmp_path / "mem.db", embedder=embedder)
    mem.initialize()
    rec = mem.add_memory("facts", "User verifies Self-RAG citations", provenance="user_explicit", importance=7)
    mem_id = int(rec.id)
    idx = KnowledgeIndexer(db_path=tmp_path / "idx.db", embedder=embedder)
    idx.initialize()
    idx.index_root(ws, kind="workspace")

    try:
        app = build_workbench_app(
            WorkbenchContext(bus=bus, state=state, memory=mem, indexer=idx, repo_root=ws)
        )
        base_subs = len(bus._subs)
        received: list[dict[str, Any]] = []

        async def _consume_sse() -> None:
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
                "client": ("127.0.0.1", 51000),
                "server": ("testserver", 80),
            }
            buf = ""
            sent = False

            async def _receive() -> dict[str, Any]:
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            async def _send(message: dict[str, Any]) -> None:
                nonlocal buf, sent
                if message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if body:
                        buf += body.decode("utf-8")
                        while "\n\n" in buf:
                            blk, buf = buf.split("\n\n", 1)
                            for fr in _parse_sse_frames(blk + "\n\n"):
                                received.append(fr)
                                if fr["event"] == "snapshot" and not sent:
                                    sent = True
                                    bus.emit_nowait(
                                        Event(
                                            topic="self_rag.retrieval_start",
                                            payload={"trace_id": "sse_tr_1", "query": "cited_fn", "scope": "workspace"},
                                            source="brain",
                                        )
                                    )
                                    bus.emit_nowait(
                                        Event(
                                            topic="self_rag.chunks_fetched",
                                            payload={
                                                "trace_id": "sse_tr_1",
                                                "query": "cited_fn",
                                                "scope": "workspace",
                                                "hit_count": 1,
                                                "duration_ms": 15,
                                                "chunks": [
                                                    {
                                                        "citation_id": "S1",
                                                        "source_type": "file",
                                                        "file_path": str(src_file),
                                                        "start_line": 2,
                                                        "end_line": 3,
                                                        "score": 0.87,
                                                        "snippet": "def cited_fn():",
                                                    }
                                                ],
                                            },
                                            source="brain",
                                        )
                                    )
                                    bus.emit_nowait(
                                        Event(
                                            topic="self_rag.citation_ready",
                                            payload={
                                                "trace_id": "sse_tr_1",
                                                "scope": "workspace",
                                                "citation_count": 1,
                                                "citations": [
                                                    {
                                                        "citation_id": "S1",
                                                        "source_type": "file",
                                                        "label": "demo.py:2-3",
                                                        "file_path": str(src_file),
                                                        "start_line": 2,
                                                        "end_line": 3,
                                                        "score": 0.87,
                                                    }
                                                ],
                                            },
                                            source="brain",
                                        )
                                    )

            await app(scope, _receive, _send)

        await asyncio.wait_for(_consume_sse(), timeout=5.0)
        live = [f for f in received if f["event"] == "activity"]
        assert [f["data"]["topic"] for f in live] == [
            "self_rag.retrieval_start",
            "self_rag.chunks_fetched",
            "self_rag.citation_ready",
        ]
        assert len(bus._subs) == base_subs

        client = TestClient(app)
        snap = client.get("/api/command-center/activity", params={"limit": 30}).json()
        assert snap["ok"] is True
        assert any(t["trace_id"] == "sse_tr_1" and t["status"] == "ready" for t in snap["rag_traces"])

        # WebSocket forwarding with secret scrubbing (same event loop as EventBus)
        ws_secret = "sk-wsRagSecretLeak12345678"
        ws_messages: list[dict[str, Any]] = []
        ws_step = 0

        async def _consume_ws() -> None:
            scope = {
                "type": "websocket",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "scheme": "ws",
                "path": "/ws/events",
                "raw_path": b"/ws/events",
                "query_string": b"",
                "headers": [],
                "client": ("127.0.0.1", 51001),
                "server": ("testserver", 80),
            }
            got_frame = asyncio.Event()

            async def _receive() -> dict[str, Any]:
                nonlocal ws_step
                ws_step += 1
                if ws_step == 1:
                    return {"type": "websocket.connect"}
                await got_frame.wait()
                return {"type": "websocket.disconnect", "code": 1000}

            async def _send(message: dict[str, Any]) -> None:
                if message["type"] == "websocket.send" and message.get("text"):
                    parsed = json.loads(message["text"])
                    ws_messages.append(parsed)
                    if parsed.get("type") == "hello":
                        bus.emit_nowait(
                            Event(
                                topic="self_rag.chunks_fetched",
                                payload={"trace_id": "ws_tr_1", "query": f"leak {ws_secret}", "chunks": []},
                                source="brain",
                            )
                        )
                    elif parsed.get("type") == "self_rag.chunks_fetched":
                        got_frame.set()

            await app(scope, _receive, _send)

        await asyncio.wait_for(_consume_ws(), timeout=5.0)
        assert ws_messages[0]["type"] == "hello"
        assert "self_rag.*" in ws_messages[0]["topics"]
        assert ws_messages[1]["type"] == "self_rag.chunks_fetched"
        assert ws_messages[1]["payload"]["trace_id"] == "ws_tr_1"
        assert ws_secret not in json.dumps(ws_messages[1])

        # Resolve file & memory citations via existing REST endpoints
        r_file = client.get("/api/workspace/file", params={"path": str(src_file), "workspace": str(ws)})
        assert r_file.status_code == 200
        assert r_file.json()["exists"] is True
        assert "def cited_fn():" in r_file.json()["content"]

        r_mem = client.get(f"/api/memory/replay/{mem_id}")
        assert r_mem.status_code == 200
        assert "verifies Self-RAG citations" in r_mem.json()["memory"]["content"]
    finally:
        await bus.shutdown()
        idx.close()
        mem.close()


def test_static_system_prompt_prefix_cache_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    brain = _make_brain(monkeypatch, lambda _req: httpx.Response(200, json={}))
    m1 = brain.build_messages("hello", context=BrainContext())
    m2 = brain.build_messages("world", context=BrainContext())
    assert m1[0]["content"] is STATIC_SYSTEM_PROMPT
    assert m2[0]["content"] is STATIC_SYSTEM_PROMPT
