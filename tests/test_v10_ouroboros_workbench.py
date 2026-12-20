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


class _FakeImmuneSystem:
    def __init__(self) -> None:
        self._healed = 1
        self._incidents: list[dict[str, Any]] = [
            {"action": "wal_checkpoint", "summary": "Checkpointed bloated WAL on memory.db"}
        ]

    def get_status(self) -> dict[str, Any]:
        return {
            "health_score": 98,
            "status": "healthy",
            "total_healed": self._healed,
            "recent_incidents": list(self._incidents),
            "error_clusters": [],
        }

    def auto_heal(self, **_: Any) -> dict[str, Any]:
        self._healed += 1
        self._incidents.insert(0, {"action": "tmp_prune", "summary": "Cleaned stale temporary files"})
        return {"healed_count": 1, "actions": ["tmp_prune"], "health_after": 100}


class _FakeGovernor:
    def __init__(self) -> None:
        self.mode = "balanced"
        self.daily_budget_usd = 5.0

    def configure(self, *, mode: str | None = None, daily_budget_usd: float | None = None) -> dict[str, Any]:
        if mode is not None:
            self.mode = mode
        if daily_budget_usd is not None:
            self.daily_budget_usd = daily_budget_usd
        return self.get_status()

    def get_status(self, *, telemetry_engine: Any = None) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "daily_budget_usd": self.daily_budget_usd,
            "daily_spend_usd": 0.42,
            "cache_hits": 14,
            "cache_misses": 3,
            "est_usd_saved": 0.128,
            "survival_active": self.mode == "survival_offline",
        }


class _FakeSentinel:
    def __init__(self) -> None:
        self._runs: list[dict[str, Any]] = [
            {
                "run_id": "sen_1",
                "score": 96.0,
                "delta_score": 2.0,
                "regression_detected": False,
                "passed": 6,
                "total": 6,
                "probes": [
                    {"name": "memory_recall", "ok": True},
                    {"name": "experience_graph", "ok": True},
                    {"name": "prompt_evolver", "ok": True},
                    {"name": "tool_registry", "ok": True},
                    {"name": "immune_health", "ok": True},
                    {"name": "python_sandbox", "ok": True},
                ],
                "ts": "2026-12-20T07:45:00Z",
            }
        ]

    def run_suite(self, **_: Any) -> dict[str, Any]:
        nxt = {
            **self._runs[0],
            "run_id": f"sen_{len(self._runs) + 1}",
            "score": 98.0,
            "delta_score": 2.0,
        }
        self._runs.insert(0, nxt)
        return nxt

    def get_history(self, *, limit: int = 25) -> dict[str, Any]:
        runs = self._runs[:limit]
        return {
            "latest": runs[0] if runs else None,
            "trend": [{"run_id": r["run_id"], "score": r["score"], "passed": r["passed"], "total": r["total"], "ts": r["ts"]} for r in reversed(runs)],
            "runs": runs,
        }


class _FakeOuroborosEngine:
    def __init__(self) -> None:
        self.enabled = True
        self.cadence_s = 1800.0
        self._cycles: list[dict[str, Any]] = []
        self._cum = {"facts_linked": 4, "domains_evolved": 2, "skills_synthesized": 1, "issues_healed": 1}

    async def run_cycle(self, *, trigger: str = "manual", workspace_path: str | None = None) -> dict[str, Any]:
        cid = len(self._cycles) + 1
        self._cum["facts_linked"] += 2
        self._cum["domains_evolved"] += 1
        row = {"cycle_id": cid, "trigger": trigger, "status": "completed", "workspace": workspace_path or ""}
        self._cycles.insert(0, row)
        return row

    def configure(self, *, enabled: bool | None = None, cadence_s: float | None = None) -> dict[str, Any]:
        if enabled is not None:
            self.enabled = enabled
        if cadence_s is not None:
            self.cadence_s = cadence_s
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "running": False,
            "cadence_s": self.cadence_s,
            "total_cycles": len(self._cycles),
            "last_cycle": self._cycles[0] if self._cycles else None,
            "recent_cycles": self._cycles[:10],
            "cumulative": dict(self._cum),
        }


def _make_v10_app(tmp_path: Path) -> tuple[Any, MemoryStore]:
    ws_dir = tmp_path / "v10_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    mem = MemoryStore(db_path=tmp_path / "kiri_v10.db", embedder=HashingEmbedder())
    mem.initialize()
    state = CompanionState()
    state.active_workspace_path = str(ws_dir)
    wctx = WorkbenchContext(
        bus=EventBus(),
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        immune_system=_FakeImmuneSystem(),
        ouroboros_engine=_FakeOuroborosEngine(),
        compute_governor=_FakeGovernor(),
        capability_sentinel=_FakeSentinel(),
        web_dist_dir=WEB_DIST_DIR,
        repo_root=ws_dir,
    )
    return build_workbench_app(wctx), mem


def test_v10_ouroboros_rest_endpoints(tmp_path: Path) -> None:
    app, mem = _make_v10_app(tmp_path)
    try:
        client = TestClient(app)

        ov = client.get("/api/ouroboros/overview")
        assert ov.status_code == 200
        d = ov.json()
        assert d["ok"] is True
        assert d["immune"]["health_score"] == 98
        assert d["governor"]["mode"] == "balanced"
        assert d["sentinel"]["latest"]["score"] == 96.0

        cyc = client.post("/api/ouroboros/cycle", json={"trigger": "manual"})
        assert cyc.status_code == 200 and cyc.json()["cycle"]["status"] == "completed"

        ocfg = client.patch("/api/ouroboros/config", json={"enabled": False, "cadence_s": 900})
        assert ocfg.status_code == 200 and ocfg.json()["status"]["enabled"] is False

        ims = client.get("/api/immune/status")
        assert ims.status_code == 200 and ims.json()["status"]["health_score"] == 98
        imh = client.post("/api/immune/heal")
        assert imh.status_code == 200 and imh.json()["result"]["healed_count"] == 1

        gs = client.get("/api/governor/status")
        assert gs.status_code == 200 and gs.json()["status"]["mode"] == "balanced"
        gc = client.patch("/api/governor/config", json={"mode": "eco", "daily_budget_usd": 3.5})
        assert gc.status_code == 200 and gc.json()["status"]["mode"] == "eco"

        sr = client.post("/api/sentinel/run")
        assert sr.status_code == 200 and sr.json()["run"]["score"] == 98.0
        sh = client.get("/api/sentinel/history")
        assert sh.status_code == 200 and len(sh.json()["runs"]) == 2
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_v10_playwright_ouroboros_smoke(tmp_path: Path) -> None:
    if not (WEB_DIST_DIR / "index.html").is_file():
        pytest.skip("web/dist not built")

    from playwright.async_api import async_playwright

    ws_dir = tmp_path / "ws_v10_ui"
    ws_dir.mkdir(parents=True, exist_ok=True)
    mem = MemoryStore(db_path=tmp_path / "v10_smoke.db", embedder=HashingEmbedder())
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
            logger=logging.getLogger("test.v10.ws"),
            state=state,
            memory=mem,
        )
    )

    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        config={"uploads_dir": str(tmp_path / "uploads")},
        immune_system=_FakeImmuneSystem(),
        ouroboros_engine=_FakeOuroborosEngine(),
        compute_governor=_FakeGovernor(),
        capability_sentinel=_FakeSentinel(),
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

            # 1. Command Center -> Self-Sustaining Vitality Strip -> Open Ouroboros
            await page.keyboard.press("Control+0")
            await page.wait_for_selector('[aria-label="Self-Sustaining Vitality Strip"]', timeout=5000)
            await page.wait_for_selector("text=Health 98/100", timeout=5000)
            await page.get_by_role("button", name="Open Ouroboros").click()

            # 2. Ouroboros Vitality Cockpit actions
            await page.wait_for_selector("text=Ouroboros 4-Phase Self-Sustaining Metabolism", timeout=5000)
            await page.wait_for_selector('svg[aria-label="Sentinel IQ Trend Sparkline"]', timeout=5000)

            await page.get_by_role("button", name="Run Metabolism Cycle").click()
            await page.wait_for_selector("text=Ouroboros 4-phase metabolism cycle completed.", timeout=5000)

            await page.get_by_role("button", name="Auto-Heal Now").click()
            await page.wait_for_selector("text=Immune auto-heal complete", timeout=5000)

            await page.get_by_role("button", name="Run Sentinel Benchmark").click()
            await page.wait_for_selector("text=Capability Sentinel benchmark finished.", timeout=5000)

            # Switch Compute Governor mode to Eco
            await page.locator("button", has_text="Eco").first.click()
            await page.wait_for_selector("text=eco", timeout=4000)

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx: {server_5xx}"
    finally:
        await server.stop()
        await ws_reaction.stop()
        mem.close()
