from __future__ import annotations

import asyncio
import logging
import socket
import time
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


class _FakeIndexer:
    def __init__(self) -> None:
        self._folders: list[dict[str, Any]] = []
        self._next_id = 1
        self._files = 0
        self._chunks = 0

    def get_status(self) -> dict[str, Any]:
        return {
            "files": self._files,
            "chunks": self._chunks,
            "folders": list(self._folders),
            "indexing": False,
        }

    def list_folders(self) -> list[dict[str, Any]]:
        return list(self._folders)

    def add_folder(self, path: str, *, label: str = "", kind: str = "docs") -> dict[str, Any]:
        entry = {"id": self._next_id, "path": str(path), "label": label or Path(path).name, "kind": kind}
        self._next_id += 1
        self._folders.append(entry)
        return entry

    def remove_folder(self, path_or_id: Any) -> bool:
        before = len(self._folders)
        self._folders = [
            f for f in self._folders if str(f["id"]) != str(path_or_id) and str(f["path"]) != str(path_or_id)
        ]
        return len(self._folders) < before

    def index_root(self, root_path: Any, *, kind: str = "workspace", bus: Any = None) -> dict[str, Any]:
        self._files += 4
        self._chunks += 18
        return {"root": str(root_path), "kind": kind, "files_indexed": 4, "chunks_indexed": 18}

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        workspace_path: str | None = None,
        top_k: int = 10,
    ) -> list[dict[str, Any]]:
        return [
            {
                "file_path": "src/app.py",
                "symbol": "run_server",
                "start_line": 10,
                "end_line": 24,
                "content": f"def run_server():  # matches {query}",
                "score": 0.94,
            }
        ][:top_k]


class _FakeTeamCoordinator:
    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}
        self._boards: dict[str, list[dict[str, Any]]] = {}

    def start_team(
        self,
        goal: str,
        *,
        mode: str = "parallel_swarm",
        roles: list[str] | None = None,
        workspace_path: str | None = None,
        thread_id: str = "default",
        wait: bool = False,
    ) -> dict[str, Any]:
        rid = f"team_{len(self._runs) + 1}"
        role_list = roles or ["architect", "coder", "reviewer"]
        run = {
            "id": rid,
            "run_id": rid,
            "goal": goal,
            "mode": mode,
            "status": "completed",
            "workspace_path": workspace_path or "",
            "thread_id": thread_id,
            "members": [
                {"name": f"{r}-1", "role": r, "status": "completed", "summary": f"{r} delivered output"}
                for r in role_list
            ],
            "final_summary": f"Synthesized deliverable for: {goal}",
        }
        self._runs[rid] = run
        self._boards[rid] = [
            {"seq": 1, "member_name": f"{role_list[0]}-1", "role": role_list[0], "text": f"Completed plan for {goal}"}
        ]
        return run

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        return list(self._runs.values())[:limit]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return self._runs.get(run_id)

    def get_board(self, run_id: str) -> list[dict[str, Any]]:
        return list(self._boards.get(run_id, []))

    def cancel_run(self, run_id: str) -> bool:
        if run_id in self._runs:
            self._runs[run_id]["status"] = "cancelled"
            return True
        return False


class _FakeWorkflowEngine:
    def __init__(self) -> None:
        self._wfs: dict[str, dict[str, Any]] = {
            "wf_starter": {
                "id": "wf_starter",
                "name": "PR & Diff Reviewer",
                "description": "Inspect git diff and summarize risks.",
                "nodes": [
                    {"id": "step_1", "label": "Check diff", "kind": "shell", "config": {"command": "git status"}},
                ],
            }
        }
        self._runs: list[dict[str, Any]] = []

    def list_workflows(self) -> list[dict[str, Any]]:
        return list(self._wfs.values())

    def save_workflow(self, data: dict[str, Any]) -> dict[str, Any]:
        wf_id = str(data.get("id") or f"wf_{len(self._wfs) + 1}")
        saved = {
            "id": wf_id,
            "name": str(data.get("name") or "Untitled"),
            "description": str(data.get("description") or ""),
            "nodes": list(data.get("nodes") or []),
        }
        self._wfs[wf_id] = saved
        return saved

    def delete_workflow(self, wf_id: str) -> bool:
        return self._wfs.pop(wf_id, None) is not None

    def run_workflow(
        self,
        wf_id: str,
        *,
        initial_input: str = "",
        workspace_path: str | None = None,
        thread_id: str = "default",
    ) -> dict[str, Any]:
        if wf_id not in self._wfs:
            raise KeyError(wf_id)
        wf = self._wfs[wf_id]
        run = {
            "id": f"wfr_{len(self._runs) + 1}",
            "run_id": f"wfr_{len(self._runs) + 1}",
            "workflow_id": wf_id,
            "workflow_name": wf["name"],
            "status": "completed",
            "steps": [
                {
                    "node_id": n["id"],
                    "label": n.get("label", n["id"]),
                    "status": "completed",
                    "output_preview": f"ran with {initial_input or 'default'}",
                    "duration_ms": 12,
                }
                for n in wf.get("nodes", [])
            ],
        }
        self._runs.insert(0, run)
        return run

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        return self._runs[:limit]


class _FakeResearchEngine:
    async def run_research(
        self,
        query: str,
        *,
        depth: str = "standard",
        max_sources: int = 10,
        on_artifact: Any = None,
        **_: Any,
    ) -> dict[str, Any]:
        html = f"<!doctype html><html><body><h1>Research: {query}</h1></body></html>"
        if callable(on_artifact):
            await on_artifact({"kind": "html", "title": f"Research: {query}", "language": "html", "content": html})
        return {"query": query, "depth": depth, "sources": 3, "markdown": f"# {query}\n\nSummary [1]."}


def _make_v6_app(tmp_path: Path) -> tuple[Any, MemoryStore, Path]:
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "src").mkdir()
    (ws_dir / "src" / "hello.py").write_text("print('hello kiri v6')\n", encoding="utf-8")
    (ws_dir / "README.md").write_text("# Demo Workspace\n", encoding="utf-8")
    (ws_dir / ".git").mkdir()
    (ws_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (ws_dir / "node_modules").mkdir()
    (ws_dir / "node_modules" / "ignored.js").write_text("x\n", encoding="utf-8")

    mem = MemoryStore(db_path=tmp_path / "kiri_v6.db", embedder=HashingEmbedder())
    mem.initialize()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)
    wctx = WorkbenchContext(
        bus=EventBus(),
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        indexer=_FakeIndexer(),
        team_coordinator=_FakeTeamCoordinator(),
        workflow_engine=_FakeWorkflowEngine(),
        research_engine=_FakeResearchEngine(),
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    return build_workbench_app(wctx), mem, ws_dir


def test_v6_workspace_tree_and_create(tmp_path: Path) -> None:
    app, mem, ws_dir = _make_v6_app(tmp_path)
    try:
        client = TestClient(app)

        tree_resp = client.get("/api/workspace/tree", params={"workspace": str(ws_dir), "depth": "2"})
        assert tree_resp.status_code == 200
        data = tree_resp.json()
        assert data["ok"] is True
        names = [e["name"] for e in data["entries"]]
        assert "src" in names
        assert "README.md" in names
        assert ".git" not in names
        assert "node_modules" not in names
        # Folders come before files
        assert names.index("src") < names.index("README.md")

        # Create folder & file inside workspace
        c_dir = client.post("/api/workspace/create", json={"path": "notes", "is_dir": True, "workspace": str(ws_dir)})
        assert c_dir.status_code == 200
        assert (ws_dir / "notes").is_dir()

        c_file = client.post(
            "/api/workspace/create",
            json={"path": "notes/todo.md", "content": "# Tasks\n", "is_dir": False, "workspace": str(ws_dir)},
        )
        assert c_file.status_code == 200
        assert (ws_dir / "notes" / "todo.md").read_text(encoding="utf-8") == "# Tasks\n"

        # Path traversal blocked
        bad = client.post("/api/workspace/create", json={"path": "../escape.txt", "content": "nope", "workspace": str(ws_dir)})
        assert bad.status_code == 400
    finally:
        mem.close()


def test_v6_ws_terminal_interactive_echo_and_exit(tmp_path: Path) -> None:
    app, mem, ws_dir = _make_v6_app(tmp_path)
    try:
        client = TestClient(app)
        with client.websocket_connect(f"/ws/terminal?workspace={ws_dir}&shell=cmd") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert Path(ready["cwd"]).resolve() == ws_dir.resolve()

            ws.send_json({"type": "input", "data": "echo KIRI_V6_TERM_OK\r\n"})
            collected = ""
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and "KIRI_V6_TERM_OK" not in collected:
                msg = ws.receive_json()
                if msg.get("type") == "output":
                    collected += str(msg.get("data") or "")
            assert "KIRI_V6_TERM_OK" in collected

            ws.send_json({"type": "input", "data": "exit 0\r\n"})
            exit_code = None
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and exit_code is None:
                msg = ws.receive_json()
                if msg.get("type") == "exit":
                    exit_code = msg.get("code")
            assert exit_code == 0

        # Fallback HTTP exec helper
        ex = client.post("/api/terminal/exec", json={"command": "echo HTTP_EXEC_OK", "workspace": str(ws_dir)})
        assert ex.status_code == 200
        assert "HTTP_EXEC_OK" in ex.json().get("stdout", "")
    finally:
        mem.close()


def test_v6_knowledge_workflows_teams_research_and_voice_endpoints(tmp_path: Path) -> None:
    app, mem, ws_dir = _make_v6_app(tmp_path)
    docs_dir = tmp_path / "pinned_docs"
    docs_dir.mkdir()
    (docs_dir / "guide.md").write_text("# Guide\nArchitecture notes.\n", encoding="utf-8")

    try:
        client = TestClient(app)

        # Knowledge RAG
        st0 = client.get("/api/knowledge/status")
        assert st0.status_code == 200 and st0.json()["available"] is True

        idx_res = client.post("/api/knowledge/index", json={"workspace": str(ws_dir)})
        assert idx_res.status_code == 200 and idx_res.json()["ok"] is True

        add_f = client.post("/api/knowledge/folders", json={"path": str(docs_dir), "label": "Specs"})
        assert add_f.status_code == 200 and len(add_f.json()["folders"]) == 1
        fid = add_f.json()["folder"]["id"]

        srch = client.post("/api/knowledge/search", json={"query": "run_server", "top_k": 5})
        assert srch.status_code == 200 and len(srch.json()["results"]) == 1

        del_f = client.delete(f"/api/knowledge/folders/{fid}")
        assert del_f.status_code == 200 and del_f.json()["ok"] is True

        # Multi-Agent Teams
        t_run = client.post("/api/teams/run", json={"goal": "Audit API", "mode": "parallel_swarm", "roles": ["architect", "reviewer"]})
        assert t_run.status_code == 200
        rid = t_run.json()["run"]["run_id"]

        t_list = client.get("/api/teams")
        assert t_list.status_code == 200 and len(t_list.json()["runs"]) == 1

        t_det = client.get(f"/api/teams/{rid}")
        assert t_det.status_code == 200 and len(t_det.json()["board"]) == 1

        t_can = client.post(f"/api/teams/{rid}/cancel")
        assert t_can.status_code == 200 and t_can.json()["ok"] is True

        # Visual Workflows
        wfs = client.get("/api/workflows")
        assert wfs.status_code == 200 and len(wfs.json()["workflows"]) == 1

        created_wf = client.post(
            "/api/workflows",
            json={
                "name": "Smoke Pipeline",
                "description": "Test pipeline",
                "nodes": [{"id": "n1", "label": "Echo", "kind": "shell", "config": {"command": "echo hi"}}],
            },
        )
        assert created_wf.status_code == 200
        wf_id = created_wf.json()["workflow"]["id"]

        wf_run = client.post(f"/api/workflows/{wf_id}/run", json={"input": "hello"})
        assert wf_run.status_code == 200 and wf_run.json()["run"]["status"] == "completed"

        wf_runs = client.get("/api/workflows/runs")
        assert wf_runs.status_code == 200 and len(wf_runs.json()["runs"]) == 1

        wf_del = client.delete(f"/api/workflows/{wf_id}")
        assert wf_del.status_code == 200 and wf_del.json()["ok"] is True

        # Deep Research + artifact persistence
        res_r = client.post("/api/research/run", json={"query": "Rust async runtimes", "depth": "standard"})
        assert res_r.status_code == 200 and res_r.json()["ok"] is True

        # Voice Presets
        vp = client.get("/api/voice/presets")
        assert vp.status_code == 200 and len(vp.json()["presets"]) >= 4
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_v6_playwright_ide_smoke(tmp_path: Path) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist not built")

    from playwright.async_api import async_playwright

    ws_dir = tmp_path / "ws_ide"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "main.py").write_text("print('v6 ide')\n", encoding="utf-8")

    mem = MemoryStore(db_path=tmp_path / "ide_smoke.db", embedder=HashingEmbedder())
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
            logger=logging.getLogger("test.v6.ws"),
            state=state,
            memory=mem,
        )
    )

    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        indexer=_FakeIndexer(),
        team_coordinator=_FakeTeamCoordinator(),
        workflow_engine=_FakeWorkflowEngine(),
        research_engine=_FakeResearchEngine(),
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

            # 1. Terminal Drawer (Ctrl+J)
            await page.keyboard.press("Control+j")
            term_drawer = page.locator('[aria-label="Interactive Terminal Drawer"]')
            await term_drawer.wait_for(state="visible", timeout=5000)
            await page.wait_for_selector("button:has-text('Ask Kiri to Fix')", timeout=4000)
            await page.keyboard.press("Control+j")
            await term_drawer.wait_for(state="detached", timeout=4000)

            # 2. Workspace Explorer ("Files" tab -> click main.py -> Canvas Inline Edit)
            await page.get_by_role("tab", name="Files").click()
            await page.wait_for_selector("button:has-text('main.py')", timeout=5000)
            await page.locator("button:has-text('main.py')").first.click()
            editor = page.locator('[aria-label="Live inline file editor"]')
            await editor.wait_for(state="visible", timeout=5000)
            assert "print('v6 ide')" in (await editor.input_value())

            # 3. Capabilities -> Visual Workflows Builder
            await page.get_by_role("button", name="Capabilities").first.click()
            await page.get_by_role("button", name="Workflows").click()
            await page.wait_for_selector("button:has-text('New Pipeline')", timeout=5000)
            await page.wait_for_selector("button:has-text('Run Pipeline')", timeout=5000)

            # 4. Memory -> Knowledge & Codebase RAG tab
            await page.get_by_role("button", name="Memory").first.click()
            await page.get_by_role("button", name="Knowledge & Codebase RAG").click()
            await page.wait_for_selector("button:has-text('Index Workspace')", timeout=5000)
            await page.wait_for_selector("button:has-text('Search RAG')", timeout=5000)

            # 5. Runs -> Teams & Swarm tab + Launch Team modal
            await page.get_by_role("button", name="Runs").first.click()
            await page.get_by_role("button", name="Teams & Swarm").click()
            await page.get_by_role("button", name="Launch Team").first.click()
            team_dlg = page.locator('[role="dialog"][aria-label="Launch Multi-Agent Team"]')
            await team_dlg.wait_for(state="visible", timeout=4000)
            await team_dlg.get_by_role("button", name="Cancel").click()
            await team_dlg.wait_for(state="detached", timeout=4000)

            # 6. Voice Orb HUD (Ctrl+Shift+V)
            await page.keyboard.press("Control+Shift+V")
            orb_dlg = page.locator('[role="dialog"][aria-label="Voice Orb HUD"]')
            await orb_dlg.wait_for(state="visible", timeout=4000)
            await page.wait_for_selector('canvas[aria-label="Audio reactive voice orb"]', timeout=4000)
            await page.keyboard.press("Escape")
            await orb_dlg.wait_for(state="detached", timeout=4000)

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx: {server_5xx}"
    finally:
        await server.stop()
        await ws_reaction.stop()
        mem.close()
