from __future__ import annotations

import asyncio
import json
from pathlib import Path

from core.bus import Event, EventBus
from core.learning import ExperienceEngine, register_learning_tools
from core.tools.registry import ToolContext, ToolRegistry


def test_error_fix_dedup_increment_and_playbook_retrieval(tmp_path: Path) -> None:
    eng = ExperienceEngine(tmp_path / "exp.db")
    try:
        ws_a = str((tmp_path / "repo_a").resolve())
        ws_b = str((tmp_path / "repo_b").resolve())

        fx1 = eng.record_error_fix(
            "sqlite3.OperationalError: database is locked at line 42",
            "Use BEGIN IMMEDIATE with busy_timeout=5000",
            tool_name="run_python",
            root_cause="Concurrent writers without WAL",
            workspace_scope=ws_a,
        )
        assert fx1["success_count"] == 1

        # Same signature (different line number normalized to 'line N') + same tool + same scope -> dedup & increment
        fx2 = eng.record_error_fix(
            "sqlite3.OperationalError: database is locked at line 99",
            "Enable PRAGMA journal_mode=WAL and BEGIN IMMEDIATE",
            tool_name="run_python",
            workspace_scope=ws_a,
        )
        assert fx2["id"] == fx1["id"]
        assert fx2["success_count"] == 2
        assert "WAL" in fx2["winning_fix"]

        # Different workspace scope -> distinct entry
        fx3 = eng.record_error_fix(
            "sqlite3.OperationalError: database is locked at line 12",
            "Close stale reader connection",
            tool_name="run_python",
            workspace_scope=ws_b,
        )
        assert fx3["id"] != fx1["id"]
        assert len(eng.list_fixes()) == 2

        # Playbook recording & reinforcement with rolling avg_duration_ms
        pb1 = eng.record_playbook(
            "Build and verify React frontend",
            "build frontend vite typescript check",
            ["run_shell(npm.cmd run typecheck)", "run_shell(npm.cmd run build)"],
            summary="Verified TS types and built fresh web/dist bundle",
            workspace_scope=ws_a,
            duration_ms=1000.0,
        )
        assert pb1["success_count"] == 1
        assert pb1["avg_duration_ms"] == 1000.0

        pb2 = eng.record_playbook(
            "Build and verify React frontend",
            "build frontend vite typescript check",
            ["run_shell(npm.cmd run typecheck)", "run_shell(npm.cmd run build)"],
            workspace_scope=ws_a,
            duration_ms=2000.0,
        )
        assert pb2["id"] == pb1["id"]
        assert pb2["success_count"] == 2
        assert pb2["avg_duration_ms"] == 1500.0
        assert len(eng.list_playbooks()) == 1

        # Query prioritizes matching workspace_scope
        res_b = eng.query_experience("database is locked", workspace_scope=ws_b, limit=4)
        assert res_b["fixes"]
        assert res_b["fixes"][0]["workspace_scope"] == ws_b

        res_pb = eng.query_experience("vite typescript build", workspace_scope=ws_a, limit=4)
        assert res_pb["playbooks"]
        assert res_pb["playbooks"][0]["title"] == "Build and verify React frontend"
    finally:
        eng.close()


async def test_distill_turn_experience_fail_retry_playbook_and_entities(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    events: list[Event] = []
    bus.subscribe("experience.*", lambda ev: events.append(ev))

    eng = ExperienceEngine(tmp_path / "distill.db", bus=bus)
    try:
        ws = str((tmp_path / "kiri_demo").resolve())
        traces = [
            {
                "tool_name": "run_shell",
                "args": {"command": "pytest tests/test_api.py"},
                "ok": False,
                "error": "ModuleNotFoundError: No module named 'httpx'",
                "duration_ms": 210,
            },
            {
                "tool_name": "run_shell",
                "args": {"command": "pip install httpx"},
                "ok": True,
                "output": "Successfully installed httpx",
                "duration_ms": 1400,
            },
            {
                "tool_name": "edit_file",
                "args": {"path": "core/api_client.py"},
                "ok": True,
                "output": "Updated core/api_client.py",
                "duration_ms": 45,
            },
            {
                "tool_name": "run_shell",
                "args": {"command": "pytest tests/test_api.py"},
                "ok": True,
                "output": "5 passed",
                "duration_ms": 350,
            },
        ]

        distilled = eng.distill_turn_experience(
            "Fix failing fastapi tests in core/api_client.py for github.com/acme/kiri-demo",
            traces,
            "Installed httpx, updated `ApiClient` in core/api_client.py, and verified pytest passes.",
            workspace_scope=ws,
        )

        # (a) Fail -> retry error fix recorded
        assert len(distilled["fixes"]) == 1
        assert "No module named 'httpx'" in distilled["fixes"][0]["error_signature"]
        assert "run_shell" in distilled["fixes"][0]["winning_fix"]

        # (b) Multi-step playbook recorded (>= 2 successful tool calls)
        assert len(distilled["playbooks"]) == 1
        assert len(distilled["playbooks"][0]["steps"]) == 3
        assert distilled["playbooks"][0]["avg_duration_ms"] >= 1790.0

        # (c) Entities & edges extracted
        node_names = {n["name"].casefold() for n in distilled["entities"]}
        assert "core/api_client.py" in node_names
        assert "acme/kiri-demo" in node_names
        assert "fastapi" in node_names
        assert "kiri_demo" in node_names
        assert len(distilled["edges"]) >= 3

        await bus.drain()
        assert any(ev.topic == "experience.fix.recorded" for ev in events)
        assert any(ev.topic == "experience.playbook.recorded" for ev in events)
    finally:
        eng.close()
        await bus.shutdown()


def test_entity_graph_two_hop_traversal_snapshot_and_context_block(tmp_path: Path) -> None:
    eng = ExperienceEngine(tmp_path / "graph.db")
    try:
        eng.upsert_entity("Kiri", kind="project", description="Personal AI assistant")
        eng.link_entities("Kiri", "uses_storage", "SQLite WAL", source_kind="project", target_kind="service", evidence="Local-first DB")
        eng.link_entities("SQLite WAL", "indexed_by", "FTS5 BM25", source_kind="service", target_kind="concept", evidence="Fast lexical search")
        eng.link_entities("FTS5 BM25", "powers", "Hybrid RRF", source_kind="concept", target_kind="concept", evidence="Rank fusion")
        eng.record_error_fix(
            "FTS5 syntax error near hyphen",
            "Wrap each FTS5 search token in double quotes",
            tool_name="knowledge_search",
        )

        # 2-hop BFS from Kiri reaches SQLite WAL (1 hop) and FTS5 BM25 (2 hops), NOT Hybrid RRF (3 hops)
        sub = eng.traverse_graph(["Kiri"], max_hops=2, max_nodes=25)
        reached = {n["name"] for n in sub["nodes"]}
        assert {"Kiri", "SQLite WAL", "FTS5 BM25"}.issubset(reached)
        assert "Hybrid RRF" not in reached
        assert any(e["source"] == "SQLite WAL" and e["target"] == "FTS5 BM25" for e in sub["edges"])

        # Turn-0 context block includes matching fix + graph edges and respects max_chars
        ctx_block = eng.get_turn_context_block("FTS5 BM25 hyphen error in Kiri", max_chars=900)
        assert ctx_block.startswith("[LEARNED EXPERIENCE & GRAPH]")
        assert "double quotes" in ctx_block
        assert "SQLite WAL" in ctx_block
        assert len(ctx_block) <= 900

        # Unrelated query yields empty string (no prompt noise)
        assert eng.get_turn_context_block("quantum_zebra_nonexistent_xyz") == ""

        # Snapshot returns full graph & accurate stats
        snap = eng.get_graph_snapshot(limit_nodes=60)
        assert snap["stats"]["total_nodes"] == 4
        assert snap["stats"]["total_edges"] == 3
        assert snap["stats"]["total_fixes"] == 1
        assert snap["stats"]["total_playbooks"] == 0
        assert len(snap["nodes"]) == 4
        assert len(snap["edges"]) == 3
    finally:
        eng.close()


async def test_learning_tools_query_and_record(tmp_path: Path) -> None:
    eng = ExperienceEngine(tmp_path / "tools.db")
    reg = ToolRegistry()
    register_learning_tools(reg, eng)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    try:
        r_fix = await reg.execute(
            "experience_record",
            {
                "kind": "fix",
                "error_signature": "UnicodeEncodeError: charmap codec can't encode",
                "winning_fix": "Set PYTHONUTF8=1 and open files with encoding='utf-8'",
                "tool_name": "run_shell",
            },
            ctx,
        )
        assert r_fix.ok is True
        assert json.loads(r_fix.output)["record"]["success_count"] == 1

        r_pb = await reg.execute(
            "experience_record",
            {
                "kind": "playbook",
                "title": "Windows PowerShell pytest verification",
                "trigger_pattern": "windows powershell pytest verify",
                "steps": ["py_compile target.py", "pytest tests/test_target.py -q"],
                "summary": "Fast syntax and unit check",
            },
            ctx,
        )
        assert r_pb.ok is True
        assert json.loads(r_pb.output)["record"]["title"] == "Windows PowerShell pytest verification"

        r_link = await reg.execute(
            "experience_record",
            {
                "kind": "link",
                "source": "PowerShell",
                "relation": "requires_encoding",
                "target": "PYTHONUTF8",
                "source_kind": "tool",
                "target_kind": "concept",
                "evidence": "Prevents cp1252 crash",
            },
            ctx,
        )
        assert r_link.ok is True
        assert json.loads(r_link.output)["record"]["relation"] == "requires_encoding"

        r_q = await reg.execute(
            "experience_query",
            {"query": "PowerShell PYTHONUTF8 UnicodeEncodeError pytest", "limit": 6},
            ctx,
        )
        assert r_q.ok is True
        data = json.loads(r_q.output)
        assert data["ok"] is True
        assert any("PYTHONUTF8" in fx["winning_fix"] for fx in data["fixes"])
        assert any("pytest" in pb["title"].lower() for pb in data["playbooks"])
        assert any(e["target"] == "PYTHONUTF8" for e in data["graph"]["edges"])

        r_bad = await reg.execute("experience_record", {"kind": "unknown"}, ctx)
        assert r_bad.ok is False
    finally:
        eng.close()
