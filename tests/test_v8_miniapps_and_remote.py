from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.bus import EventBus
from core.miniapps import AppStudioEngine, register_miniapp_tools
from core.remote_bridge import RemoteBridgeEngine, register_remote_tools
from core.tools.registry import ToolContext, ToolRegistry


# ---------------------------------------------------------------------------
# 1. AppStudioEngine: Builtin Seeding, Shim Injection, State Persistence, Tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_app_studio_builtins_publish_shim_state_and_tools(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    published_events: list[dict[str, Any]] = []
    bus.subscribe("miniapp.published", lambda ev: published_events.append(dict(ev.payload)))

    apps_dir = tmp_path / "miniapps"
    engine = AppStudioEngine(apps_dir=apps_dir, bus=bus)
    reg = ToolRegistry()
    register_miniapp_tools(reg, engine)
    ctx = ToolContext(registry=reg, bus=bus)

    # 1) 3 built-in mini-apps auto-seeded with window.kiriAppState shim
    apps = engine.list_apps()
    slugs = {a["slug"] for a in apps}
    assert {"regex_json_studio", "deep_work_timer", "command_scratchpad"}.issubset(slugs)
    rx_app = engine.get_app("regex_json_studio")
    assert rx_app is not None
    assert "window.kiriAppState" in rx_app["html"]

    # 2) Publish custom mini-app via app_studio_publish tool
    r_pub = await reg.execute(
        "app_studio_publish",
        {
            "slug": "unit_converter",
            "title": "Unit Converter",
            "html_code": "<!DOCTYPE html><html><head><title>Conv</title></head><body><h1>Units</h1></body></html>",
            "description": "Fast unit conversion",
            "category": "Utility",
            "initial_state": {"last_unit": "km"},
        },
        ctx,
    )
    assert r_pub.ok, r_pub.output
    custom = engine.get_app("unit_converter")
    assert custom is not None
    assert "window.kiriAppState" in custom["html"]
    assert custom["state"] == {"last_unit": "km"}

    # 3) Update state via app_studio_manage & verify persistence across fresh AppStudioEngine reload
    r_set = await reg.execute(
        "app_studio_manage",
        {"action": "set_state", "slug": "unit_converter", "state": {"last_unit": "miles", "count": 4}},
        ctx,
    )
    assert r_set.ok
    engine2 = AppStudioEngine(apps_dir=apps_dir)
    assert engine2.get_state("unit_converter") == {"last_unit": "miles", "count": 4}

    r_get = await reg.execute("app_studio_manage", {"action": "get_state", "slug": "unit_converter"}, ctx)
    assert r_get.ok and json.loads(r_get.output)["state"]["count"] == 4

    # 4) Delete custom app cleanly
    r_del = await reg.execute("app_studio_manage", {"action": "delete", "slug": "unit_converter"}, ctx)
    assert r_del.ok
    assert engine.get_app("unit_converter") is None

    await bus.drain()
    assert any(ev.get("slug") == "unit_converter" for ev in published_events)
    await bus.shutdown()


# ---------------------------------------------------------------------------
# 2. RemoteBridgeEngine: Pairing, QR SVG, Discord/Telegram Relay, Auth Filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_bridge_pairing_discord_telegram_and_tools(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    sent_events: list[dict[str, Any]] = []
    bus.subscribe("remote.notification.sent", lambda ev: sent_events.append(dict(ev.payload)))

    cfg_path = tmp_path / "remote_bridge.json"
    eng = RemoteBridgeEngine(config_path=cfg_path, bus=bus)
    reg = ToolRegistry()
    register_remote_tools(reg, eng)
    ctx = ToolContext(registry=reg, bus=bus)

    # 1) Pairing info + constant-time token verify + SVG QR + masked secrets
    info = eng.get_remote_info(port=8768)
    assert info["pairing_token"]
    assert f":8768/mobile?token={info['pairing_token']}" in info["mobile_url"]
    assert info["qr_svg"].startswith("<svg ") and "</svg>" in info["qr_svg"]
    assert eng.verify_token(info["pairing_token"]) is True
    assert eng.verify_token("wrong-token") is False

    eng.configure(
        telegram_bot_token="123456:SECRET_TG_BOT_TOKEN_XYZ",
        telegram_allowed_chat_ids=["777001"],
        discord_webhook_url="https://discord.com/api/webhooks/999/SECRET_WEBHOOK_TOKEN",
    )
    info2 = eng.get_remote_info()
    assert info2["telegram_configured"] is True
    assert info2["discord_configured"] is True
    assert "SECRET_TG_BOT_TOKEN_XYZ" not in json.dumps(info2)
    assert "SECRET_WEBHOOK_TOKEN" not in json.dumps(info2)

    # 2) Mocked httpx transport for Discord embed POST, Telegram sendMessage, and getUpdates filtering
    recorded_reqs: list[tuple[str, str, Any]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded_reqs.append((request.method, url_str, body))
        if "getUpdates" in url_str:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 101,
                            "message": {"chat": {"id": 999999}, "from": {"username": "stranger"}, "text": "hack"},
                        },
                        {
                            "update_id": 102,
                            "message": {"chat": {"id": 777001}, "from": {"username": "owner"}, "text": "status report"},
                        },
                    ],
                },
            )
        if "discord.com/api/webhooks" in url_str:
            return httpx.Response(204)
        if "sendMessage" in url_str:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)) as client:
        # Notify all -> relays to both Discord embed & Telegram chat 777001
        res_all = await eng.notify_all("Build Green", "All 100 tests passed.", level="success", http_client=client)
        assert res_all["ok"] is True
        assert res_all["delivered"] == 2
        assert any("discord.com/api/webhooks" in u and b["embeds"][0]["title"] == "Build Green" for _, u, b in recorded_reqs)
        assert any("sendMessage" in u and b["chat_id"] == "777001" for _, u, b in recorded_reqs)

        # Incoming Telegram polling dispatches ONLY authorized chat_id 777001 (filters out 999999!)
        received_msgs: list[dict[str, Any]] = []
        count = await eng.poll_telegram_once(lambda m: received_msgs.append(m), http_client=client)
        assert count == 1
        assert len(received_msgs) == 1
        assert received_msgs[0]["chat_id"] == "777001"
        assert received_msgs[0]["text"] == "status report"

    # 3) Tool checks: remote_status & remote_notify (with unconfigured fallback returning ok when 0 channels)
    r_st = await reg.execute("remote_status", {"port": 8768}, ctx)
    assert r_st.ok
    st_data = json.loads(r_st.output)
    assert st_data["telegram_configured"] is True
    assert st_data["has_qr_svg"] is True

    await bus.drain()
    assert len(sent_events) == 1
    await bus.shutdown()
