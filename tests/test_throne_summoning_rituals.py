from __future__ import annotations

import inspect
import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.memory import MemoryStore
from core.shade_conclave import (
    DEFAULT_RITUAL_ESSENCE_POOL,
    SHADE_SUMMON_RITUAL_CONFIG,
    ShadeConclaveManager,
)
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
SUMMON_TS = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "summoningRituals.ts"
)
THRONE_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ThroneWorkspace.tsx"
)


class _RecordingBus(EventBus):
    def __init__(self) -> None:
        super().__init__()
        self.recorded: list[tuple[str, dict[str, Any]]] = []

    def emit_nowait(self, event: Any) -> None:
        self.recorded.append((str(event.topic), dict(event.payload)))


def _make_stack(tmp_path: Path):
    bus = _RecordingBus()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(
        hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt
    )
    return bus, opt, hp, conclave


def _run_summon_ts(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    module_url = SUMMON_TS.as_uri()
    js = (
        "import { createInitialSummonRitualState, applySummonableRoster, "
        "beginSummonRitual, advanceRitualProgress, completeSummonRitual, "
        "failSummonRitual, tickCooldowns, hasActiveCooldowns, formatCooldownLabel } "
        f'from "{module_url}";\n'
        f"const input = {json.dumps(payload or {})};\n"
        f"{script_body}\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        shell=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_summon_shade_helper_is_thin_and_core_lifecycle(tmp_path: Path) -> None:
    lines = inspect.getsourcelines(ShadeConclaveManager.summon_shade)[0]
    assert len(lines) < 60, f"summon_shade must stay < 60 LOC, got {len(lines)}"

    bus, _opt, hp, conclave = _make_stack(tmp_path)
    t0 = 1_700_000_000.0

    # Initial roster has all 6 shades available and full essence pool
    roster0 = conclave.list_summonable_shades(now=t0)
    assert roster0["ok"] is True
    assert roster0["ritual_essence"] == DEFAULT_RITUAL_ESSENCE_POOL
    assert roster0["max_ritual_essence"] == DEFAULT_RITUAL_ESSENCE_POOL
    assert len(roster0["shades"]) == 6
    assert all(s["available"] for s in roster0["shades"])

    # Auto-creates supervised conclave when none is active and accepts alias
    res1 = conclave.summon_shade("logos", reason="Urgent theorem review", now=t0)
    assert res1["ok"] is True
    assert res1["shade_id"] == "reason"
    assert res1["cost_deducted"] == SHADE_SUMMON_RITUAL_CONFIG["reason"]["ritual_cost"]
    assert res1["ritual_essence_remaining"] == DEFAULT_RITUAL_ESSENCE_POOL - 25
    assert res1["cooldown_remaining_s"] == 45
    assert "reason" in res1["attendees"]
    assert any(t == "celestia.meeting.shade_summoned" and p["shade_id"] == "reason" for t, p in bus.recorded)

    mid = res1["conclave_id"]

    # Cooldown enforced before expiry
    with pytest.raises(ValueError, match="cooldown"):
        conclave.summon_shade("reason", conclave_id=mid, now=t0 + 10)

    # Summoning another shade into the active conclave appends attendee and decrements essence
    res2 = conclave.summon_shade("space", conclave_id=mid, now=t0 + 5)
    assert res2["conclave_id"] == mid
    assert set(res2["attendees"]) >= {"reason", "space"}
    assert res2["ritual_essence_remaining"] == DEFAULT_RITUAL_ESSENCE_POOL - 45

    # Roster reflects remaining cooldowns and already-in-conclave flags
    roster1 = conclave.list_summonable_shades(conclave_id=mid, now=t0 + 20)
    by_id = {s["id"]: s for s in roster1["shades"]}
    assert by_id["reason"]["cooldown_remaining_s"] == 25
    assert by_id["reason"]["unavailable_reason"] == "on_cooldown"
    assert by_id["reason"]["already_in_conclave"] is True
    assert by_id["space"]["cooldown_remaining_s"] == 20
    assert by_id["time"]["available"] is True

    # Already attending rejected once cooldown expires
    with pytest.raises(ValueError, match="already attending"):
        conclave.summon_shade("reason", conclave_id=mid, now=t0 + 50)

    # Unknown conclave raises LookupError
    with pytest.raises(LookupError):
        conclave.summon_shade("time", conclave_id="mtg_missing", now=t0 + 50)

    # Exiled shade cannot be summoned
    hp.exile_shade("life", reason="test exile")
    with pytest.raises(ValueError, match="exiled"):
        conclave.summon_shade("life", conclave_id=mid, now=t0 + 50)

    # Non-shade entity rejected
    with pytest.raises(ValueError):
        conclave.summon_shade("heavenly_principles", now=t0 + 50)

    # Insufficient essence rejected
    conclave._ritual_essence = 10
    with pytest.raises(ValueError, match="Insufficient ritual essence"):
        conclave.summon_shade("economy", conclave_id=mid, now=t0 + 50)


def test_summoning_endpoints_contract_and_error_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus, opt, hp, conclave = _make_stack(tmp_path)
    handle = conclave.prepare_meeting(
        "heavenly_principles",
        ["time"],
        topic="Live Tribunal Conclave",
        supervised=True,
        meeting_id="mtg_live_ritual",
    )
    handle.record["attendees"] = ["time"]

    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    try:
        state = SimpleNamespace(
            trust_mode="full_auto",
            active_thread_id="default",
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
            web_dist_dir=REPO_ROOT / "web" / "dist",
        )
        client = TestClient(build_workbench_app(wctx))

        # Both canonical and /api aliases return matching summonable rosters
        for prefix in ("/celestia/throne", "/api/celestia/throne"):
            r = client.get(f"{prefix}/summonable-shades?conclave_id=mtg_live_ritual")
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is True
            assert data["active_conclave_id"] == "mtg_live_ritual"
            assert data["ritual_essence"] == 100
            assert len(data["shades"]) == 6

        # Missing shade_id -> 400
        assert client.post("/celestia/throne/summon-ritual", json={}).status_code == 400

        # Invalid shade_id -> 400
        assert (
            client.post(
                "/celestia/throne/summon-ritual",
                json={"shade_id": "unknown_shade", "conclave_id": "mtg_live_ritual"},
            ).status_code
            == 400
        )

        # Unknown conclave_id -> 404
        assert (
            client.post(
                "/api/celestia/throne/summon-ritual",
                json={"shade_id": "reason", "conclave_id": "mtg_nope"},
            ).status_code
            == 404
        )

        # Successful summon via canonical route
        r_sum = client.post(
            "/celestia/throne/summon-ritual",
            json={"shade_id": "reason", "conclave_id": "mtg_live_ritual", "reason": "Verify logic"},
        )
        assert r_sum.status_code == 200
        body = r_sum.json()
        assert body["ok"] is True
        assert body["shade_id"] == "reason"
        assert body["ritual_essence_remaining"] == 75
        assert body["cooldown_remaining_s"] > 0
        assert body["roster"]["ritual_essence"] == 75

        # Subsequent GET reflects decremented essence and cooldown
        r_after = client.get("/api/celestia/throne/summonable-shades?conclave_id=mtg_live_ritual")
        assert r_after.status_code == 200
        after_by_id = {s["id"]: s for s in r_after.json()["shades"]}
        assert r_after.json()["ritual_essence"] == 75
        assert after_by_id["reason"]["unavailable_reason"] == "on_cooldown"
        assert after_by_id["reason"]["already_in_conclave"] is True

        # Re-summoning during cooldown -> 409
        r_cd = client.post(
            "/api/celestia/throne/summon-ritual",
            json={"shade_id": "reason", "conclave_id": "mtg_live_ritual"},
        )
        assert r_cd.status_code == 409

        # Exiled shade -> 409
        hp.exile_shade("death", reason="banished")
        r_ex = client.post(
            "/celestia/throne/summon-ritual",
            json={"shade_id": "death", "conclave_id": "mtg_live_ritual"},
        )
        assert r_ex.status_code == 409

        # Unavailable ShadeConclaveManager -> 503
        import core.web_server as ws_mod

        monkeypatch.setattr(ws_mod, "_get_shade_conclave", lambda _wctx: None)
        assert client.get("/celestia/throne/summonable-shades").status_code == 503
        assert client.post("/celestia/throne/summon-ritual", json={"shade_id": "space"}).status_code == 503
    finally:
        mem.close()


def test_summoning_ui_state_transitions_and_cooldown_idle_termination() -> None:
    out = _run_summon_ts(
        """
        const t0 = 1700000000000;
        let st = createInitialSummonRitualState(null, null);
        const initCount = st.shades.length;
        const initEssence = st.ritualEssence;

        st = beginSummonRitual(st, "reason");
        const started = st.activeRitual;

        st = advanceRitualProgress(st, 60);
        const mid = st.activeRitual;

        st = completeSummonRitual(st, {
          ok: true,
          ritual_id: "rit_1",
          shade_id: "reason",
          shade_name: "Logos",
          ritual_name: "Syllogism Invocation",
          conclave_id: "mtg_1",
          conclave_topic: "Logic Trial",
          cost_deducted: 25,
          ritual_essence_remaining: 75,
          max_ritual_essence: 100,
          cooldown_s: 45,
          cooldown_remaining_s: 45,
          cooldown_expires_at: new Date(t0 + 45000).toISOString(),
          attendees: ["reason"],
          shade_status: "active",
          summoned_at: new Date(t0).toISOString(),
        }, t0);

        const afterComplete = {
          essence: st.ritualEssence,
          progress: st.activeRitual.progressPct,
          phase: st.activeRitual.phase,
          toast: st.toast,
          reason: st.shades.find((s) => s.id === "reason"),
          hasCd: hasActiveCooldowns(st),
        };

        const ticked20 = tickCooldowns(st, t0 + 20000);
        const cd20 = ticked20.shades.find((s) => s.id === "reason").cooldown_remaining_s;

        const tickedDone = tickCooldowns(ticked20, t0 + 46000);
        const cdDone = tickedDone.shades.find((s) => s.id === "reason").cooldown_remaining_s;
        const hasCdAfter = hasActiveCooldowns(tickedDone);

        const failed = failSummonRitual(beginSummonRitual(tickedDone, "space"), "Low essence");

        console.log(JSON.stringify({
          initCount,
          initEssence,
          started,
          mid,
          afterComplete,
          cd20,
          cdDone,
          hasCdAfter,
          failedActive: failed.activeRitual,
          failedError: failed.error,
          fmt45: formatCooldownLabel(45),
          fmt75: formatCooldownLabel(75),
        }));
        """
    )

    assert out["initCount"] == 6
    assert out["initEssence"] == 100
    assert out["started"]["phase"] == "channeling"
    assert out["started"]["progressPct"] == 18
    assert out["mid"]["phase"] == "binding"
    assert out["mid"]["progressPct"] == 60
    assert out["afterComplete"]["essence"] == 75
    assert out["afterComplete"]["progress"] == 100
    assert out["afterComplete"]["phase"] == "complete"
    assert out["afterComplete"]["toast"]["shadeId"] == "reason"
    assert out["afterComplete"]["toast"]["costDeducted"] == 25
    assert out["afterComplete"]["reason"]["cooldown_remaining_s"] == 45
    assert out["afterComplete"]["reason"]["unavailable_reason"] == "on_cooldown"
    assert out["afterComplete"]["hasCd"] is True
    assert out["cd20"] == 25
    assert out["cdDone"] == 0
    assert out["hasCdAfter"] is False
    assert out["failedActive"] is None
    assert out["failedError"] == "Low essence"
    assert out["fmt45"] == "45s"
    assert out["fmt75"] == "1m 15s"


def test_throne_workspace_summoning_wiring_and_zero_polling() -> None:
    ts_src = SUMMON_TS.read_text(encoding="utf-8")
    throne_src = THRONE_TSX.read_text(encoding="utf-8")

    # Every import in summoningRituals.ts must be type-only for Node 24 stripping
    import_lines = re.findall(r"^\s*import\b.*$", ts_src, flags=re.MULTILINE)
    assert import_lines
    for line in import_lines:
        assert line.lstrip().startswith("import type "), f"Non-type import: {line}"

    # Zero polling intervals anywhere
    assert "setInterval" not in ts_src
    assert "setInterval" not in throne_src
    assert not re.search(r"\bfetch\s*\(", throne_src)

    # Required UI elements and hooks present
    for snippet in (
        'aria-label="Conclave Summoning Rituals Console"',
        'aria-label="Summoning ritual progress"',
        'aria-label="Summoning ritual completion toast"',
        'aria-label="Ritual essence pool"',
        'aria-label="Target active conclave"',
        "Summon Ritual",
        "handleSummonRitual",
        "loadSummonableShades",
        "invokeSummonRitual",
        "hasActiveCooldowns",
        "tickCooldowns",
    ):
        assert snippet in throne_src, f"Missing {snippet!r} in ThroneWorkspace.tsx"
