from __future__ import annotations

import inspect
from pathlib import Path
import re
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_autonomy import CelestiaAutonomyEngine
from core.celestia_parliament import CelestiaParliamentEngine
from core.shade_conclave import ShadeConclaveManager, register_shades_tools
from core.shades import HeavenlyPrinciples
from core.tools.registry import ToolRegistry
from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
PARLIAMENT_WORKSPACE_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ParliamentWorkspace.tsx"
)


class _RecordingBus(EventBus):
    def __init__(self) -> None:
        super().__init__()
        self.recorded: list[tuple[str, dict[str, Any]]] = []

    def emit_nowait(self, event: Any) -> None:
        self.recorded.append((str(event.topic), dict(event.payload)))


def _build_stack(
    tmp_path: Path,
) -> tuple[
    _RecordingBus,
    HeavenlyPrinciples,
    ShadeConclaveManager,
    CelestiaParliamentEngine,
    CelestiaAutonomyEngine,
    ToolRegistry,
]:
    bus = _RecordingBus()
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus)
    conclave = ShadeConclaveManager(hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus)
    parliament = CelestiaParliamentEngine(hp, state_path=tmp_path / "parliament.json", event_bus=bus)
    autonomy = CelestiaAutonomyEngine(hp, conclave, state_dir=tmp_path, bus=bus)
    reg = ToolRegistry()
    register_shades_tools(reg, hp, conclave, parliament=parliament)
    return bus, hp, conclave, parliament, autonomy, reg


@pytest.mark.asyncio
async def test_propose_amendment_helper_size_and_stage_lifecycle(tmp_path: Path) -> None:
    lines = inspect.getsourcelines(CelestiaAutonomyEngine.propose_amendment)[0]
    assert len(lines) < 60, f"propose_amendment must stay < 60 LOC, got {len(lines)}"

    bus, hp, conclave, parliament, autonomy, _reg = _build_stack(tmp_path)

    # Draft bill (auto_vote=False) starts in 'draft' stage
    created = await parliament.propose_bill(
        "reason",
        title="Audit Receipt Preservation Statute",
        clause="Preserve signed audit receipts for all mutating Shade actions.",
        effect_kind="general_statute",
        auto_vote=False,
        auto_throne_review=False,
    )
    assert created["ok"] is True
    bid = created["bill"]["id"]

    listing0 = autonomy.get_parliament_bills()
    assert listing0["ok"] is True
    assert listing0["counts_by_stage"]["draft"] == 1
    assert listing0["bills"][0]["stage"] == "draft"
    assert listing0["bills"][0]["can_amend"] is True
    assert [s["state"] for s in listing0["bills"][0]["stage_timeline"]] == [
        "active",
        "upcoming",
        "upcoming",
        "upcoming",
    ]

    # 1st amendment advances draft -> committee
    res1 = autonomy.propose_amendment(
        bid,
        faction="loyalist",
        proposer_id="logos",
        title="Retention Window",
        clause="Retain audit receipts for at least 30 days.",
        stance="strengthen",
    )
    assert res1["ok"] is True
    assert res1["previous_stage"] == "draft"
    assert res1["stage"] == "committee"
    assert res1["bill"]["amendment_count"] == 1
    assert len(res1["bill"]["amendments_by_faction"]["loyalist"]) == 1
    assert any(
        topic == "celestia.parliament.amendment_proposed"
        and payload["bill_id"] == bid
        and payload["stage"] == "committee"
        for topic, payload in bus.recorded
    )

    # 2nd amendment advances committee -> floor
    res2 = autonomy.propose_amendment(
        bid,
        faction="swing",
        proposer_id="space",
        title="Compact Archive Format",
        clause="Allow gzip compression for receipts older than 7 days.",
        stance="compromise",
    )
    assert res2["previous_stage"] == "committee"
    assert res2["stage"] == "floor"
    assert res2["bill"]["amendment_count"] == 2
    assert [s["state"] for s in res2["bill"]["stage_timeline"]] == [
        "completed",
        "completed",
        "active",
        "upcoming",
    ]

    # Persistence check across engine reload from disk
    hp2 = HeavenlyPrinciples(state_path=tmp_path / "hp.json")
    conclave2 = ShadeConclaveManager(hp2, archive_path=tmp_path / "conclaves.jsonl")
    CelestiaParliamentEngine(hp2, state_path=tmp_path / "parliament.json")
    autonomy2 = CelestiaAutonomyEngine(hp2, conclave2, state_dir=tmp_path)
    reloaded = autonomy2.get_parliament_bills()
    assert reloaded["bills"][0]["id"] == bid
    assert reloaded["bills"][0]["stage"] == "floor"
    assert reloaded["bills"][0]["amendment_count"] == 2

    # Pass floor vote & enact via Throne Stamp -> stage becomes 'enacted' and amendments locked
    for sid in ("time", "death", "space", "life"):
        vote_res = await parliament.cast_vote(bid, sid, vote="aye", reason="Support amended statute.")
        assert vote_res["ok"] is True
    stamp_res = await parliament.throne_stamp_bill(bid, decision="approve", actor="heavenly_principles")
    assert stamp_res["ok"] is True

    after_enact = autonomy.get_parliament_bills(stage="enacted")
    assert after_enact["total_bills"] == 1
    assert after_enact["bills"][0]["stage"] == "enacted"
    assert after_enact["bills"][0]["can_amend"] is False
    with pytest.raises(ValueError, match="enacted"):
        autonomy.propose_amendment(bid, faction="opposition", clause="Attempt post-enactment change.")


@pytest.mark.asyncio
async def test_amendment_updates_vote_projection_and_reopens_vetoed_bill(tmp_path: Path) -> None:
    _bus, hp, _conclave, parliament, autonomy, _reg = _build_stack(tmp_path)

    # Configure distinct factions: reason/time loyalist, space swing, life/death opposition, economy advisory
    with hp._lock:
        hp._shades["reason"].update(loyalty=92, resentment=6, status="active")
        hp._shades["time"].update(loyalty=88, resentment=10, status="active")
        hp._shades["space"].update(loyalty=68, resentment=26, status="active")
        hp._shades["life"].update(loyalty=40, resentment=65, status="censured")
        hp._shades["death"].update(loyalty=38, resentment=70, status="stripped")
        hp._shades["economy"].update(loyalty=90, resentment=5, status="active")
        hp._persist_locked()

    # Failing bill (2 Ayes / 3 Nays with swing voter 'space' voting Nay)
    failed = await parliament.propose_bill(
        "reason",
        title="Cross-Domain Verification Act",
        clause="Require peer sign-off before releasing shared templates.",
        effect_kind="general_statute",
        preset_votes={
            "reason": {"vote": "aye", "reason": "Sound rule."},
            "time": {"vote": "aye", "reason": "Protects history."},
            "space": {"vote": "nay", "reason": "Needs lighter workflow."},
            "life": {"vote": "nay", "reason": "Too rigid."},
            "death": {"vote": "nay", "reason": "Unnecessary overhead."},
            "economy": {"vote": "aye", "reason": "Low cost."},
        },
        auto_vote=True,
        auto_throne_review=False,
    )
    fid = failed["bill"]["id"]
    before = next(b for b in autonomy.get_parliament_bills()["bills"] if b["id"] == fid)
    assert before["vote_projection"]["projected_ayes"] == 2
    assert before["vote_projection"]["passes_floor"] is False

    # Swing compromise amendment flips space and passes floor majority
    amd = autonomy.propose_amendment(
        fid,
        faction="swing",
        proposer_id="space",
        clause="Exempt trivial single-line formatting edits from peer sign-off.",
        stance="compromise",
    )
    assert amd["vote_projection"]["projected_ayes"] >= 3
    assert amd["vote_projection"]["vote_delta"] >= 1
    assert amd["vote_projection"]["net_score_delta"] > 0
    assert amd["vote_projection"]["passes_floor"] is True

    # Vetoed bill reopens from floor -> committee on amendment, then advances committee -> floor
    vetoed = await parliament.propose_bill(
        "time",
        title="Temporary Budget Deferral Notice",
        clause="Notify chamber before imposing urgent deferral windows.",
        effect_kind="general_statute",
        preset_votes={
            "reason": {"vote": "aye"},
            "time": {"vote": "aye"},
            "space": {"vote": "aye"},
            "life": {"vote": "nay"},
            "death": {"vote": "nay"},
            "economy": {"vote": "aye"},
        },
        auto_vote=True,
        auto_throne_review=False,
    )
    vid = vetoed["bill"]["id"]
    await parliament.throne_stamp_bill(vid, decision="veto", actor="heavenly_principles")

    reopened = autonomy.propose_amendment(
        vid,
        faction="loyalist",
        proposer_id="time",
        clause="Preserve Sovereign emergency override during deferral notices.",
        stance="soften",
    )
    assert reopened["previous_stage"] == "floor"
    assert reopened["stage"] == "committee"

    advanced = autonomy.propose_amendment(
        vid,
        faction="advisory",
        proposer_id="economy",
        clause="Cap notice delay to 60 seconds.",
        stance="compromise",
    )
    assert advanced["previous_stage"] == "committee"
    assert advanced["stage"] == "floor"

    # Validation checks
    with pytest.raises(ValueError, match="faction"):
        autonomy.propose_amendment(fid, faction="invalid_bloc", clause="Bad faction.")
    with pytest.raises(ValueError, match="stance"):
        autonomy.propose_amendment(fid, faction="swing", clause="Bad stance.", stance="veto")
    with pytest.raises(ValueError, match="clause"):
        autonomy.propose_amendment(fid, faction="swing", clause="   ")
    with pytest.raises(LookupError):
        autonomy.propose_amendment("bill_missing", faction="swing", clause="No such bill.")

    hp.exile_shade("life", reason="test exile")
    with pytest.raises(ValueError, match="Exiled"):
        autonomy.propose_amendment(fid, faction="opposition", proposer_id="life", clause="Exiled attempt.")


@pytest.mark.asyncio
async def test_parliament_bill_tracker_rest_endpoints(tmp_path: Path) -> None:
    _bus, hp, conclave, parliament, autonomy, reg = _build_stack(tmp_path)
    wctx = WorkbenchContext(
        tools=reg,
        heavenly_principles=hp,
        shade_conclave=conclave,
        celestia_parliament=parliament,
        celestia_autonomy=autonomy,
        repo_root=tmp_path,
    )
    client = TestClient(build_workbench_app(wctx))

    draft = await parliament.propose_bill(
        "reason",
        title="Handoff Receipt Standard",
        clause="Include changed file paths on every handoff.",
        effect_kind="general_statute",
        auto_vote=False,
        auto_throne_review=False,
    )
    draft_id = draft["bill"]["id"]

    enacted_res = await parliament.propose_bill(
        "time",
        title="Checkpoint Tagging Accord",
        clause="Tag checkpoints before schema edits.",
        effect_kind="general_statute",
        preset_votes={
            "reason": {"vote": "aye"},
            "time": {"vote": "aye"},
            "space": {"vote": "aye"},
            "life": {"vote": "nay"},
            "death": {"vote": "aye"},
            "economy": {"vote": "aye"},
        },
        auto_vote=True,
        auto_throne_review=False,
    )
    enacted_id = enacted_res["bill"]["id"]
    await parliament.throne_stamp_bill(enacted_id, decision="approve", actor="heavenly_principles")

    # Both direct and /api GET endpoints work and support filters
    for path in ("/celestia/parliament/bills", "/api/celestia/parliament/bills"):
        r_all = client.get(path)
        assert r_all.status_code == 200
        body = r_all.json()
        assert body["ok"] is True
        assert body["counts_by_stage"]["draft"] == 1
        assert body["counts_by_stage"]["enacted"] == 1

        r_active = client.get(f"{path}?active_only=true")
        assert r_active.status_code == 200
        assert [b["id"] for b in r_active.json()["bills"]] == [draft_id]

        r_stage = client.get(f"{path}?stage=enacted")
        assert r_stage.status_code == 200
        assert [b["id"] for b in r_stage.json()["bills"]] == [enacted_id]

        r_bad = client.get(f"{path}?stage=unknown")
        assert r_bad.status_code == 400

    # Both direct and /api POST amendment endpoints work and map errors cleanly
    r_amd1 = client.post(
        "/celestia/parliament/amendments",
        json={
            "bill_id": draft_id,
            "faction": "loyalist",
            "proposer_id": "reason",
            "title": "Include Test Summary",
            "clause": "Also attach targeted test output summary.",
            "stance": "strengthen",
        },
    )
    assert r_amd1.status_code == 200
    assert r_amd1.json()["stage"] == "committee"

    r_amd2 = client.post(
        "/api/celestia/parliament/amendments",
        json={
            "bill_id": draft_id,
            "faction": "swing",
            "proposer_id": "space",
            "clause": "Keep summary concise under 300 chars.",
            "stance": "compromise",
        },
    )
    assert r_amd2.status_code == 200
    assert r_amd2.json()["stage"] == "floor"
    assert r_amd2.json()["bill"]["amendment_count"] == 2
    assert len(r_amd2.json()["bill"]["amendments_by_faction"]["swing"]) == 1

    assert client.post("/api/celestia/parliament/amendments", json={"bill_id": draft_id}).status_code == 400
    assert (
        client.post(
            "/api/celestia/parliament/amendments",
            json={"bill_id": draft_id, "faction": "bogus", "clause": "Bad faction"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/celestia/parliament/amendments",
            json={"bill_id": "bill_missing", "faction": "swing", "clause": "Missing bill"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/celestia/parliament/amendments",
            json={"bill_id": enacted_id, "faction": "opposition", "clause": "Locked bill"},
        ).status_code
        == 409
    )


def test_parliament_workspace_tracker_contract_and_zero_polling() -> None:
    src = PARLIAMENT_WORKSPACE_TSX.read_text(encoding="utf-8")
    api_src = (REPO_ROOT / "web" / "src" / "api.ts").read_text(encoding="utf-8")
    for token in (
        "parliament-live-bill-tracker",
        "Propose Amendment",
        "celestiaParliamentBills",
        "proposeParliamentAmendment",
        '"draft"',
        '"committee"',
        '"floor"',
        '"enacted"',
        "Save as Draft",
        "Track / Amend",
    ):
        assert token in src, f"Missing expected contract token {token!r} in ParliamentWorkspace.tsx"
    assert "/api/celestia/parliament/bills" in api_src
    assert "/api/celestia/parliament/amendments" in api_src
    assert "setInterval" not in src, "ParliamentWorkspace.tsx must remain event-driven with zero setInterval polling"
    assert not re.search(r"\bfetch\s*\(", src), "ParliamentWorkspace.tsx must use web/src/api.ts rather than raw fetch()"
