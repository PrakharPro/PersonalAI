from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.memory import MemoryStore
from core.steward import (
    RONOVA_ACTION_TEMPLATES,
    RONOVA_DRAMA_MODIFIERS,
    RONOVA_SHADE_IDENTITY,
    StewardEngine,
    format_ronova_action_flavor,
    format_ronova_memory_prune_justification,
    format_ronova_undo_dialog,
    resolve_ronova_drama_tier,
)
from core.web_server import (
    WorkbenchContext,
    build_workbench_app,
    format_command_center_activity_event,
)

_ASTERISK_ROLEPLAY_RE = re.compile(r"\*[a-z ]{2,24}\*", re.IGNORECASE)


def test_ronova_identity_templates_zero_roleplay_and_drama_tiers() -> None:
    assert RONOVA_SHADE_IDENTITY["name"] == "Ronova"
    assert RONOVA_SHADE_IDENTITY["shade_id"] == "death"
    assert RONOVA_SHADE_IDENTITY["sigil_id"] == "eclipse_eye"
    assert RONOVA_SHADE_IDENTITY["accent"] == "#f43f5e"

    for tier, mod in RONOVA_DRAMA_MODIFIERS.items():
        assert not _ASTERISK_ROLEPLAY_RE.search(str(mod["seal"])), tier
        assert not _ASTERISK_ROLEPLAY_RE.search(str(mod["machiavellian_maxim"])), tier
    for kind, tpl in RONOVA_ACTION_TEMPLATES.items():
        for field_val in (tpl["title_tag"], tpl["machiavellian_reasoning"], tpl["undo_reprieve"], *tpl["verdicts"]):
            assert not _ASTERISK_ROLEPLAY_RE.search(str(field_val)), kind

    # Explicit overrides and aliases
    assert resolve_ronova_drama_tier("downloads_indexed", drama_override="low") == "surgical"
    assert resolve_ronova_drama_tier("downloads_indexed", drama_override="medium") == "imperious"
    assert resolve_ronova_drama_tier("downloads_indexed", drama_override="high") == "final_verdict"

    # Stakes escalation
    assert resolve_ronova_drama_tier("downloads_indexed", ring=0, count=1) == "surgical"
    assert resolve_ronova_drama_tier("quarantine_files", ring=0, count=2) == "imperious"
    assert resolve_ronova_drama_tier("quarantine_files", ring=0, count=5) == "final_verdict"
    assert resolve_ronova_drama_tier("quarantine_clutter", ring=1, bytes_reclaimed=60 * 1024 * 1024) == "final_verdict"
    assert resolve_ronova_drama_tier("reap_process", ring=1, ram_percent=91.0) == "final_verdict"
    assert resolve_ronova_drama_tier("prune_memories", ring=0, count=5) == "final_verdict"

    # Context escalation (vagus regime / error streak)
    assert resolve_ronova_drama_tier("downloads_indexed", vagus_regime="night_guardian") == "imperious"
    assert resolve_ronova_drama_tier("downloads_indexed", vagus_regime="surgical_precision") == "imperious"
    assert resolve_ronova_drama_tier("downloads_indexed", error_streak=3) == "imperious"

    # Determinism & operational token preservation & bounds
    f1 = format_ronova_action_flavor(
        "reap_process",
        base_title="Free stuck dev port :5173 (node.exe PID 9991)",
        base_summary="Orphaned headless listener holding localhost:5173.",
        ring=1,
        ram_percent=88.0,
        target_label=":5173",
        undoable=False,
        seed="port:5173",
    )
    f2 = format_ronova_action_flavor(
        "reap_process",
        base_title="Free stuck dev port :5173 (node.exe PID 9991)",
        base_summary="Orphaned headless listener holding localhost:5173.",
        ring=1,
        ram_percent=88.0,
        target_label=":5173",
        undoable=False,
        seed="port:5173",
    )
    assert f1 == f2
    assert f1["drama_tier"] == "final_verdict"
    assert "Ronova" in f1["title"]
    assert ":5173" in f1["title"]
    assert "PID 9991" in f1["title"]
    assert len(f1["title"]) <= 140
    assert len(f1["summary"]) <= 235
    assert f1["undo_dialog"] == ""

    f_undo = format_ronova_action_flavor(
        "quarantine_files",
        base_title="Quarantined 2 clutter file(s)",
        base_summary="Batch q_1234",
        count=2,
        undoable=True,
    )
    assert "stay of execution" in f_undo["undo_dialog"].lower()
    assert "exhumed" in f_undo["undo_dialog"].lower()

    pj = format_ronova_memory_prune_justification(
        count=3,
        stale_days=45,
        max_importance=3,
        tension_pruned=2,
        sample_categories=["facts"],
        drama_tier="imperious",
    )
    assert len(pj["title"]) <= 120
    assert len(pj["summary"]) <= 235
    assert "ronova" in pj["summary"].lower()
    assert "quietus" in pj["summary"].lower()
    assert "sovereign" in pj["machiavellian_reasoning"].lower()
    assert "exhumed" in format_ronova_undo_dialog("prune_memories", restored_count=3).lower()


@pytest.mark.asyncio
async def test_file_quarantine_triage_system_pressure_and_config_toggle(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(hours=72)).timestamp()

    dl = tmp_path / "Downloads"
    dl.mkdir()
    stale_tmp = dl / "dead.crdownload"
    stale_tmp.write_bytes(b"stale-payload-xyz")
    os.utime(stale_tmp, (old_ts, old_ts))

    for name in ("paper.pdf", "tool.exe", "archive.zip"):
        p = dl / name
        p.write_bytes(b"triage-bytes")
        os.utime(p, (old_ts, old_ts))

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    undone_events: list[dict[str, Any]] = []
    bus.subscribe("steward.action.undone", lambda ev: undone_events.append(dict(ev.payload)))

    fake_procs = [
        {"pid": 7001, "ppid": 6000, "name": "python.exe", "rss_mb": 250.0, "cmdline": "python -m pytest", "has_window": False, "age_s": 3600.0},
        {"pid": 7002, "ppid": 1000, "name": "chrome.exe", "rss_mb": 3400.0, "cmdline": "chrome.exe", "has_window": True, "age_s": 5000.0},
        {"pid": 7003, "ppid": 6000, "name": "node.exe", "rss_mb": 120.0, "cmdline": "node vite", "has_window": False, "age_s": 1200.0},
    ]
    fake_ports = [{"port": 5173, "pid": 7003, "name": "node.exe"}]

    st_path = tmp_path / "steward.json"
    steward = StewardEngine(
        state_path=st_path,
        quarantine_dir=tmp_path / "q",
        downloads_dir=dl,
        bus=bus,
        auto_reap_orphans=True,
        now_dt_provider=lambda: now,
        process_scanner=lambda: fake_procs,
        port_scanner=lambda: fake_ports,
        process_killer=lambda pid, name: (True, f"reaped:{pid}:{name}"),
    )
    try:
        # 1) Quarantine clutter -> approve -> manifest + ledger + undo dialog + event + byte-exact restore
        scan = await steward.scan_downloads_and_temp(dl)
        q_prop = scan["proposal"]
        assert q_prop["shade"] == "ronova"
        assert "Ronova" in q_prop["title"]
        assert "Eclipse Vault" in q_prop["summary"]
        assert q_prop["undo_dialog"]

        q_app = await steward.approve_proposal(q_prop["id"])
        assert q_app["ok"] is True
        q_entry = q_app["result"]["ledger_entry"]
        assert q_entry["shade"] == "ronova"
        assert "Ronova Cull" in q_entry["title"]
        manifest = json.loads(Path(q_entry["metadata"]["manifest_path"]).read_text(encoding="utf-8"))
        assert manifest["ronova"]["shade_id"] == "death"
        assert manifest["undo_dialog"]

        q_undo = await steward.undo_action(q_entry["id"])
        await bus.drain()
        assert q_undo["ok"] is True
        assert stale_tmp.read_bytes() == b"stale-payload-xyz"
        assert "stay of execution" in q_undo["undo_dialog"].lower()
        assert q_undo["ronova_verdict"] == q_undo["undo_dialog"]
        assert undone_events[-1]["undo_dialog"] == q_undo["undo_dialog"]

        # 2) Downloads triage -> approve -> undo dialog
        tr = await steward.triage_downloads_by_category(dl, min_age_hours=24.0, min_files=3)
        tr_prop = tr["proposal"]
        assert "Ronova Order" in tr_prop["title"]
        tr_app = await steward.approve_proposal(tr_prop["id"])
        tr_entry = tr_app["result"]["ledger_entry"]
        assert tr_entry["shade"] == "ronova"
        tr_undo = await steward.undo_action(tr_entry["id"])
        assert tr_undo["ok"] is True
        assert "crypt" in tr_undo["undo_dialog"].lower()
        assert (dl / "paper.pdf").is_file()

        # 3) System pressure: high-RAM hog escalates to final_verdict; port 5173 retained
        pres = await steward.inspect_system_pressure({"ram_percent": 91.0})
        hog_prop = next(p for p in pres["proposals"] if p["payload"].get("reason") == "high_ram_hog")
        port_prop = next(p for p in pres["proposals"] if p["payload"].get("port") == 5173)
        assert hog_prop["drama_tier"] == "final_verdict"
        assert "5173" in port_prop["title"]
        assert "Ronova Sentence" in port_prop["title"]

        # Dismiss emits Ronova refusal verdict
        dis = steward.dismiss_proposal(hog_prop["id"])
        assert dis["ok"] is True
        assert "ronova" in dis["ronova_verdict"].lower()
        assert "blade" in dis["ronova_verdict"].lower()

        # 4) Config toggle persistence & flavor opt-out
        steward.configure(ronova_flavor_enabled=False, ronova_drama_level="final_verdict")
        steward2 = StewardEngine(state_path=st_path, quarantine_dir=tmp_path / "q")
        st2_cfg = steward2.get_status()
        assert st2_cfg["config"]["ronova_flavor_enabled"] is False
        assert st2_cfg["ronova_drama_level"] == "final_verdict"
        assert st2_cfg["shade_persona"]["name"] == "Ronova"
        plain_entry = steward2._record_ledger(ring=0, kind="quarantine_files", title="Plain Title", summary="Plain Summary")
        assert plain_entry["title"] == "Plain Title"
        assert "shade" not in plain_entry
    finally:
        await bus.shutdown()


@pytest.mark.asyncio
async def test_memory_pruning_ronova_api_memory_journal_and_auto_sweep(tmp_path: Path) -> None:
    now_dt = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    stale_ts = (now_dt - timedelta(days=45)).timestamp()
    fresh_ts = (now_dt - timedelta(days=2)).timestamp()

    mem = MemoryStore(tmp_path / "mem.db", clock=lambda: now_ts)
    mem.initialize()
    try:
        stale_1 = mem.add_memory("facts", "Old trivia note 1", importance=1, now=stale_ts)
        stale_2 = mem.add_memory("facts", "Old trivia note 2", importance=2, now=stale_ts)
        stale_3 = mem.add_memory("preferences", "Minor old preference", importance=3, now=stale_ts)
        pinned_stale = mem.add_memory("facts", "Pinned evergreen rule", importance=1, pinned=True, now=stale_ts)
        important_stale = mem.add_memory("decisions", "Critical old architecture decision", importance=8, now=stale_ts)
        fresh_low = mem.add_memory("facts", "Fresh minor note", importance=1, now=fresh_ts)

        steward = StewardEngine(
            state_path=tmp_path / "steward.json",
            quarantine_dir=tmp_path / "q",
            memory_store=mem,
            now_dt_provider=lambda: now_dt,
            process_scanner=lambda: [],
        )

        # Stage Ring-1 prune proposal: ONLY the 3 eligible stale low-importance memories
        p_res = await steward.prune_stale_memories()
        assert p_res["ok"] is True
        assert p_res["candidate_count"] == 3
        cand_ids = {c["id"] for c in p_res["candidates"]}
        assert cand_ids == {stale_1.id, stale_2.id, stale_3.id}
        prop = p_res["proposal"]
        assert prop["kind"] == "prune_memories"
        assert prop["shade"] == "ronova"
        assert "quietus" in prop["summary"].lower()
        assert "exhumed" in prop["undo_dialog"].lower()

        # Verify via existing /api/steward/* endpoints
        wctx = WorkbenchContext(
            repo_root=tmp_path,
            steward_engine=steward,
            memory=mem,
            state=SimpleNamespace(active_workspace_path=str(tmp_path)),
        )
        app = build_workbench_app(wctx)
        with TestClient(app) as client:
            r_st = client.get("/api/steward/status")
            assert r_st.status_code == 200
            assert r_st.json()["status"]["shade_persona"]["name"] == "Ronova"

            r_ap = client.post(f"/api/steward/proposals/{prop['id']}/approve")
            assert r_ap.status_code == 200
            ledger_entry = r_ap.json()["result"]["ledger_entry"]
            assert ledger_entry["shade"] == "ronova"
            assert steward.get_status()["stats"]["memories_pruned"] == 3

            # CommandCenter activity formatting retains Ronova flavor
            cc_ev = format_command_center_activity_event("steward.action.handled", ledger_entry)
            assert "Ronova" in cc_ev["title"]
            assert "quietus" in cc_ev["summary"].lower()

            # Only the 3 stale low-importance memories are soft-deleted
            active_ids = {r.id for r in mem.list_memories(limit=50)}
            assert active_ids == {pinned_stale.id, important_stale.id, fresh_low.id}

            # MemoryJournalView activity log has memory_forget with numeric target_ids (enables Restore button)
            forget_logs = [a for a in mem.get_activity_log(days=None, limit=20) if a["action_type"] == "memory_forget"]
            assert len(forget_logs) == 1
            assert set(forget_logs[0]["target_ids"]) == {stale_1.id, stale_2.id, stale_3.id}
            assert "ronova" in forget_logs[0]["summary"].lower()

            # Undo resurrects all 3 memories and logs memory_restore
            r_un = client.post(f"/api/steward/actions/{ledger_entry['id']}/undo")
            assert r_un.status_code == 200
            undo_body = r_un.json()
            assert set(undo_body["restored_memory_ids"]) == {stale_1.id, stale_2.id, stale_3.id}
            assert "exhumed" in undo_body["undo_dialog"].lower()
            assert undo_body["ronova_verdict"] == undo_body["undo_dialog"]

            active_after = {r.id for r in mem.list_memories(limit=50)}
            assert {stale_1.id, stale_2.id, stale_3.id}.issubset(active_after)
            restore_logs = [a for a in mem.get_activity_log(days=None, limit=20) if a["action_type"] == "memory_restore"]
            assert len(restore_logs) == 1
            assert "exhumed" in restore_logs[0]["summary"].lower()

        # Auto-prune via run_sweep(kind="memory", force=True) executes Ring-0 cull cleanly
        steward.configure(auto_prune_memories=True)
        sw = await steward.run_sweep(kind="memory", force=True)
        assert sw["ok"] is True
        pruned_res = sw["results"]["memory_prune"]["pruned"]
        assert pruned_res["ok"] is True
        assert set(pruned_res["pruned_ids"]) == {stale_1.id, stale_2.id, stale_3.id}
        assert pruned_res["ledger_entry"]["ring"] == 0
        assert pruned_res["ledger_entry"]["shade"] == "ronova"
    finally:
        mem.close()
