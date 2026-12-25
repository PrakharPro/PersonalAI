from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_parliament import CelestiaParliamentEngine
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager, compute_meeting_drama, register_shades_tools
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.tools.registry import ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app


def _build_stack(
    tmp_path: Path,
) -> tuple[HeavenlyPrinciples, ShadeConclaveManager, CelestiaParliamentEngine, ToolRegistry]:
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json")
    hp._parliament = parliament
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parliament)
    return hp, conclave, parliament, reg


def _make_wctx(tmp_path: Path) -> tuple[WorkbenchContext, MemoryStore]:
    bus = EventBus()
    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(
        hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt
    )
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
        repo_root=tmp_path,
        web_dist_dir=Path(__file__).resolve().parent.parent / "web" / "dist",
    )
    return wctx, mem


def test_compute_meeting_drama_calm_and_high_tension_scoring() -> None:
    calm_record: dict[str, Any] = {
        "id": "mtg_calm",
        "ts_start": "2026-12-25T10:00:00Z",
        "ts_end": "2026-12-25T10:01:00Z",
        "caller_id": "reason",
        "status": "completed",
        "rsvps": {
            "space": {"decision": "accepted", "reply": "In.", "score": 25, "ts": "2026-12-25T10:00:01Z"},
        },
        "transcript": [
            {"round": 1, "ts": "2026-12-25T10:00:10Z", "speaker_id": "reason", "stance": "accept", "text": "Agreed."},
            {"round": 1, "ts": "2026-12-25T10:00:20Z", "speaker_id": "space", "stance": "accept", "text": "Confirmed."},
        ],
        "interventions": [],
        "bond_deltas": [
            {"from_id": "reason", "to_id": "space", "delta": 3, "reason": "constructive_conclave"},
        ],
        "accord": {
            "summary": "Ship clean diff.",
            "approved": True,
            "approval_status": "approved",
            "approved_by": "reason",
            "approved_ts": "2026-12-25T10:01:00Z",
        },
    }
    calm = compute_meeting_drama(calm_record)
    assert calm["drama_summary"]["tension_score"] == 0
    assert calm["drama_summary"]["tension_level"] == "calm"
    assert calm["drama_summary"]["tension_drivers"] == []
    assert calm["drama_summary"]["counts"]["snubs"] == 0
    assert calm["drama_summary"]["counts"]["clashes"] == 0
    assert calm["drama_summary"]["counts"]["vetoes"] == 0
    assert [e["kind"] for e in calm["drama_timeline"]] == ["bond_shift", "accord_ruling"]

    crisis_record: dict[str, Any] = {
        "id": "mtg_crisis",
        "ts_start": "2026-12-25T11:00:00Z",
        "ts_end": "2026-12-25T11:03:00Z",
        "caller_id": "life",
        "status": "completed",
        "rsvps": {
            "time": {
                "decision": "rejected",
                "reply": "Hard pass.",
                "score": -20,
                "ts": "2026-12-25T11:00:02Z",
            },
            "heavenly_principles": {
                "decision": "throne_crash",
                "reply": "Entering uninvited.",
                "score": 999,
                "ts": "2026-12-25T11:00:03Z",
            },
        },
        "transcript": [
            {"round": 1, "ts": "2026-12-25T11:00:10Z", "speaker_id": "life", "stance": "rebel", "text": "No veto!"},
            {"round": 1, "ts": "2026-12-25T11:00:20Z", "speaker_id": "death", "stance": "refuse", "text": "Audit first."},
        ],
        "interventions": [
            {
                "ts": "2026-12-25T11:01:00Z",
                "actor": "heavenly_principles",
                "action": "censure",
                "target_shade_id": "life",
                "edict_text": "Censured for defiance.",
                "edict_id": "ed_abc123",
                "effects": {
                    "bond_deltas": [],
                    "psyche_deltas": {"life": {"merit_score": -12, "resentment": 15}},
                    "target_status_before": "active",
                    "target_status_after": "censured",
                    "edict_id": "ed_abc123",
                },
            },
            {
                "ts": "2026-12-25T11:02:00Z",
                "actor": "heavenly_principles",
                "action": "veto_accord",
                "statement": "Rejected.",
                "edict_text": "ACCORD VETOED",
                "effects": {
                    "accord_status_before": "pending",
                    "accord_status_after": "vetoed",
                },
            },
        ],
        "bond_deltas": [
            {"from_id": "life", "to_id": "time", "delta": -5, "reason": "rsvp_rejected"},
            {"from_id": "life", "to_id": "death", "delta": -8, "reason": "ideological_clash_before_throne"},
            {"from_id": "death", "to_id": "life", "delta": -8, "reason": "ideological_clash_before_throne"},
        ],
        "accord": {
            "summary": "Unrestricted loops",
            "approved": False,
            "approval_status": "vetoed",
            "approved_by": "heavenly_principles",
            "approved_ts": "2026-12-25T11:02:05Z",
        },
    }
    crisis = compute_meeting_drama(crisis_record)
    ds = crisis["drama_summary"]
    assert ds["tension_score"] >= 70
    assert ds["tension_level"] == "crisis"
    assert len(ds["tension_drivers"]) >= 3
    assert ds["counts"] == {
        "snubs": 1,
        "throne_crashes": 1,
        "clashes": 3,  # rebel + refuse + ideological_clash_before_throne group
        "interventions": 2,
        "vetoes": 1,
        "bond_fractures": 2,  # rsvp_rejected attached to snub; 2 ideological clash bonds
    }
    kinds = [ev["kind"] for ev in crisis["drama_timeline"]]
    assert kinds == [
        "rsvp_snub",
        "throne_crash",
        "stance_clash",
        "stance_clash",
        "intervention",
        "intervention",
        "accord_ruling",
        "bond_shift",
    ]
    # RSVP-matched bond delta is attached directly to rsvp_snub and not duplicated in bond_shift
    snub_ev = crisis["drama_timeline"][0]
    assert snub_ev["effects"]["bond_deltas"] == [
        {"from_id": "life", "to_id": "time", "delta": -5, "reason": "rsvp_rejected"}
    ]
    # Determinism check
    assert compute_meeting_drama(crisis_record) == crisis


@pytest.mark.asyncio
async def test_intervention_effects_attribution_user_steward_and_throne(tmp_path: Path) -> None:
    hp, conclave, _parliament, reg = _build_stack(tmp_path)

    with hp._lock:
        hp._shades["life"]["loyalty"] = 30
        hp._shades["life"]["resentment"] = 70
        hp._shades["death"]["loyalty"] = 35
        hp._shades["death"]["resentment"] = 60
        hp._shades["death"]["bonds"]["life"] = 50
        hp._shades["life"]["bonds"]["death"] = 50
        hp._persist_locked()

    def _runner(speaker_id: str, _topic: str, _round: int, _tail: Any, _iv: str = "") -> str:
        if speaker_id == "heavenly_principles":
            return "The Throne demands order."
        if speaker_id == "life":
            return '<shade-stance stance="rebel"/> Keep my autonomy.'
        return f'<shade-stance stance="accept"/> {speaker_id} complies.'

    # 1. Supervised conclave: user_message, Throne censure, Throne strip, Throne veto_accord
    sup = await conclave.call_meeting(
        "life",
        ["death"],
        "Audit compute burn and oversight",
        supervised=True,
        max_rounds=1,
        runner=_runner,
    )
    mid = sup["id"]

    # A. user_message with pro-Throne wedge callout targeting life
    u_res = await conclave.intervene_in_meeting(
        mid,
        action="user_message",
        actor="user",
        target_shade_id="life",
        statement="Audit Naberius's excess token burn and restore Throne balance!",
        enforce_now=False,
        runner=_runner,
        registry=reg,
    )
    assert u_res["ok"] is True
    u_eff = u_res["intervention"]["effects"]
    assert u_eff["accord_rewritten"] is True
    assert u_eff["accord_status_before"] == "pending"
    assert u_eff["accord_status_after"] == "pending"
    assert any(b.get("reason") == "user_callout_wedge" and b.get("to_id") == "life" for b in u_eff["bond_deltas"])
    assert "life" in u_eff["psyche_deltas"]
    assert "death" in u_eff["psyche_deltas"]
    assert u_eff["fruit_summary"]

    # B. Throne censure -> captures edict_id, target_status transition, psyche deltas
    c_res = await conclave.intervene_in_meeting(
        mid,
        action="censure",
        actor="heavenly_principles",
        target_shade_id="life",
        statement="Discipline for defiance.",
        runner=_runner,
    )
    assert c_res["ok"] is True
    c_iv = c_res["intervention"]
    assert isinstance(c_iv.get("edict_id"), str) and c_iv["edict_id"].startswith("edict_")
    assert c_iv["effects"]["edict_id"] == c_iv["edict_id"]
    assert c_iv["effects"]["target_status_before"] == "active"
    assert c_iv["effects"]["target_status_after"] == "censured"
    assert c_iv["effects"]["psyche_deltas"]["life"]["merit_score"] < 0
    assert c_iv["effects"]["psyche_deltas"]["life"]["resentment"] > 0

    # C. Throne strip with transfer_to -> captures rival bond drops directly from HP diff
    s_res = await conclave.intervene_in_meeting(
        mid,
        action="strip",
        actor="heavenly_principles",
        target_shade_id="life",
        authority="tool_forge",
        transfer_to="death",
        statement="Reassign tool forge.",
        runner=_runner,
    )
    assert s_res["ok"] is True
    s_eff = s_res["intervention"]["effects"]
    assert s_eff["edict_id"] and str(s_eff["edict_id"]).startswith("edict_")
    assert s_eff["target_status_before"] == "censured"
    assert s_eff["target_status_after"] == "stripped"
    assert any(
        b["from_id"] == "life" and b["to_id"] == "death" and b["delta"] < 0
        for b in s_eff["bond_deltas"]
    )

    # D. Throne veto_accord -> captures accord status transition and veto count
    v_res = await conclave.intervene_in_meeting(
        mid,
        action="veto_accord",
        actor="heavenly_principles",
        statement="Vetoed pending remediation.",
        runner=_runner,
    )
    assert v_res["ok"] is True
    v_eff = v_res["intervention"]["effects"]
    assert v_eff["accord_status_before"] == "pending"
    assert v_eff["accord_status_after"] == "vetoed"
    assert v_res["meeting"]["drama_summary"]["counts"]["vetoes"] == 1

    # 2. Steward/Initiator (economy / Gremory) approve_accord on private conclave
    priv = await conclave.call_meeting(
        "economy",
        ["reason"],
        "Soft-cap thrift check",
        supervised=False,
        max_rounds=1,
        runner=_runner,
    )
    a_res = await conclave.intervene_in_meeting(
        priv["id"],
        action="approve_accord",
        actor="economy",
        statement="Ratified by Gremory.",
        runner=_runner,
        registry=reg,
    )
    assert a_res["ok"] is True
    a_eff = a_res["intervention"]["effects"]
    assert a_eff["accord_status_before"] == "pending"
    assert a_eff["accord_status_after"] == "approved"
    assert a_eff["psyche_deltas"]["economy"]["merit_score"] > 0
    assert a_eff["psyche_deltas"]["reason"]["loyalty"] > 0

    # 3. Live mid-stream intervention attaches effects when drained
    gate = asyncio.Event()

    async def _slow_runner(speaker_id: str, _topic: str, _round: int, _tail: Any, _iv: str = "") -> str:
        if speaker_id == "reason":
            gate.set()
            await asyncio.sleep(0.05)
        return f'<shade-stance stance="accept"/> {speaker_id} hears.'

    handle = conclave.prepare_meeting("reason", ["space"], "Live diff attribution check", max_rounds=1)
    task = asyncio.create_task(
        conclave.call_meeting(
            "reason", ["space"], "Live diff attribution check", prepared_handle=handle, runner=_slow_runner
        )
    )
    await asyncio.wait_for(gate.wait(), timeout=2.0)
    live_res = await conclave.intervene_in_meeting(
        handle.meeting_id,
        action="user_message",
        actor="user",
        statement="Restore Crown balance immediately",
    )
    assert live_res["live_queued"] is True
    finished = await task
    drained_ivs = [iv for iv in finished["interventions"] if iv["action"] == "user_message"]
    assert drained_ivs and drained_ivs[0]["effects"]["psyche_deltas"]

    # 4. Reload archive in fresh ShadeConclaveManager; verify persistence & no derived bloat on disk
    raw_lines = (tmp_path / "conclaves.jsonl").read_text(encoding="utf-8").splitlines()
    assert raw_lines
    for line in raw_lines:
        parsed = json.loads(line)
        assert "drama_timeline" not in parsed
        assert "drama_summary" not in parsed

    reloaded = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl")
    mtg_reloaded = reloaded.get_meeting(mid)
    drama_reloaded = reloaded.get_meeting_drama(mid)
    assert mtg_reloaded is not None and drama_reloaded is not None
    assert mtg_reloaded["drama_summary"] == drama_reloaded["drama_summary"]
    assert mtg_reloaded["drama_timeline"] == drama_reloaded["drama_timeline"]
    assert reloaded.get_meeting_drama("does_not_exist") is None
    assert any(iv.get("edict_id") for iv in mtg_reloaded["interventions"])


def test_api_shades_meetings_serves_drama_and_effects_via_testclient(tmp_path: Path) -> None:
    wctx, mem = _make_wctx(tmp_path)
    try:
        app = build_workbench_app(wctx)
        client = TestClient(app)

        r_call = client.post(
            "/api/shades/meetings/call",
            json={
                "caller_id": "reason",
                "invitee_ids": ["space", "time"],
                "topic": "Verify drama telemetry API",
                "supervised": True,
                "max_rounds": 1,
            },
        )
        assert r_call.status_code == 200
        mid = r_call.json()["meeting"]["id"]

        r_censure = client.post(
            f"/api/shades/meetings/{mid}/intervene",
            json={"action": "censure", "target_shade_id": "space", "statement": "Show exit codes."},
        )
        assert r_censure.status_code == 200
        iv_c = r_censure.json()["intervention"]
        assert iv_c["edict_id"]
        assert iv_c["effects"]["target_status_before"] == "active"
        assert iv_c["effects"]["target_status_after"] == "censured"

        r_user = client.post(
            f"/api/shades/meetings/{mid}/intervene",
            json={"action": "user_message", "actor": "user", "statement": "Restore balance and audit space."},
        )
        assert r_user.status_code == 200
        assert r_user.json()["intervention"]["effects"]["accord_rewritten"] is True

        r_veto = client.post(
            f"/api/shades/meetings/{mid}/intervene",
            json={"action": "veto_accord", "statement": "Hold for audit."},
        )
        assert r_veto.status_code == 200
        assert r_veto.json()["intervention"]["effects"]["accord_status_after"] == "vetoed"

        r_get = client.get(f"/api/shades/meetings/{mid}")
        assert r_get.status_code == 200
        mtg = r_get.json()["meeting"]
        assert "drama_summary" in mtg and "drama_timeline" in mtg
        assert mtg["drama_summary"]["counts"]["interventions"] == 3
        assert mtg["drama_summary"]["counts"]["vetoes"] == 1
        assert mtg["drama_summary"]["tension_score"] > 0

        r_list = client.get("/api/shades/meetings")
        assert r_list.status_code == 200
        listed = next(m for m in r_list.json()["meetings"] if m["id"] == mid)
        assert listed["drama_summary"] == mtg["drama_summary"]
        assert len(listed["drama_timeline"]) == len(mtg["drama_timeline"])
    finally:
        mem.close()


def test_conclaves_workspace_drama_ui_integration_and_zero_polling() -> None:
    root = Path(__file__).resolve().parent.parent
    helper = (root / "web" / "src" / "components" / "celestia" / "modules" / "conclaveDrama.ts").read_text(
        encoding="utf-8"
    )
    ws = (root / "web" / "src" / "components" / "celestia" / "modules" / "ConclavesWorkspace.tsx").read_text(
        encoding="utf-8"
    )

    assert "export function resolveConclaveDrama" in helper
    assert "setInterval" not in helper
    assert "resolveConclaveDrama" in ws
    assert "Drama Timeline" in ws
    assert "Tension Diagnostics" in ws
    assert "EffectPills" in ws
    for label in ('"All"', '"Snubs"', '"Clashes"', '"Interventions"', '"Accords"'):
        assert label in ws
    assert "setInterval" not in ws
