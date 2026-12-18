from __future__ import annotations

import base64
import io
import json
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from core.automations import AutomationEngine, cron_matches, register_automation_tools
from core.bus import EventBus
from core.memory import MemoryStore
from core.skills import SkillManager, register_skill_tools
from core.tools.admin_tools import register_admin_tools
from core.tools.doc_media_tools import register_doc_media_tools
from core.tools.gui_tools import register_gui_tools
from core.tools.mcp_client import MCP_PRESET_CATALOG, MCPClientManager
from core.tools.registry import ToolContext, ToolRegistry
from core.tools.web_tools import register_web_and_browser_tools
from core.vision_som import UIAElement, get_last_som_element, render_som_overlay, set_last_som_elements


def test_pack1_som_overlay_and_lookup() -> None:
    img = Image.new("RGB", (320, 200), color=(20, 25, 35))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    elements = [
        UIAElement(som_id=1, name="Save", control_type="Button", automation_id="btnSave", x=40, y=50, width=80, height=30),
        UIAElement(som_id=2, name="Search", control_type="Edit", automation_id="txtSearch", x=140, y=50, width=120, height=28),
    ]
    set_last_som_elements(elements)
    assert get_last_som_element(1) is not None
    assert get_last_som_element(1).center_x == 80
    b64 = render_som_overlay(buf.getvalue(), elements)
    decoded = Image.open(io.BytesIO(base64.b64decode(b64)))
    assert decoded.size == (320, 200)

    reg = ToolRegistry()
    register_gui_tools(reg)
    names = {s.name for s in reg.list_specs()}
    assert {"gui_find_elements", "gui_click_element", "gui_set_value", "gui_annotated_screenshot"}.issubset(names)


@pytest.mark.asyncio
async def test_pack2_browser_playwright_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = ToolRegistry()
    register_web_and_browser_tools(reg)
    names = {s.name for s in reg.list_specs()}
    assert {"browser_scroll", "browser_screenshot", "browser_wait"}.issubset(names)

    class _FakePW:
        async def navigate(self, url: str) -> dict:
            return {"ok": True, "url": url, "title": "Example", "backend": "playwright"}

    import core.tools.browser_playwright as bp

    monkeypatch.setattr(bp, "get_playwright_controller", lambda: _FakePW())
    res = await reg.execute("browser_navigate", {"tab_id": None, "url": "https://example.com"}, ToolContext())
    assert res.ok
    data = json.loads(res.output)
    assert data["backend"] == "playwright"
    assert data["url"] == "https://example.com"


@pytest.mark.asyncio
async def test_pack3_admin_tools() -> None:
    reg = ToolRegistry()
    register_admin_tools(reg)
    ctx = ToolContext()

    r_ports = await reg.execute("port_process_doctor", {"action": "list_ports", "port": None, "pid": None}, ctx)
    assert r_ports.ok
    assert json.loads(r_ports.output)["ok"] is True

    r_net = await reg.execute("system_admin", {"action": "network_info", "target": None}, ctx)
    assert r_net.ok
    assert json.loads(r_net.output)["hostname"]

    # Protected PID 4 cannot be killed
    r_prot = await reg.execute("port_process_doctor", {"action": "kill_pid", "port": None, "pid": 4}, ctx)
    assert not r_prot.ok


@pytest.mark.asyncio
async def test_pack4_docs_media_and_fs_organize(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_doc_media_tools(reg)
    ctx = ToolContext()

    # PDF create & read
    pdf_p = tmp_path / "sample.pdf"
    assert (await reg.execute("doc_create", {"path": str(pdf_p), "kind": "pdf", "content": "Hello Kiri PDF", "rows": None}, ctx)).ok
    r_pdf = await reg.execute("doc_read", {"path": str(pdf_p)}, ctx)
    assert r_pdf.ok and "Hello Kiri PDF" in json.loads(r_pdf.output)["text"]

    # DOCX create & read
    docx_p = tmp_path / "sample.docx"
    assert (await reg.execute("doc_create", {"path": str(docx_p), "kind": "docx", "content": "Kiri Docx Line", "rows": None}, ctx)).ok
    r_docx = await reg.execute("doc_read", {"path": str(docx_p)}, ctx)
    assert r_docx.ok and "Kiri Docx Line" in json.loads(r_docx.output)["text"]

    # XLSX create & read
    xlsx_p = tmp_path / "sample.xlsx"
    assert (await reg.execute("doc_create", {"path": str(xlsx_p), "kind": "xlsx", "content": "", "rows": [["Name", "Score"], ["Kiri", "100"]]}, ctx)).ok
    r_xlsx = await reg.execute("doc_read", {"path": str(xlsx_p)}, ctx)
    assert r_xlsx.ok and "Kiri" in r_xlsx.output

    # Image resize
    img_p = tmp_path / "pic.png"
    Image.new("RGB", (200, 100), color=(100, 150, 200)).save(img_p)
    out_p = tmp_path / "pic_small.jpg"
    r_img = await reg.execute(
        "media_image_op",
        {"path": str(img_p), "op": "resize", "output_path": str(out_p), "width": 100, "height": 50, "quality": 85, "rotate_deg": None},
        ctx,
    )
    assert r_img.ok and out_p.is_file()

    # fs_organize preview -> apply -> undo
    org_dir = tmp_path / "messy"
    org_dir.mkdir()
    (org_dir / "notes.md").write_text("hi", encoding="utf-8")
    (org_dir / "photo.png").write_bytes(img_p.read_bytes())

    r_prev = await reg.execute("fs_organize", {"directory": str(org_dir), "mode": "preview", "manifest_id": None}, ctx)
    assert r_prev.ok and json.loads(r_prev.output)["count"] == 2

    r_apply = await reg.execute("fs_organize", {"directory": str(org_dir), "mode": "apply", "manifest_id": None}, ctx)
    assert r_apply.ok
    mid = json.loads(r_apply.output)["manifest_id"]
    assert (org_dir / "Documents" / "notes.md").is_file()
    assert (org_dir / "Images" / "photo.png").is_file()

    r_undo = await reg.execute("fs_organize", {"directory": str(org_dir), "mode": "undo", "manifest_id": mid}, ctx)
    assert r_undo.ok
    assert (org_dir / "notes.md").is_file()
    assert (org_dir / "photo.png").is_file()


@pytest.mark.asyncio
async def test_pack5_automations_skills_and_mcp_presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cron_matches("30 9 * * *", datetime(2026, 6, 15, 9, 30)) is True
    assert cron_matches("30 9 * * *", datetime(2026, 6, 15, 10, 30)) is False
    assert cron_matches("*/15 * * * *", datetime(2026, 6, 15, 10, 45)) is True

    mem = MemoryStore(tmp_path / "auto.db")
    mem.initialize()
    bus = EventBus()
    eng = AutomationEngine(memory=mem, bus=bus)
    sk_mgr = SkillManager(root_dir=tmp_path / "skills")
    reg = ToolRegistry()
    register_automation_tools(reg)
    register_skill_tools(reg)
    ctx = ToolContext(memory=mem, bus=bus, automation_engine=eng, skill_manager=sk_mgr)

    r_ac = await reg.execute(
        "automation_create",
        {"name": "Daily Standup", "trigger_type": "cron", "trigger_config": {"expr": "0 9 * * *"}, "action_prompt": "Summarize git log", "enabled": True},
        ctx,
    )
    assert r_ac.ok
    aid = json.loads(r_ac.output)["automation"]["id"]
    fired = await eng.evaluate_cron(datetime(2026, 6, 15, 9, 0))
    assert aid in fired

    # Skills CRUD + prompt summary
    r_sc = await reg.execute(
        "skill_create",
        {"name": "Deploy API", "description": "Deploy backend cleanly", "instructions": "1. Run pytest\n2. Push tag", "triggers": ["deploy"]},
        ctx,
    )
    assert r_sc.ok
    assert "deploy-api" in sk_mgr.build_prompt_summary()
    assert (await reg.execute("skill_read", {"slug": "deploy-api"}, ctx)).ok
    assert (await reg.execute("skill_delete", {"slug": "deploy-api"}, ctx)).ok

    # MCP presets install/remove (redirect json path to tmp_path)
    assert len(MCP_PRESET_CATALOG) >= 5
    mcp = MCPClientManager([])
    monkeypatch.setattr(mcp, "_servers_json_path", lambda: tmp_path / "mcp_servers.json")
    entry = mcp.install_preset("fetch")
    assert entry["name"] == "fetch"
    assert any(s["name"] == "fetch" for s in mcp.list_servers())
    assert mcp.remove_server("fetch") is True
    mem.close()
