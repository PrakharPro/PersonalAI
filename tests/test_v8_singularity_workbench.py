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


class _FakeRecallEngine:
    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = [
            {
                "id": 1,
                "kind": "window",
                "app_name": "Code.exe",
                "window_title": "web_server.py - Personal AI",
                "url": "",
                "content": "Implementing v8 Singularity endpoints",
                "created_at": "2026-12-20T06:55:00Z",
            },
            {
                "id": 2,
                "kind": "clipboard",
                "app_name": "Code.exe",
                "window_title": "Clipboard",
                "url": "",
                "content": "pytest tests/test_v8_singularity_workbench.py -q",
                "created_at": "2026-12-20T06:56:00Z",
            },
        ]

    def record_snapshot(self, kind: str, content: str, **kw: Any) -> dict[str, Any]:
        row = {
            "id": len(self._rows) + 1,
            "kind": kind,
            "app_name": kw.get("app_name", ""),
            "window_title": kw.get("window_title", ""),
            "url": kw.get("url", ""),
            "content": content,
            "created_at": "2026-12-20T06:58:00Z",
        }
        self._rows.insert(0, row)
        return row

    def get_timeline(self, *, kind: str | None = None, since_hours: float = 24.0, limit: int = 60) -> list[dict[str, Any]]:
        out = [r for r in self._rows if not kind or r["kind"] == kind]
        return out[:limit]

    def search(self, query: str, *, kind: str | None = None, since_hours: float = 168.0, limit: int = 20) -> list[dict[str, Any]]:
        ql = query.lower()
        out = [
            r
            for r in self._rows
            if (not kind or r["kind"] == kind)
            and (ql in r["content"].lower() or ql in r["window_title"].lower())
        ]
        return out[:limit]

    def get_clipboard_history(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return [r for r in self._rows if r["kind"] == "clipboard"][:limit]

    def summarize_activity(self, *, hours: float = 24.0) -> dict[str, Any]:
        return {
            "total_snapshots": len(self._rows),
            "by_kind": {"window": 1, "clipboard": 1},
            "top_apps": [{"app": "Code.exe", "count": 2}],
            "top_domains": [],
            "recent_highlights": ["Editing Personal AI"],
        }


class _FakeAppStudio:
    def __init__(self) -> None:
        self._apps: dict[str, dict[str, Any]] = {
            "regex_json_studio": {
                "slug": "regex_json_studio",
                "title": "Regex & JSON Studio",
                "description": "Live regex tester & JSON formatter with persistent patterns.",
                "category": "Utility",
                "html": "<!doctype html><html><body style='background:#0b0d14;color:#f3f5fa;font-family:sans-serif;padding:16px;'><h2>Regex &amp; JSON Studio</h2></body></html>",
                "state": {"pattern": "^kiri_v8$"},
            }
        }

    def list_apps(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in a.items() if k != "html"} for a in self._apps.values()]

    def get_app(self, slug: str) -> dict[str, Any] | None:
        return self._apps.get(slug)

    def publish_app(self, slug: str, title: str, html_code: str, **kw: Any) -> dict[str, Any]:
        app = {
            "slug": slug,
            "title": title,
            "description": kw.get("description", ""),
            "category": kw.get("category", "Utility"),
            "html": html_code,
            "state": dict(kw.get("initial_state") or {}),
        }
        self._apps[slug] = app
        return app

    def delete_app(self, slug: str) -> bool:
        return self._apps.pop(slug, None) is not None

    def get_state(self, slug: str) -> dict[str, Any]:
        return dict(self._apps.get(slug, {}).get("state", {}))

    def set_state(self, slug: str, state: dict[str, Any]) -> dict[str, Any]:
        if slug in self._apps:
            self._apps[slug]["state"] = dict(state)
        return dict(state)


class _FakeGoalPlanner:
    def __init__(self) -> None:
        self._plans: dict[str, dict[str, Any]] = {
            "plan_1": {
                "id": "plan_1",
                "title": "Ship Kiri v8 Singularity",
                "goal": "Deliver Recall, App Studio, Goal Planner, Telemetry & Mobile PWA",
                "status": "draft",
                "milestones": [
                    {
                        "id": "m1",
                        "title": "Core Engines",
                        "acceptance_criteria": "All unit tests pass",
                        "status": "pending",
                        "tasks": [
                            {"id": "t1", "title": "Build Recall Engine", "depends_on": [], "status": "completed"},
                            {"id": "t2", "title": "Wire Web UI", "depends_on": ["t1"], "status": "pending"},
                        ],
                    }
                ],
            }
        }

    def list_plans(self) -> list[dict[str, Any]]:
        return list(self._plans.values())

    def get_plan(self, pid: str) -> dict[str, Any] | None:
        return self._plans.get(pid)

    def create_plan(self, goal: str, **kw: Any) -> dict[str, Any]:
        pid = f"plan_{len(self._plans) + 1}"
        plan = {
            "id": pid,
            "title": kw.get("title") or goal[:48],
            "goal": goal,
            "status": "draft",
            "milestones": [
                {"id": "m1", "title": "Discovery", "status": "pending", "tasks": [{"id": "t1", "title": "Analyze", "depends_on": [], "status": "pending"}]}
            ],
        }
        self._plans[pid] = plan
        return plan

    def delete_plan(self, pid: str) -> bool:
        return self._plans.pop(pid, None) is not None

    async def execute_plan(self, pid: str, *, max_parallel: int = 3) -> dict[str, Any]:
        p = self._plans.get(pid)
        if p is None:
            raise KeyError(pid)
        p["status"] = "completed"
        for m in p["milestones"]:
            m["status"] = "completed"
            for t in m["tasks"]:
                t["status"] = "completed"
        return p

    def task_action(self, pid: str, tid: str, *, action: str = "complete") -> dict[str, Any]:
        p = self._plans.get(pid)
        if p is None:
            raise KeyError(pid)
        for m in p["milestones"]:
            for t in m["tasks"]:
                if t["id"] == tid:
                    t["status"] = "skipped" if action == "skip" else "pending" if action == "retry" else "completed"
                    return p
        raise KeyError(tid)


class _FakeTelemetryEngine:
    def get_analytics(self, *, hours: float = 168.0) -> dict[str, Any]:
        return {
            "total_turns": 42,
            "total_cost_usd": 0.1842,
            "total_input_tokens": 120000,
            "total_cached_tokens": 78000,
            "total_output_tokens": 18500,
            "cache_hit_rate": 0.65,
            "avg_ttft_ms": 215.0,
            "avg_total_ms": 1420.0,
            "success_rate": 0.98,
            "by_provider": [
                {"provider": "gemini", "turns": 28, "avg_ttft_ms": 180.0, "cost_usd": 0.112},
                {"provider": "deepseek", "turns": 14, "avg_ttft_ms": 290.0, "cost_usd": 0.072},
            ],
            "by_task_kind": [
                {"task_kind": "coding", "turns": 24, "cost_usd": 0.12},
                {"task_kind": "research", "turns": 18, "cost_usd": 0.064},
            ],
            "recent_turns": [],
        }

    def recommend_route(self, text: str, *, available_providers: list[str] | None = None) -> dict[str, Any]:
        return {
            "task_kind": "coding",
            "recommended_provider": "gemini",
            "recommended_tier": "agent",
            "reason": "Highest coding success rate and lowest TTFT",
        }


class _FakeRemoteBridge:
    def __init__(self) -> None:
        self._cfg: dict[str, Any] = {"telegram_configured": False, "discord_configured": False}

    def get_remote_info(self, *, port: int = 8768) -> dict[str, Any]:
        return {
            "mobile_url": f"http://192.168.1.42:{port}/mobile?token=demo_tok",
            "lan_ip": "192.168.1.42",
            "port": port,
            "pairing_token": "demo_tok",
            "qr_svg": '<svg viewBox="0 0 21 21" width="112" height="112"><rect width="21" height="21" fill="#fff"/><rect x="2" y="2" width="5" height="5" fill="#000"/></svg>',
            "telegram_configured": bool(self._cfg.get("telegram_configured")),
            "discord_configured": bool(self._cfg.get("discord_configured")),
            "polling_active": False,
            "allowed_chats_count": 1,
        }

    def configure(self, telegram_bot_token: str = "", discord_webhook_url: str = "", **_: Any) -> None:
        if telegram_bot_token:
            self._cfg["telegram_configured"] = True
        if discord_webhook_url:
            self._cfg["discord_configured"] = True

    async def notify_all(self, title: str, message: str, *, level: str = "info") -> dict[str, Any]:
        return {"ok": True, "title": title, "message": message, "level": level}


def _make_v8_app(tmp_path: Path) -> tuple[Any, MemoryStore]:
    ws_dir = tmp_path / "v8_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    mem = MemoryStore(db_path=tmp_path / "kiri_v8.db", embedder=HashingEmbedder())
    mem.initialize()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)
    wctx = WorkbenchContext(
        bus=EventBus(),
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        recall_engine=_FakeRecallEngine(),
        app_studio=_FakeAppStudio(),
        goal_planner=_FakeGoalPlanner(),
        telemetry_engine=_FakeTelemetryEngine(),
        remote_bridge=_FakeRemoteBridge(),
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    return build_workbench_app(wctx), mem


def test_v8_singularity_rest_and_mobile_pwa(tmp_path: Path) -> None:
    app, mem = _make_v8_app(tmp_path)
    try:
        client = TestClient(app)

        # Photographic Recall
        sn = client.post("/api/recall/snapshot", json={"kind": "terminal", "content": "pytest green 750 passed"})
        assert sn.status_code == 200 and sn.json()["ok"] is True
        tl = client.get("/api/recall/timeline")
        assert tl.status_code == 200 and len(tl.json()["snapshots"]) >= 3
        sr = client.get("/api/recall/search", params={"q": "Singularity"})
        assert sr.status_code == 200 and len(sr.json()["results"]) >= 1
        cb = client.get("/api/recall/clipboard")
        assert cb.status_code == 200 and len(cb.json()["items"]) >= 1
        sm = client.get("/api/recall/summary")
        assert sm.status_code == 200 and sm.json()["summary"]["total_snapshots"] >= 3

        # App Studio
        apps = client.get("/api/apps")
        assert apps.status_code == 200 and len(apps.json()["apps"]) == 1
        pub = client.post(
            "/api/apps",
            json={"slug": "calc_mini", "title": "Quick Calc", "html_code": "<!doctype html><html><body>Calc</body></html>"},
        )
        assert pub.status_code == 200
        st_put = client.put("/api/apps/calc_mini/state", json={"state": {"val": 42}})
        assert st_put.status_code == 200 and st_put.json()["state"]["val"] == 42
        st_get = client.get("/api/apps/calc_mini/state")
        assert st_get.status_code == 200 and st_get.json()["state"]["val"] == 42
        app_del = client.delete("/api/apps/calc_mini")
        assert app_del.status_code == 200 and app_del.json()["ok"] is True

        # Goal Planner
        pl_new = client.post("/api/plans", json={"goal": "Launch v8", "title": "v8 Launch"})
        assert pl_new.status_code == 200
        pid = pl_new.json()["plan"]["id"]
        pl_act = client.post(f"/api/plans/{pid}/tasks/t1/action", json={"action": "skip"})
        assert pl_act.status_code == 200
        pl_ex = client.post(f"/api/plans/{pid}/execute", json={"max_parallel": 2})
        assert pl_ex.status_code == 200 and pl_ex.json()["plan"]["status"] == "completed"
        pl_del = client.delete(f"/api/plans/{pid}")
        assert pl_del.status_code == 200 and pl_del.json()["ok"] is True

        # Telemetry
        an = client.get("/api/telemetry/analytics")
        assert an.status_code == 200 and an.json()["analytics"]["total_turns"] == 42
        rc = client.post("/api/telemetry/recommend", json={"text": "Debug python async lock"})
        assert rc.status_code == 200 and rc.json()["recommendation"]["recommended_provider"] == "gemini"

        # Remote Bridge & Mobile Companion PWA
        ri = client.get("/api/remote/info")
        assert ri.status_code == 200 and "<svg" in ri.json()["info"]["qr_svg"]
        rcfg = client.post("/api/remote/config", json={"discord_webhook_url": "https://discord.test/wh"})
        assert rcfg.status_code == 200 and rcfg.json()["info"]["discord_configured"] is True
        rn = client.post("/api/remote/notify", json={"title": "Test", "message": "Hi"})
        assert rn.status_code == 200 and rn.json()["ok"] is True

        mob = client.get("/mobile")
        assert mob.status_code == 200
        assert "Kiri Mobile Remote" in mob.text
        assert "/api/chat/send" in mob.text
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_v8_playwright_singularity_smoke(tmp_path: Path) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist not built")

    from playwright.async_api import async_playwright

    ws_dir = tmp_path / "ws_v8_ui"
    ws_dir.mkdir(parents=True, exist_ok=True)
    mem = MemoryStore(db_path=tmp_path / "v8_smoke.db", embedder=HashingEmbedder())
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
            logger=logging.getLogger("test.v8.ws"),
            state=state,
            memory=mem,
        )
    )

    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        recall_engine=_FakeRecallEngine(),
        app_studio=_FakeAppStudio(),
        goal_planner=_FakeGoalPlanner(),
        telemetry_engine=_FakeTelemetryEngine(),
        remote_bridge=_FakeRemoteBridge(),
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

            # 1. Capabilities -> App Studio (with live pre-seeded mini-app iframe)
            await page.get_by_role("button", name="Capabilities").first.click()
            await page.get_by_role("button", name="App Studio").click()
            await page.wait_for_selector("text=Regex & JSON Studio", timeout=5000)
            await page.wait_for_selector('iframe[aria-label="Live Mini-App Regex & JSON Studio"]', timeout=5000)

            # 2. Memory -> Photographic Recall tab
            await page.get_by_role("button", name="Memory").first.click()
            await page.get_by_role("button", name="Photographic Recall").click()
            await page.wait_for_selector('[aria-label="Search photographic recall"]', timeout=5000)
            await page.wait_for_selector("text=Clipboard Vault", timeout=5000)

            # 3. Runs -> Goal Plans & Analytics tabs
            await page.get_by_role("button", name="Runs").first.click()
            await page.get_by_role("button", name="Goal Plans").click()
            await page.wait_for_selector("text=Ship Kiri v8 Singularity", timeout=5000)
            await page.get_by_role("button", name="Analytics").click()
            await page.wait_for_selector('svg[aria-label="Provider Latency Bar Chart"]', timeout=5000)

            # 4. SettingsModal -> Remote & Mobile QR tab
            await page.keyboard.press("Control+,")
            settings_dlg = page.locator('[role="dialog"][aria-label="Settings and Studio"]')
            await settings_dlg.wait_for(state="visible", timeout=4000)
            await settings_dlg.get_by_role("button", name="Remote & Mobile").click()
            await page.wait_for_selector('[aria-label="Mobile Remote QR Code"] svg', timeout=5000)
            await page.keyboard.press("Escape")

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx: {server_5xx}"
    finally:
        await server.stop()
        await ws_reaction.stop()
        mem.close()
