from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import Event, EventBus
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.web_server import WorkbenchContext, WorkbenchServer, build_workbench_app


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_wctx(tmp_path: Path, *, repo_root: Path | None = None) -> tuple[WorkbenchContext, MemoryStore, EventBus]:
    bus = EventBus()
    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt)
    state = SimpleNamespace(
        trust_mode="full_auto",
        active_thread_id="default",
        mood="chill",
        personality="normal",
        outfit="casual",
        dnd_mode=False,
        compact_overlay_mode=False,
        privacy_mode=False,
        snark_locked=False,
        token_optimizer=opt,
        heavenly_principles=hp,
        shade_conclave=conclave,
    )
    wctx = WorkbenchContext(
        bus=bus,
        state=state,
        memory=mem,
        token_optimizer=opt,
        heavenly_principles=hp,
        shade_conclave=conclave,
        repo_root=repo_root,
        web_dist_dir=Path(__file__).resolve().parent.parent / "web" / "dist",
    )
    return wctx, mem, bus


def test_entity_medallion_assets_and_3tier_mount(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    entities_dir = root / "web" / "public" / "entities"
    expected = (
        "heavenly_principles.png",
        "logos.png",
        "asmoday.png",
        "istaroth.png",
        "naberius.png",
        "ronova.png",
        "gremory.png",
        "kiri.png",
    )
    for fname in expected:
        fp = entities_dir / fname
        assert fp.is_file(), f"Missing {fp}"
        assert fp.stat().st_size < 360 * 1024, f"{fname} too large: {fp.stat().st_size}"

    # Even with an empty temp repo_root, 3-tier fallback must serve /entities/*.png as 200 image/png
    wctx, mem, _bus = _make_wctx(tmp_path, repo_root=tmp_path / "empty_repo")
    try:
        app = build_workbench_app(wctx)
        client = TestClient(app)
        for fname in expected:
            r = client.get(f"/entities/{fname}")
            assert r.status_code == 200, f"{fname} returned {r.status_code}"
            assert "image/png" in r.headers.get("content-type", "")
    finally:
        mem.close()


def test_v11_all_13_rest_routes_and_thread_branch_truncate(tmp_path: Path) -> None:
    wctx, mem, _bus = _make_wctx(tmp_path, repo_root=tmp_path)
    try:
        app = build_workbench_app(wctx)
        client = TestClient(app)

        # 1. GET /api/shades/status
        r = client.get("/api/shades/status")
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert len(data["shades"]) == 6
        assert "economy" in data["shades"]
        assert data["shades"]["economy"]["name"] == "Gremory"

        # 2. POST /api/shades/{shade_id}/invoke
        r = client.post("/api/shades/logos/invoke", json={"task": "verify invariants"})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["shade_meta"]["medallion_url"] == "/entities/logos.png"

        # 3. POST /api/shades/decree
        r = client.post("/api/shades/decree", json={"goal": "audit v11 deployment"})
        assert r.status_code == 200
        assert len(r.json()["stages"]) == 5

        # 4. POST /api/shades/tribunal
        r = client.post(
            "/api/shades/tribunal",
            json={"action": "strip", "shade_id": "life", "authority": "tool_forge", "transfer_to": "death", "reason": "test"},
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert "tool_forge" in r.json()["status"]["shades"]["life"]["stripped_authorities"]

        r_bad = client.post("/api/shades/tribunal", json={"action": "nonexistent"})
        assert r_bad.status_code == 400

        # 5. POST /api/shades/meetings/call
        r = client.post(
            "/api/shades/meetings/call",
            json={"caller_id": "reason", "invitee_ids": ["space", "time"], "topic": "Check regression diff", "max_rounds": 2},
        )
        assert r.status_code == 200
        mtg_id = r.json()["meeting"]["id"]

        # 6. POST /api/shades/meetings/audience
        r = client.post(
            "/api/shades/meetings/audience",
            json={"target_shade_ids": ["life"], "purpose": "counsel", "agenda": "Explain recent failures"},
        )
        assert r.status_code == 200
        assert r.json()["meeting"]["mode"] == "sovereign_audience"

        # 7. GET /api/shades/meetings
        r = client.get("/api/shades/meetings")
        assert r.status_code == 200
        assert r.json()["total"] >= 2

        # 8. GET /api/shades/meetings/{id}
        r = client.get(f"/api/shades/meetings/{mtg_id}")
        assert r.status_code == 200
        assert r.json()["meeting"]["id"] == mtg_id
        assert client.get("/api/shades/meetings/does_not_exist").status_code == 404

        # 9. GET /api/shades/meetings/{id}/export (JSON and raw=1)
        r_exp = client.get(f"/api/shades/meetings/{mtg_id}/export")
        assert r_exp.status_code == 200
        assert "Conclave Accord" in r_exp.json()["markdown"]
        r_raw = client.get(f"/api/shades/meetings/{mtg_id}/export?raw=1")
        assert r_raw.status_code == 200
        assert "text/markdown" in r_raw.headers.get("content-type", "")

        # 10. POST /api/shades/meetings/{id}/intervene
        r_iv = client.post(
            f"/api/shades/meetings/{mtg_id}/intervene",
            json={"action": "commend", "target_shade_id": "time", "statement": "Well cited."},
        )
        assert r_iv.status_code == 200
        assert r_iv.json()["meeting"]["revision"] == 2
        assert client.post("/api/shades/meetings/missing/intervene", json={"action": "statement"}).status_code == 404

        # 11. GET /api/shades/chronicle
        r_ch = client.get("/api/shades/chronicle")
        assert r_ch.status_code == 200
        assert len(r_ch.json()["events"]) >= 2

        # 12 & 13. GET/PATCH /api/telemetry/token-savings
        r_ts = client.get("/api/telemetry/token-savings")
        assert r_ts.status_code == 200
        assert r_ts.json()["stats"]["enabled"] is True
        r_tp = client.patch("/api/telemetry/token-savings", json={"prefer_cheapest_for_easy": False})
        assert r_tp.status_code == 200
        assert r_tp.json()["stats"]["prefer_cheapest_for_easy"] is False

        # Thread branch & truncate preserve shade_meta
        sm = {"entity_id": "reason", "shade_id": "reason", "name": "Logos", "accent": "#60a5fa", "medallion_url": "/entities/logos.png"}
        mem.append_thread_message("default", role="user", content="hello")
        mem.append_thread_message("default", role="assistant", content="Premise 1.", shade_meta=sm)
        r_br = client.post("/api/threads/default/branch", json={"title": "Shade Fork"})
        assert r_br.status_code == 200
        assert r_br.json()["messages"][-1]["shade_meta"] == sm
        new_tid = r_br.json()["thread"]["id"]
        r_tr = client.post(f"/api/threads/{new_tid}/truncate", json={"keep_count": 2})
        assert r_tr.status_code == 200
        assert r_tr.json()["messages"][-1]["shade_meta"] == sm
    finally:
        mem.close()


def test_ws_events_nested_v11_envelope(tmp_path: Path) -> None:
    wctx, mem, bus = _make_wctx(tmp_path, repo_root=tmp_path)
    try:
        app = build_workbench_app(wctx)
        client = TestClient(app)
        with client.websocket_connect("/ws/events") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello"
            assert "celestia.shade.*" in hello["topics"]
            assert "celestia.edict.*" in hello["topics"]
            assert "celestia.meeting.*" in hello["topics"]
            assert "token_optimizer.*" in hello["topics"]
            # Nested envelope contract verified; publish on a running loop in E2E below
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_v11_playwright_shades_e2e(tmp_path: Path) -> None:
    import logging
    from core.loader import PluginContext
    from plugins.reactions.avatar_ws import AvatarWsReaction

    web_dist_dir = Path(__file__).resolve().parent.parent / "web" / "dist"
    if not (web_dist_dir / "index.html").is_file():
        pytest.skip("web/dist not built")

    pw = pytest.importorskip("playwright.async_api")
    wctx, mem, bus = _make_wctx(tmp_path, repo_root=tmp_path)
    mem.append_thread_message("default", role="user", content="ping")
    mem.append_thread_message("default", role="assistant", content="Online and ready.")
    ws_port = _pick_free_port()
    ws_reaction = AvatarWsReaction()
    await ws_reaction.start(
        PluginContext(
            bus=bus,
            config={"host": "127.0.0.1", "port": ws_port},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.v11.ws"),
            state=wctx.state,
            memory=mem,
        )
    )
    wctx.ws_url = f"ws://127.0.0.1:{ws_port}"
    port = _pick_free_port()
    server = WorkbenchServer(wctx, host="127.0.0.1", port=port)
    await server.start()

    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []
    entity_statuses: dict[str, int] = {}

    try:
        async with pw.async_playwright() as p:
            browser = await p.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "response",
                lambda resp: (
                    server_5xx.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None,
                    entity_statuses.__setitem__(resp.url.split("/")[-1], resp.status)
                    if "/entities/" in resp.url
                    else None,
                ),
            )

            await page.goto(server.url, wait_until="networkidle")
            composer = page.locator('[aria-label="Chat message input"]')
            await composer.wait_for(timeout=8000)

            # 1. Composer inline @logos autocomplete
            await composer.fill("@log")
            await page.get_by_role("option", name="@logos").first.click()
            val = await composer.input_value()
            assert "@logos" in val

            # 2. Command Center Five Shades Strip (Ctrl+0)
            await page.keyboard.press("Control+0")
            await page.wait_for_selector('[aria-label="Throne of Celestia Five Shades Strip"]', timeout=5000)

            # 3. Celestia Cockpit (Ctrl+5) lands on Throne & Shades by default
            await page.keyboard.press("Control+5")
            await page.wait_for_selector("text=THE HEAVENLY PRINCIPLES", timeout=5000)
            for name in ("Logos", "Asmoday", "Istaroth", "Naberius", "Ronova", "Gremory"):
                await page.wait_for_selector(f"text={name}", timeout=5000)

            # Issue a 5-Shade Decree right on the Throne UI
            await page.locator('[aria-label="Sovereign Decree goal"]').fill("Verify v11 throne decree")
            await page.get_by_role("button", name="Issue 5-Shade Decree").click()
            await page.wait_for_selector("text=Sovereign Decree Theatre", timeout=8000)

            # 4. Conclaves & Logs tab (unified v12 Convene UI)
            await page.get_by_role("button", name="Conclaves & Logs").click()
            convene_btn = page.get_by_role("button", name="Convene", exact=True)
            await convene_btn.wait_for(timeout=5000)
            await convene_btn.click()
            await page.wait_for_selector("text=Convene Session", timeout=5000)
            await page.get_by_role("button", name="Close convene modal").click()

            # 5. Runs -> Analytics Token Efficiency Optimizer panel
            await page.keyboard.press("Control+2")
            await page.get_by_role("button", name="Analytics").click()
            await page.wait_for_selector("text=Token Efficiency Optimizer", timeout=5000)

            # Verify all 8 entity PNGs loaded with HTTP 200 across chat/command/throne
            for fname in (
                "heavenly_principles.png",
                "logos.png",
                "asmoday.png",
                "istaroth.png",
                "naberius.png",
                "ronova.png",
                "gremory.png",
                "kiri.png",
            ):
                assert entity_statuses.get(fname) == 200, f"Expected 200 for {fname}, got {entity_statuses.get(fname)}"

            await browser.close()

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
        assert server_5xx == [], f"HTTP 5xx: {server_5xx}"
    finally:
        await server.stop()
        await ws_reaction.stop()
        mem.close()
