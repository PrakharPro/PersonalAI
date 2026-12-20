from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.loader import PluginContext
from core.memory import HashingEmbedder, MemoryStore
from core.state import CompanionState
from core.web_server import WorkbenchContext, WorkbenchServer, build_workbench_app
from plugins.reactions.avatar_ws import AvatarWsReaction

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIST_DIR = REPO_ROOT / "web" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeMissionEngine:
    def __init__(self) -> None:
        self._missions: dict[int, dict[str, Any]] = {
            1: {
                "id": 1,
                "name": "Nightly Regression Watch",
                "goal": "Monitor test health and alert on regressions.",
                "status": "active",
                "cadence_s": 1800,
                "run_count": 2,
                "scratchpad_md": "All suites green.",
            }
        }
        self._findings: list[dict[str, Any]] = [
            {
                "id": 1,
                "mission_id": 1,
                "urgency": "actionable",
                "title": "Build cache optimization available",
                "summary": "Vite chunk splitting can shave 180ms off cold load.",
                "artifact_html": "<!doctype html><html><body><h2>Finding Report</h2></body></html>",
                "acknowledged": False,
            }
        ]
        self._next_mid = 2
        self._next_fid = 2

    def list_missions(self, status: str | None = None) -> list[dict[str, Any]]:
        vals = list(self._missions.values())
        if status:
            vals = [m for m in vals if m["status"] == status]
        return vals

    def create_mission(self, name: str, goal: str, **kwargs: Any) -> dict[str, Any]:
        mid = self._next_mid
        self._next_mid += 1
        row = {
            "id": mid,
            "name": name,
            "goal": goal,
            "status": kwargs.get("status", "active"),
            "cadence_s": kwargs.get("cadence_s", 1800),
            "workspace_path": kwargs.get("workspace_path", ""),
            "run_count": 0,
        }
        self._missions[mid] = row
        return row

    def update_mission(self, mid: Any, **fields: Any) -> dict[str, Any] | None:
        m = self._missions.get(int(mid))
        if m is None:
            return None
        m.update(fields)
        return m

    def delete_mission(self, mid: Any) -> bool:
        return self._missions.pop(int(mid), None) is not None

    async def run_mission_now(self, mid: Any) -> dict[str, Any]:
        m = self._missions.get(int(mid))
        if m is None:
            raise KeyError(mid)
        m["run_count"] = int(m.get("run_count", 0)) + 1
        fid = self._next_fid
        self._next_fid += 1
        finding = {
            "id": fid,
            "mission_id": int(mid),
            "urgency": "important",
            "title": f"Cycle #{m['run_count']} complete",
            "summary": "Verified repository invariants.",
            "acknowledged": False,
        }
        self._findings.insert(0, finding)
        return {"mission": m, "finding": finding}

    def list_findings(self, mission_id: Any = None, limit: int = 40) -> list[dict[str, Any]]:
        out = self._findings
        if mission_id is not None:
            out = [f for f in out if int(f["mission_id"]) == int(mission_id)]
        return out[:limit]

    def acknowledge_finding(self, fid: Any) -> bool:
        for f in self._findings:
            if int(f["id"]) == int(fid):
                f["acknowledged"] = True
                return True
        return False


class _FakeToolForge:
    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {
            "json_pretty": {
                "name": "json_pretty",
                "description": "Pretty-format a JSON payload.",
                "enabled": True,
                "call_count": 5,
                "error_count": 0,
                "avg_ms": 3,
                "code": "async def run(args: dict, ctx):\n    return {'ok': True}\n",
            }
        }

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._tools.values())

    def get_tool(self, name: str) -> dict[str, Any] | None:
        return self._tools.get(name)

    def forge_tool(self, name: str, description: str, parameters: dict[str, Any], code: str, **_: Any) -> dict[str, Any]:
        entry = {
            "ok": True,
            "name": name,
            "description": description,
            "parameters": parameters,
            "enabled": True,
            "call_count": 0,
            "error_count": 0,
            "avg_ms": 0,
            "code": code,
        }
        self._tools[name] = entry
        return entry

    def test_tool(self, name: str) -> dict[str, Any]:
        return {"ok": name in self._tools, "name": name}

    def toggle_tool(self, name: str, enabled: bool) -> dict[str, Any] | None:
        t = self._tools.get(name)
        if t is None:
            return None
        t["enabled"] = enabled
        return t

    def delete_tool(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None


class _FakeExperienceEngine:
    def __init__(self) -> None:
        self._nodes = [
            {"id": 1, "name": "Personal AI", "kind": "project", "description": "Kiri APEX desktop AI", "weight": 4},
            {"id": 2, "name": "core/web_server.py", "kind": "file", "description": "Workbench REST & WS gateway", "weight": 3},
            {"id": 3, "name": "ToolForge", "kind": "tool", "description": "Live Python tool hot-loader", "weight": 3},
        ]
        self._edges = [
            {"id": 1, "source_id": 1, "target_id": 2, "source_name": "Personal AI", "target_name": "core/web_server.py", "relation": "contains", "evidence": "Web gateway"},
            {"id": 2, "source_id": 2, "target_id": 3, "source_name": "core/web_server.py", "target_name": "ToolForge", "relation": "exposes", "evidence": "/api/forge/tools"},
        ]
        self._fixes = [
            {"id": 1, "error_signature": "WinError 32: file in use", "tool_name": "shell_exec", "winning_fix": "Close SQLite handle before temp cleanup", "success_count": 3},
        ]
        self._playbooks = [
            {"id": 1, "title": "Build & Smoke Test UI", "summary": "Typecheck, build Vite bundle, and run Playwright smoke.", "steps": ["tsc --noEmit", "vite build", "pytest"], "success_count": 4},
        ]

    def get_graph_snapshot(self, limit_nodes: int = 60) -> dict[str, Any]:
        return {
            "nodes": self._nodes[:limit_nodes],
            "edges": self._edges,
            "stats": {
                "total_fixes": len(self._fixes),
                "total_playbooks": len(self._playbooks),
                "total_nodes": len(self._nodes),
                "total_edges": len(self._edges),
            },
        }

    def list_fixes(self, limit: int = 40) -> list[dict[str, Any]]:
        return self._fixes[:limit]

    def list_playbooks(self, limit: int = 40) -> list[dict[str, Any]]:
        return self._playbooks[:limit]

    def query_experience(self, query: str, *, workspace_scope: str | None = None, limit: int = 8) -> dict[str, Any]:
        return {
            "fixes": self._fixes[:limit],
            "playbooks": self._playbooks[:limit],
            "graph": {"nodes": self._nodes, "edges": self._edges},
        }


class _FakeCouncilEngine:
    async def deliberate(self, question: str, *, mode: str = "consensus", on_artifact: Any = None, **_: Any) -> dict[str, Any]:
        html = f"<!doctype html><html><body><h1>Council Decision Matrix</h1><p>{question}</p></body></html>"
        if callable(on_artifact):
            await on_artifact({"kind": "html", "title": f"Council: {question[:30]}", "language": "html", "content": html})
        return {
            "consensus_md": f"All 3 seats agree on modular approach for: **{question}**",
            "agreement_score": 92,
            "key_agreements": ["Clean separation of concerns", "Strict typing"],
            "dissent_and_risks": ["Watch bundle chunk size"],
            "html_report": html,
        }


class _FakeCheckpointManager:
    def __init__(self) -> None:
        self._ckpts: dict[str, dict[str, Any]] = {}
        self._n = 1

    def create_checkpoint(self, workspace_path: str, *, label: str = "", files: Any = None, source: str = "manual") -> dict[str, Any]:
        cid = f"ckpt_{self._n}"
        self._n += 1
        row = {
            "id": cid,
            "checkpoint_id": cid,
            "workspace_path": workspace_path,
            "label": label or f"Snapshot {cid}",
            "source": source,
            "file_count": 3,
        }
        self._ckpts[cid] = row
        return row

    def list_checkpoints(self, workspace_path: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        return list(self._ckpts.values())[:limit]

    def diff_checkpoint(self, ckpt_id: str) -> dict[str, Any]:
        if ckpt_id not in self._ckpts:
            raise KeyError(ckpt_id)
        return {"added": [], "modified": ["main.py"], "deleted": [], "unified_diff": "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-old\n+new\n"}

    def restore_checkpoint(self, ckpt_id: str, *, create_safety_backup: bool = True) -> dict[str, Any]:
        if ckpt_id not in self._ckpts:
            raise KeyError(ckpt_id)
        return {"restored": ckpt_id, "safety_backup": create_safety_backup}

    def delete_checkpoint(self, ckpt_id: str) -> bool:
        return self._ckpts.pop(ckpt_id, None) is not None


def _make_v7_app(tmp_path: Path) -> tuple[Any, MemoryStore, Path]:
    ws_dir = tmp_path / "apex_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "main.py").write_text("print('kiri v7 apex')\n", encoding="utf-8")

    mem = MemoryStore(db_path=tmp_path / "kiri_v7.db", embedder=HashingEmbedder())
    mem.initialize()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)
    wctx = WorkbenchContext(
        bus=EventBus(),
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        mission_engine=_FakeMissionEngine(),
        tool_forge=_FakeToolForge(),
        experience_engine=_FakeExperienceEngine(),
        council_engine=_FakeCouncilEngine(),
        checkpoint_manager=_FakeCheckpointManager(),
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    return build_workbench_app(wctx), mem, ws_dir


def test_v7_apex_rest_endpoints(tmp_path: Path) -> None:
    app, mem, ws_dir = _make_v7_app(tmp_path)
    try:
        client = TestClient(app)

        # Command Center Overview
        ov = client.get("/api/command-center/overview")
        assert ov.status_code == 200
        ov_d = ov.json()
        assert ov_d["ok"] is True
        assert len(ov_d["missions"]) == 1
        assert len(ov_d["forged_tools"]) == 1
        assert ov_d["experience_stats"]["total_nodes"] == 3

        # Missions CRUD + Run + Findings Ack
        m_create = client.post("/api/missions", json={"name": "Dep Audit", "goal": "Check outdated packages", "cadence_s": 900})
        assert m_create.status_code == 200
        mid = m_create.json()["mission"]["id"]

        m_patch = client.patch(f"/api/missions/{mid}", json={"status": "paused"})
        assert m_patch.status_code == 200 and m_patch.json()["mission"]["status"] == "paused"

        m_run = client.post(f"/api/missions/{mid}/run")
        assert m_run.status_code == 200 and m_run.json()["ok"] is True

        f_list = client.get("/api/missions/findings")
        assert f_list.status_code == 200 and len(f_list.json()["findings"]) >= 2
        fid = f_list.json()["findings"][0]["id"]

        f_ack = client.post(f"/api/missions/findings/{fid}/ack")
        assert f_ack.status_code == 200 and f_ack.json()["ok"] is True

        m_del = client.delete(f"/api/missions/{mid}")
        assert m_del.status_code == 200 and m_del.json()["ok"] is True

        # Tool Forge CRUD + Test
        fg_create = client.post(
            "/api/forge/tools",
            json={
                "name": "word_count",
                "description": "Count words",
                "code": "async def run(args, ctx):\n    return {'words': len(str(args.get('text','')).split())}\n",
            },
        )
        assert fg_create.status_code == 200 and fg_create.json()["ok"] is True

        fg_get = client.get("/api/forge/tools/word_count")
        assert fg_get.status_code == 200 and fg_get.json()["tool"]["name"] == "word_count"

        fg_test = client.post("/api/forge/tools/word_count/test")
        assert fg_test.status_code == 200 and fg_test.json()["ok"] is True

        fg_tog = client.patch("/api/forge/tools/word_count", json={"enabled": False})
        assert fg_tog.status_code == 200 and fg_tog.json()["enabled"] is False

        fg_del = client.delete("/api/forge/tools/word_count")
        assert fg_del.status_code == 200 and fg_del.json()["ok"] is True

        # Experience Graph, Fixes, Playbooks, Search
        eg = client.get("/api/experience/graph")
        assert eg.status_code == 200 and len(eg.json()["nodes"]) == 3
        ef = client.get("/api/experience/fixes")
        assert ef.status_code == 200 and len(ef.json()["fixes"]) == 1
        ep = client.get("/api/experience/playbooks")
        assert ep.status_code == 200 and len(ep.json()["playbooks"]) == 1
        es = client.post("/api/experience/search", json={"query": "SQLite"})
        assert es.status_code == 200 and len(es.json()["fixes"]) == 1

        # Multi-Model Council
        cd = client.post("/api/council/deliberate", json={"question": "Monorepo vs Polyrepo?", "mode": "consensus"})
        assert cd.status_code == 200
        assert cd.json()["result"]["agreement_score"] == 92
        assert cd.json()["artifact"]["kind"] == "html"

        # Workspace Checkpoints
        cp = client.post("/api/checkpoints", json={"workspace": str(ws_dir), "label": "Pre-refactor"})
        assert cp.status_code == 200
        cid = cp.json()["checkpoint"]["id"]

        cp_list = client.get("/api/checkpoints", params={"workspace": str(ws_dir)})
        assert cp_list.status_code == 200 and len(cp_list.json()["checkpoints"]) == 1

        cp_diff = client.get(f"/api/checkpoints/{cid}/diff")
        assert cp_diff.status_code == 200 and "main.py" in cp_diff.json()["unified_diff"]

        cp_rest = client.post(f"/api/checkpoints/{cid}/restore", json={"create_safety_backup": True})
        assert cp_rest.status_code == 200 and cp_rest.json()["ok"] is True

        cp_del = client.delete(f"/api/checkpoints/{cid}")
        assert cp_del.status_code == 200 and cp_del.json()["ok"] is True
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_v7_playwright_apex_smoke(tmp_path: Path) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist not built")

    from playwright.async_api import async_playwright

    ws_dir = tmp_path / "ws_apex_ui"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "app.py").write_text("print('apex')\n", encoding="utf-8")

    mem = MemoryStore(db_path=tmp_path / "apex_smoke.db", embedder=HashingEmbedder())
    mem.initialize()
    bus = EventBus()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)

    ws_port = _free_port()
    http_port = _free_port()
    ws_reaction = AvatarWsReaction()
    await ws_reaction.start(
        PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": ws_port},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.v7.ws"),
            state=state,
            memory=mem,
        )
    )

    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        mission_engine=_FakeMissionEngine(),
        tool_forge=_FakeToolForge(),
        experience_engine=_FakeExperienceEngine(),
        council_engine=_FakeCouncilEngine(),
        checkpoint_manager=_FakeCheckpointManager(),
        ws_url=f"ws://127.0.0.1:{ws_port}",
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    server = WorkbenchServer(wctx, host="127.0.0.1", port=http_port)
    await server.start()

    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="msedge", headless=True)
            context = await browser.new_context(viewport={"width": 1440, "height": 900})
            page = await context.new_page()

            page.on(
                "console",
                lambda msg: console_errors.append(f"[{msg.type}] {msg.text}") if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "response",
                lambda resp: server_5xx.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None,
            )

            await page.goto(server.url, wait_until="networkidle")
            await page.wait_for_selector('[aria-label="Chat message input"]', timeout=8000)

            # 1. Council toggle in Composer
            council_btn = page.get_by_role("button", name="Council", exact=True)
            await council_btn.click()
            assert await council_btn.get_attribute("aria-pressed") == "true"
            await council_btn.click()

            # 2. Checkpoints Popover in TopBar
            await page.get_by_role("button", name="Workspace Checkpoints").click()
            ckpt_pop = page.locator('[role="dialog"][aria-label="Workspace Checkpoints Popover"]')
            await ckpt_pop.wait_for(state="visible", timeout=4000)
            await ckpt_pop.get_by_role("button", name="Snapshot").click()
            await page.wait_for_selector("text=Checkpoint saved", timeout=4000)
            await page.get_by_role("button", name="Workspace Checkpoints").click()

            # 3. Command Center (Ctrl+0)
            await page.keyboard.press("Control+0")
            await page.wait_for_selector("text=Kiri APEX Command Center", timeout=5000)
            await page.wait_for_selector("text=Quick-Launch Superpowers", timeout=4000)
            await page.wait_for_selector("text=Build cache optimization available", timeout=4000)

            # 4. Memory -> Graph & Learning tab
            await page.get_by_role("button", name="Memory").first.click()
            await page.get_by_role("button", name="Graph & Learning").click()
            await page.wait_for_selector('svg[aria-label="Interactive Entity Knowledge Graph"]', timeout=5000)
            await page.wait_for_selector("text=WinError 32: file in use", timeout=4000)

            # 5. Capabilities -> Forged Tools tab
            await page.get_by_role("button", name="Capabilities").first.click()
            await page.get_by_role("button", name="Forged Tools").click()
            await page.wait_for_selector("text=json_pretty", timeout=5000)
            await page.get_by_role("button", name="Forge Tool").click()
            forge_dlg = page.locator('[role="dialog"][aria-label="Forge New Python Tool"]')
            await forge_dlg.wait_for(state="visible", timeout=4000)
            await forge_dlg.get_by_role("button", name="Cancel").click()

            # 6. Runs -> Missions tab
            await page.get_by_role("button", name="Runs").first.click()
            await page.get_by_role("button", name="Missions").click()
            await page.wait_for_selector("text=Nightly Regression Watch", timeout=5000)
            await page.get_by_role("button", name="New Mission").first.click()
            m_dlg = page.locator('[role="dialog"][aria-label="New Autonomous Mission"]')
            await m_dlg.wait_for(state="visible", timeout=4000)
            await m_dlg.get_by_role("button", name="Cancel").click()

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx: {server_5xx}"
    finally:
        await server.stop()
        await ws_reaction.stop()
        mem.close()
