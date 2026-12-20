from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.memory import HashingEmbedder, MemoryStore
from core.skills import SkillManager
from core.state import CompanionState
from core.tools.mcp_client import MCPClientManager
from core.tools.registry import ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"


def _make_gateway(
    tmp_path: Path,
    *,
    repo_root: Path | None = None,
    proj_orch: Any = None,
    rsi_orch: Any = None,
) -> tuple[TestClient, MemoryStore, CompanionState, EventBus, SkillManager, MCPClientManager]:
    mem = MemoryStore(db_path=tmp_path / "v5_gw.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    state = CompanionState()
    bus = EventBus()
    skills = SkillManager(root_dir=tmp_path / "skills")
    mcp = MCPClientManager(servers={})
    # Redirect MCP persistence JSON to tmp_path so tests never touch repo data/
    mcp._servers_json_path = lambda: tmp_path / "mcp_servers.json"  # type: ignore[method-assign]
    tools = ToolRegistry()

    app = build_workbench_app(
        WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            tools=tools,
            mcp_manager=mcp,
            skill_manager=skills,
            project_orchestrator=proj_orch,
            rsi_orchestrator=rsi_orch,
            repo_root=repo_root or tmp_path,
            config={"uploads_dir": str(tmp_path / "uploads")},
        )
    )
    return TestClient(app), mem, state, bus, skills, mcp


def test_recursive_fuzzy_context_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src" / "components").mkdir(parents=True)
    (ws / "src" / "components" / "CanvasPane.tsx").write_text("export const x = 1;\n", encoding="utf-8")
    (ws / "src" / "utils" / "diff_helper.ts").parent.mkdir(parents=True)
    (ws / "src" / "utils" / "diff_helper.ts").write_text("export const y = 2;\n", encoding="utf-8")
    (ws / "node_modules" / "pkg").mkdir(parents=True)
    (ws / "node_modules" / "pkg" / "CanvasPane.tsx").write_text("ignored", encoding="utf-8")

    client, mem, _state, _bus, _skills, _mcp = _make_gateway(tmp_path, repo_root=ws)
    try:
        r = client.get("/api/context/files", params={"dir": str(ws), "q": "CanvasPane"})
        assert r.status_code == 200
        files = r.json()["files"]
        rels = [f["rel_path"] for f in files]
        assert "src/components/CanvasPane.tsx" in rels
        assert all("node_modules" not in p for p in rels)

        # Subsequence fuzzy match ("cnvp")
        r_fuzzy = client.get("/api/context/files", params={"dir": str(ws), "q": "cnvp"})
        assert r_fuzzy.status_code == 200
        assert any("CanvasPane.tsx" in f["rel_path"] for f in r_fuzzy.json()["files"])
    finally:
        mem.close()


def test_threads_side_effect_free_get_activate_search_truncate_and_branch(tmp_path: Path) -> None:
    client, mem, state, _bus, _skills, _mcp = _make_gateway(tmp_path)
    try:
        state.active_thread_id = "default"
        state.trust_mode = "full_auto"

        # Create a thread with explicit workspace & trust_mode
        r_create = client.post(
            "/api/threads",
            json={"title": "Refactor Thread", "workspace_path": str(tmp_path), "trust_mode": "plan"},
        )
        assert r_create.status_code == 200
        tid = r_create.json()["thread"]["id"]

        # Reset active thread to default, then GET messages must NOT mutate state.active_thread_id
        state.active_thread_id = "default"
        mem.append_thread_message(tid, role="user", content="first needle alpha")
        mem.append_thread_message(tid, role="assistant", content="first answer beta")
        mem.append_thread_message(tid, role="user", content="second turn gamma")
        mem.append_thread_message(tid, role="assistant", content="second answer delta")

        r_get = client.get(f"/api/threads/{tid}/messages")
        assert r_get.status_code == 200
        assert len(r_get.json()["messages"]) == 4
        assert state.active_thread_id == "default"

        # Explicit POST /activate syncs active_thread_id, workspace_path, and trust_mode
        r_act = client.post(f"/api/threads/{tid}/activate")
        assert r_act.status_code == 200
        assert state.active_thread_id == tid
        assert state.active_workspace_path == str(tmp_path)
        assert state.trust_mode == "plan"

        # Cross-thread search finds content snippet
        r_search = client.get("/api/threads/search", params={"q": "needle alpha"})
        assert r_search.status_code == 200
        hits = r_search.json()["results"]
        assert any(h["thread_id"] == tid and "needle alpha" in h["snippet"] for h in hits)

        # Branch up to first 2 messages into a new thread
        r_branch = client.post(f"/api/threads/{tid}/branch", json={"up_to_count": 2, "title": "Branched"})
        assert r_branch.status_code == 200
        b_body = r_branch.json()
        assert b_body["thread"]["title"] == "Branched"
        assert len(b_body["messages"]) == 2
        assert [m["content"] for m in b_body["messages"]] == ["first needle alpha", "first answer beta"]

        # Truncate original thread back to 2 messages
        r_trunc = client.post(f"/api/threads/{tid}/truncate", json={"keep_count": 2})
        assert r_trunc.status_code == 200
        assert r_trunc.json()["kept"] == 2
        assert len(mem.list_thread_messages(tid)) == 2
    finally:
        mem.close()


def test_workspace_file_read_apply_and_crlf_preservation(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    target = ws / "app.py"
    target.write_bytes(b"line1\r\nline2\r\n")

    client, mem, _state, _bus, _skills, _mcp = _make_gateway(tmp_path, repo_root=ws)
    try:
        # Read existing file
        r_read = client.get("/api/workspace/file", params={"path": "app.py", "workspace": str(ws)})
        assert r_read.status_code == 200
        assert r_read.json()["exists"] is True
        assert "line1" in r_read.json()["content"]

        # Reject path escape outside workspace
        r_esc = client.get("/api/workspace/file", params={"path": "../outside.txt", "workspace": str(ws)})
        assert r_esc.status_code == 400

        # Apply preserves CRLF line endings
        r_apply = client.post(
            "/api/workspace/apply",
            json={"path": "app.py", "content": "new1\nnew2\n", "workspace": str(ws)},
        )
        assert r_apply.status_code == 200
        assert target.read_bytes() == b"new1\r\nnew2\r\n"

        # Apply can create nested new files
        r_new = client.post(
            "/api/workspace/apply",
            json={"path": "nested/mod.ts", "content": "export const ok = true;\n", "workspace": str(ws)},
        )
        assert r_new.status_code == 200
        assert (ws / "nested" / "mod.ts").read_text(encoding="utf-8") == "export const ok = true;\n"
    finally:
        mem.close()


def test_memory_crud_restore_and_open_loops_resolve(tmp_path: Path) -> None:
    client, mem, _state, _bus, _skills, _mcp = _make_gateway(tmp_path)
    try:
        # Create memory
        r_add = client.post(
            "/api/memory",
            json={"category": "preferences", "content": "Use strict TypeScript everywhere", "importance": 8, "pinned": True},
        )
        assert r_add.status_code == 200
        mem_id = int(r_add.json()["memory"]["id"])

        # Update memory
        r_upd = client.patch(
            f"/api/memory/{mem_id}",
            json={"content": "Use strict TS + Shiki", "pinned": False},
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["memory"]["content"] == "Use strict TS + Shiki"

        # Delete & Restore memory
        r_del = client.delete(f"/api/memory/{mem_id}")
        assert r_del.status_code == 200 and r_del.json()["ok"] is True

        r_res = client.post(f"/api/memory/{mem_id}/restore")
        assert r_res.status_code == 200 and r_res.json()["ok"] is True
        active_ids = {int(m["id"]) for m in mem.list_active_memories(limit=50)}
        assert mem_id in active_ids

        # Open loop resolve
        loop = mem.create_open_loop(
            topic="Ship v5",
            context_summary="Verify all tests",
            source_type="user_chat",
            source_trust="user_explicit",
            priority=7,
        )
        lid = int(loop["id"])
        r_loop = client.post(f"/api/open-loops/{lid}/resolve", json={"status": "resolved"})
        assert r_loop.status_code == 200
        assert r_loop.json()["ok"] is True
        assert all(int(x["id"]) != lid for x in mem.list_open_loops(statuses=("open",)))
    finally:
        mem.close()


def test_skills_patch_mcp_custom_servers_and_events_ingress(tmp_path: Path) -> None:
    client, mem, _state, bus, _skills, _mcp = _make_gateway(tmp_path)
    try:
        # Create & PATCH skill
        r_c = client.post(
            "/api/skills",
            json={"name": "Release Check", "description": "Old desc", "instructions": "Step 1", "triggers": ["release"]},
        )
        assert r_c.status_code == 200
        slug = r_c.json()["skill"]["slug"]

        r_p = client.patch(
            f"/api/skills/{slug}",
            json={"description": "New desc", "instructions": "Step 1\nStep 2", "triggers": ["release", "ship"]},
        )
        assert r_p.status_code == 200
        assert r_p.json()["skill"]["description"] == "New desc"
        assert "Step 2" in r_p.json()["skill"]["instructions"]

        # Add custom MCP server
        r_srv = client.post(
            "/api/mcp/servers",
            json={"name": "local_demo", "command": "npx", "args": ["-y", "demo-mcp"], "env": {"DEMO": "1"}},
        )
        assert r_srv.status_code == 200
        r_list = client.get("/api/mcp")
        assert any(s["name"] == "local_demo" for s in r_list.json()["servers"])

        # Delete MCP server
        r_rm = client.delete("/api/mcp/local_demo")
        assert r_rm.status_code == 200 and r_rm.json()["ok"] is True

        # External events ingress publishes onto bus
        received: list[tuple[str, dict[str, Any]]] = []
        bus.subscribe("external.*", lambda ev: received.append((ev.topic, dict(ev.payload))))
        r_ev = client.post("/api/events", json={"event_type": "ci.completed", "payload": {"status": "green"}})
        assert r_ev.status_code == 200
        assert r_ev.json()["topic"] == "external.ci.completed"
        assert received == [("external.ci.completed", {"status": "green"})]
    finally:
        mem.close()


def test_project_and_rsi_run_diff_logs_merge_reject_and_git_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "hello.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "hello.py")
    _git(repo, "commit", "-m", "init")
    (repo / "hello.py").write_text("print('v2')\n", encoding="utf-8")

    class _FakeProjOrch:
        async def inspect_run(self, rid: int, *, include_steps: bool = True) -> dict[str, Any]:
            return {"run_id": rid, "status": "succeeded", "steps": ["edit hello.py"], "response": "Done"}

        async def read_run_diff(self, rid: int) -> dict[str, Any]:
            return {"diff": "+print('v2')", "changed_files": ["hello.py"]}

    class _FakeDeployer:
        def __init__(self) -> None:
            self.merged: list[int] = []
            self.rejected: list[tuple[int, str]] = []

        async def read_run_diff(self, rid: int, **_kw: Any) -> dict[str, Any]:
            return {"diff": "@@ -1 +1 @@\n-old\n+new", "diff_stat": "1 file changed"}

        async def merge_and_activate(self, rid: int) -> dict[str, Any]:
            self.merged.append(rid)
            return {"merged": True, "target_branch": "main"}

        async def reject_run(self, rid: int, *, reason: str = "") -> dict[str, Any]:
            self.rejected.append((rid, reason))
            return {"status": "rejected"}

    fake_dep = _FakeDeployer()
    fake_rsi_orch = SimpleNamespace(
        deployer=fake_dep,
        merge_queue=SimpleNamespace(snapshot=lambda: {"queued_run_ids": [], "merging_run_id": None, "merged_run_ids": [], "pending_restart": False}),
        active_run_ids=lambda: (),
    )

    client, mem, _state, _bus, _skills, _mcp = _make_gateway(
        tmp_path, repo_root=repo, proj_orch=_FakeProjOrch(), rsi_orch=fake_rsi_orch
    )
    try:
        # Git diff endpoint
        r_gdiff = client.get("/api/git/diff", params={"workspace": str(repo), "file": "hello.py"})
        assert r_gdiff.status_code == 200
        assert "+print('v2')" in r_gdiff.json()["diff"]

        # Project run logs & diff
        r_plogs = client.get("/api/projects/runs/7/logs")
        assert r_plogs.status_code == 200
        assert r_plogs.json()["steps"] == ["edit hello.py"]

        r_pdiff = client.get("/api/projects/runs/7/diff")
        assert r_pdiff.status_code == 200
        assert "+print('v2')" in r_pdiff.json()["diff"]

        # RSI run diff, merge, and reject
        r_rdiff = client.get("/api/rsi/runs/11/diff")
        assert r_rdiff.status_code == 200
        assert "+new" in r_rdiff.json()["diff"]

        r_merge = client.post("/api/rsi/runs/11/merge")
        assert r_merge.status_code == 200 and fake_dep.merged == [11]

        r_rej = client.post("/api/rsi/runs/12/reject", json={"reason": "Not needed"})
        assert r_rej.status_code == 200 and fake_dep.rejected == [(12, "Not needed")]
    finally:
        mem.close()
