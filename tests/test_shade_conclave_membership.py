from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_autonomy import CelestiaBlackboard
from core.celestia_parliament import CelestiaParliamentEngine
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager
from core.shade_dossier import build_shade_dossier, get_shade_conclave_membership
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.web_server import WorkbenchContext, build_workbench_app


def _make_stack(tmp_path: Path):
    bus = EventBus()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(
        hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt
    )
    parliament = CelestiaParliamentEngine(
        hp, state_path=tmp_path / "parliament.json", event_bus=bus
    )
    blackboard = CelestiaBlackboard(tmp_path / "blackboard.json", event_bus=bus)
    autonomy = SimpleNamespace(
        blackboard=blackboard,
        get_status=lambda: {"enabled": False, "open_blackboard_count": blackboard.count_open()},
    )
    return bus, opt, hp, conclave, parliament, autonomy


def _synthetic_meetings() -> list[dict]:
    return [
        # 1. Earliest: reason is declined invitee (low score)
        {
            "id": "mtg_01_declined",
            "ts_start": "2026-12-01T10:00:00Z",
            "ts_end": "2026-12-01T10:15:00Z",
            "mode": "unsupervised_conclave",
            "status": "completed",
            "supervised": False,
            "caller_id": "space",
            "invitee_ids": ["reason", "time"],
            "attendees": ["space", "time"],
            "topic": "Emergency Shell Audit",
            "rsvps": {
                "logos": {"decision": "rejected", "score": -20},
                "time": {"decision": "accepted", "score": 30},
            },
            "transcript": [
                {"round": 1, "speaker_id": "space", "ts": "2026-12-01T10:05:00Z", "stance": "assert", "mood_state": "focused", "text": "Opening audit."},
                {"round": 1, "speaker_id": "time", "ts": "2026-12-01T10:08:00Z", "stance": "agree", "mood_state": "calm", "text": "Concur."},
            ],
            "interventions": [],
            "bond_deltas": [],
            "psyche_deltas": {},
            "accord": None,
        },
        # 2. Second: reason is convener with vetoed accord and negative intervention
        {
            "id": "mtg_02_vetoed",
            "ts_start": "2026-12-02T10:00:00Z",
            "ts_end": "2026-12-02T10:20:00Z",
            "mode": "supervised_conclave",
            "status": "completed",
            "supervised": True,
            "caller_id": "logos",
            "invitee_ids": ["space", "death"],
            "attendees": ["reason", "space", "death"],
            "topic": "Routing Invariant Reform",
            "rsvps": {
                "space": {"decision": "accepted", "score": 10},
                "death": {"decision": "rejected", "score": -15},
            },
            "transcript": [
                {"round": 1, "speaker_id": "reason", "ts": "2026-12-02T10:05:00Z", "stance": "propose", "mood_state": "focused", "text": "Proposal A."},
                {"round": 1, "speaker_id": "space", "ts": "2026-12-02T10:10:00Z", "stance": "counter", "mood_state": "guarded", "text": "Too strict."},
            ],
            "interventions": [
                {"ts": "2026-12-02T10:15:00Z", "actor": "heavenly_principles", "action": "veto_accord", "target_shade_id": "reason"},
            ],
            "bond_deltas": [{"from_id": "space", "to_id": "reason", "delta": -4}],
            "psyche_deltas": {"reason": {"merit_score": -2, "resentment": 5}},
            "accord": {
                "id": "acc_02",
                "summary": "Vetoed routing reform.",
                "approval_status": "vetoed",
                "approved": False,
                "dispatch": {"kind": "task", "shade_id": "reason"},
            },
        },
        # 3. Third: reason is convener with approved accord, strong speaking share, positive momentum
        {
            "id": "mtg_03_approved",
            "ts_start": "2026-12-03T10:00:00Z",
            "ts_end": "2026-12-03T10:30:00Z",
            "mode": "supervised_conclave",
            "status": "completed",
            "supervised": True,
            "caller_id": "reason",
            "invitee_ids": ["time", "life", "economy"],
            "attendees": ["reason", "time", "life", "economy"],
            "topic": "Unified Verification Accord",
            "rsvps": {
                "time": {"decision": "accepted", "score": 35},
                "life": {"decision": "accepted", "score": 25},
                "economy": {"decision": "mandatory", "score": 50},
            },
            "transcript": [
                {"round": 1, "speaker_id": "reason", "ts": "2026-12-03T10:05:00Z", "stance": "propose", "mood_state": "focused", "text": "Let us formalize tests."},
                {"round": 1, "speaker_id": "time", "ts": "2026-12-03T10:10:00Z", "stance": "agree", "mood_state": "calm", "text": "Timeline looks solid."},
                {"round": 2, "speaker_id": "reason", "ts": "2026-12-03T10:20:00Z", "stance": "resolve", "mood_state": "focused", "text": "Ratifying accord."},
            ],
            "interventions": [
                {"ts": "2026-12-03T10:22:00Z", "actor": "heavenly_principles", "action": "commend", "target_shade_id": "reason"},
            ],
            "bond_deltas": [
                {"from_id": "time", "to_id": "reason", "delta": 8},
                {"from_id": "life", "to_id": "reason", "delta": 4},
            ],
            "psyche_deltas": {"reason": {"merit_score": 6, "resentment": 0}},
            "accord": {
                "id": "acc_03",
                "summary": "Enacted unified verification accord.",
                "approval_status": "approved",
                "approved": True,
                "approver_id": "heavenly_principles",
                "dispatch": {"kind": "task", "shade_id": "life"},
                "steps": [{"shade_id": "reason", "task": "coordinate"}],
            },
            "drama_summary": {"tension_score": 18},
        },
        # 4. Fourth: reason is arbiter on another meeting
        {
            "id": "mtg_04_arbiter",
            "ts_start": "2026-12-04T10:00:00Z",
            "ts_end": "2026-12-04T10:15:00Z",
            "mode": "unsupervised_conclave",
            "status": "completed",
            "supervised": False,
            "caller_id": "life",
            "invitee_ids": ["death", "reason"],
            "attendees": ["life", "death", "reason"],
            "topic": "Forge Safety Arbitration",
            "rsvps": {
                "death": {"decision": "accepted", "score": 15},
                "reason": {"decision": "accepted", "score": 20},
            },
            "transcript": [
                {"round": 1, "speaker_id": "life", "ts": "2026-12-04T10:04:00Z", "stance": "propose", "mood_state": "proud", "text": "Allow new tool."},
                {"round": 1, "speaker_id": "death", "ts": "2026-12-04T10:08:00Z", "stance": "challenge", "mood_state": "guarded", "text": "Add probe gate."},
            ],
            "accord": {
                "id": "acc_04",
                "summary": "Approved probe gate compromise.",
                "approval_status": "approved",
                "approved": True,
                "approver_id": "logos",
            },
        },
        # 5. Fifth: reason is lead_delegate (high speaking share + in steps)
        {
            "id": "mtg_05_lead",
            "ts_start": "2026-12-05T10:00:00Z",
            "ts_end": "2026-12-05T10:20:00Z",
            "mode": "unsupervised_conclave",
            "status": "completed",
            "supervised": False,
            "caller_id": "time",
            "invitee_ids": ["reason", "space"],
            "attendees": ["time", "reason", "space"],
            "topic": "Recall Indexing Sprint",
            "rsvps": {"reason": {"decision": "accepted", "score": 25}},
            "transcript": [
                {"round": 1, "speaker_id": "reason", "ts": "2026-12-05T10:05:00Z", "stance": "lead", "mood_state": "focused", "text": "Step 1."},
                {"round": 1, "speaker_id": "time", "ts": "2026-12-05T10:09:00Z", "stance": "agree", "mood_state": "calm", "text": "Confirmed."},
            ],
            "accord": {
                "id": "acc_05",
                "summary": "Proceed with indexing.",
                "approval_status": "pending",
                "approved": False,
                "steps": [{"shade_id": "reason", "task": "spec"}],
            },
        },
        # 6. Sixth: reason is passive invitee (accepted/pending, not in attendees)
        {
            "id": "mtg_06_invitee",
            "ts_start": "2026-12-06T10:00:00Z",
            "ts_end": "2026-12-06T10:05:00Z",
            "mode": "unsupervised_conclave",
            "status": "pending",
            "supervised": False,
            "caller_id": "economy",
            "invitee_ids": ["reason"],
            "attendees": ["economy"],
            "topic": "Token Thrift Briefing",
            "rsvps": {},
            "transcript": [],
            "accord": None,
        },
        # 7. Seventh: unrelated meeting (must be excluded for reason)
        {
            "id": "mtg_07_unrelated",
            "ts_start": "2026-12-07T10:00:00Z",
            "ts_end": "2026-12-07T10:05:00Z",
            "mode": "unsupervised_conclave",
            "status": "completed",
            "supervised": False,
            "caller_id": "space",
            "invitee_ids": ["death"],
            "attendees": ["space", "death"],
            "topic": "Unrelated Sandbox Check",
            "rsvps": {},
            "transcript": [],
            "accord": None,
        },
    ]


def test_conclave_membership_alias_resolution_and_unknown_shade(tmp_path: Path) -> None:
    _bus, _opt, hp, _conclave, _parliament, _autonomy = _make_stack(tmp_path)

    r_logos = get_shade_conclave_membership("logos", hp=hp, meetings=[])
    assert r_logos["ok"] is True
    assert r_logos["shade_id"] == "reason"
    assert r_logos["alias"] == "logos"

    r_ronova = get_shade_conclave_membership("@ronova", hp=hp, meetings=[])
    assert r_ronova["shade_id"] == "death"

    r_gremory = get_shade_conclave_membership("gremory", hp=hp, meetings=[])
    assert r_gremory["shade_id"] == "economy"

    with pytest.raises(ValueError):
        get_shade_conclave_membership("unknown_entity", hp=hp, meetings=[])


def test_conclave_membership_roles_and_influence_scoring_shifts(tmp_path: Path) -> None:
    _bus, _opt, hp, _conclave, _parliament, _autonomy = _make_stack(tmp_path)
    meetings = _synthetic_meetings()

    res = get_shade_conclave_membership("logos", hp=hp, meetings=meetings, limit=25)
    assert res["ok"] is True
    assert res["shade_id"] == "reason"
    assert res["total_conclaves"] == 6
    assert "mtg_07_unrelated" not in res["conclave_ids"]

    by_id = {c["conclave_id"]: c for c in res["conclaves"]}
    assert by_id["mtg_01_declined"]["role"] == "declined"
    assert by_id["mtg_02_vetoed"]["role"] == "convener"
    assert by_id["mtg_03_approved"]["role"] == "convener"
    assert by_id["mtg_04_arbiter"]["role"] == "arbiter"
    assert by_id["mtg_05_lead"]["role"] == "lead_delegate"
    assert by_id["mtg_06_invitee"]["role"] == "invitee"

    # Also verify "attendee" role on space in mtg_02_vetoed
    space_res = get_shade_conclave_membership("space", hp=hp, meetings=meetings)
    space_by_id = {c["conclave_id"]: c for c in space_res["conclaves"]}
    # space has 1/2 = 50% turns in mtg_02_vetoed -> lead_delegate; check time in mtg_03_approved -> attendee
    time_res = get_shade_conclave_membership("time", hp=hp, meetings=meetings)
    time_by_id = {c["conclave_id"]: c for c in time_res["conclaves"]}
    assert time_by_id["mtg_03_approved"]["role"] == "attendee"
    assert space_by_id["mtg_02_vetoed"]["role"] == "lead_delegate"

    # Bounds and breakdown integrity
    for c in res["conclaves"]:
        assert 0.0 <= c["influence_score"] <= 100.0
        bd = c["score_breakdown"]
        for key in ("role_base", "speaking", "accord", "momentum", "interventions", "rsvp"):
            assert key in bd

    # Approved active convener beats vetoed convener and declined invitee
    assert by_id["mtg_03_approved"]["influence_score"] > by_id["mtg_02_vetoed"]["influence_score"]
    assert by_id["mtg_02_vetoed"]["influence_score"] > by_id["mtg_01_declined"]["influence_score"]
    assert by_id["mtg_03_approved"]["tension_score"] == 18

    # Chronological influence deltas (newest-first returned)
    assert by_id["mtg_01_declined"]["influence_delta"] is None
    assert by_id["mtg_03_approved"]["influence_delta"] == round(
        by_id["mtg_03_approved"]["influence_score"] - by_id["mtg_02_vetoed"]["influence_score"],
        1,
    )
    assert res["conclave_ids"][0] == "mtg_06_invitee"
    assert res["peak_conclave_id"] == "mtg_03_approved"
    assert res["peak_influence"] == by_id["mtg_03_approved"]["influence_score"]
    assert res["average_influence"] == round(
        sum(c["influence_score"] for c in res["conclaves"]) / len(res["conclaves"]),
        1,
    )
    assert res["influence_trend"] == "falling"
    assert res["role_counts"] == {
        "convener": 2,
        "arbiter": 1,
        "lead_delegate": 1,
        "invitee": 1,
        "declined": 1,
    }

    # Check rising trend on subset ending at mtg_03_approved
    rising = get_shade_conclave_membership("reason", hp=hp, meetings=meetings[:3])
    assert rising["influence_trend"] == "rising"
    assert rising["latest_influence"] == by_id["mtg_03_approved"]["influence_score"]


@pytest.mark.asyncio
async def test_conclave_membership_live_manager_and_dossier_integration(tmp_path: Path) -> None:
    _bus, _opt, hp, conclave, parliament, autonomy = _make_stack(tmp_path)

    mtg = await conclave.call_meeting(
        caller_id="reason",
        invitee_ids=["space", "time"],
        topic="Live Membership Integration Check",
        max_rounds=1,
    )
    mid = mtg["id"]

    membership = get_shade_conclave_membership("logos", hp=hp, conclave=conclave)
    assert membership["ok"] is True
    assert mid in membership["conclave_ids"]
    entry = next(c for c in membership["conclaves"] if c["conclave_id"] == mid)
    assert entry["role"] == "convener"
    assert 0.0 <= entry["influence_score"] <= 100.0

    dossier = build_shade_dossier(
        "reason", hp=hp, parliament=parliament, conclave=conclave, autonomy=autonomy
    )
    assert dossier["ok"] is True
    assert "conclave_membership" in dossier
    assert mid in dossier["conclave_membership"]["conclave_ids"]
    assert dossier["conclave_membership"]["total_conclaves"] >= 1


def test_conclave_membership_graceful_degradation_empty(tmp_path: Path) -> None:
    _bus, _opt, hp, _conclave, _parliament, _autonomy = _make_stack(tmp_path)

    empty = get_shade_conclave_membership("reason", hp=hp, conclave=None)
    assert empty["ok"] is True
    assert empty["shade_id"] == "reason"
    assert empty["total_conclaves"] == 0
    assert empty["conclave_ids"] == []
    assert empty["conclaves"] == []
    assert empty["influence_scores"] == []
    assert empty["average_influence"] == 0.0
    assert empty["latest_influence"] is None
    assert empty["peak_influence"] == 0.0
    assert empty["peak_conclave_id"] is None
    assert empty["influence_trend"] == "steady"


def test_api_celestia_shade_conclaves_and_influence_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, opt, hp, conclave, parliament, autonomy = _make_stack(tmp_path)
    meetings = _synthetic_meetings()
    with conclave._lock:
        for m in meetings:
            conclave._meetings_by_id[m["id"]] = m

    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    try:
        state = SimpleNamespace(
            trust_mode="full_auto",
            active_thread_id="default",
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
            celestia_autonomy=autonomy,
        )
        wctx = WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            token_optimizer=opt,
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
            celestia_autonomy=autonomy,
            repo_root=tmp_path,
            web_dist_dir=Path(__file__).resolve().parent.parent / "web" / "dist",
        )
        client = TestClient(build_workbench_app(wctx))

        r_conc = client.get("/api/celestia/shade/logos/conclaves")
        assert r_conc.status_code == 200
        j_conc = r_conc.json()
        assert j_conc["ok"] is True
        assert j_conc["shade_id"] == "reason"
        assert j_conc["total_conclaves"] == 6
        assert "mtg_03_approved" in j_conc["conclave_ids"]
        assert "role_counts" in j_conc
        assert "influence_scores" in j_conc

        r_inf = client.get("/api/celestia/shade/logos/influence")
        assert r_inf.status_code == 200
        j_inf = r_inf.json()
        assert j_inf["ok"] is True
        assert j_inf["shade_id"] == "reason"
        assert j_inf["filtered_conclave_id"] is None
        assert len(j_inf["scores"]) == 6
        assert j_inf["peak_conclave_id"] == "mtg_03_approved"
        assert j_inf["influence_trend"] == "falling"

        r_filtered = client.get("/api/celestia/shade/logos/influence?conclave_id=mtg_03_approved")
        assert r_filtered.status_code == 200
        j_filt = r_filtered.json()
        assert j_filt["ok"] is True
        assert j_filt["filtered_conclave_id"] == "mtg_03_approved"
        assert len(j_filt["scores"]) == 1
        assert j_filt["scores"][0]["conclave_id"] == "mtg_03_approved"

        # Invalid shade returns 400
        r_bad_c = client.get("/api/celestia/shade/nonexistent/conclaves")
        assert r_bad_c.status_code == 400
        assert r_bad_c.json()["ok"] is False

        r_bad_i = client.get("/api/celestia/shade/nonexistent/influence")
        assert r_bad_i.status_code == 400
        assert r_bad_i.json()["ok"] is False

        # Existing routes unaffected
        assert client.get("/api/shades/logos/dossier").status_code == 200
        assert client.get("/api/shades/status").status_code == 200

        # Graceful empty 200 when ShadeConclaveManager is unavailable
        import core.web_server as ws_mod

        monkeypatch.setattr(ws_mod, "_get_shade_conclave", lambda _wctx: None)
        r_no_conclave = client.get("/api/celestia/shade/logos/conclaves")
        assert r_no_conclave.status_code == 200
        assert r_no_conclave.json()["ok"] is True
        assert r_no_conclave.json()["total_conclaves"] == 0

        # 503 when HeavenlyPrinciples is unavailable
        monkeypatch.setattr(ws_mod, "_get_heavenly_principles", lambda _wctx: None)
        r_503_c = client.get("/api/celestia/shade/logos/conclaves")
        assert r_503_c.status_code == 503
        assert r_503_c.json()["ok"] is False

        r_503_i = client.get("/api/celestia/shade/logos/influence")
        assert r_503_i.status_code == 503
        assert r_503_i.json()["ok"] is False
    finally:
        mem.close()
