from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient

from core.bus import EventBus
from core.celestia_parliament import CelestiaParliamentEngine
from core.memory import MemoryStore
from core.shade_conclave import ShadeConclaveManager
from core.shades import HeavenlyPrinciples
from core.token_optimizer import TokenOptimizer
from core.web_server import WorkbenchContext, build_workbench_app

REPO_ROOT = Path(__file__).resolve().parent.parent
THRONE_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ThroneWorkspace.tsx"
)
PURE_START = "// @shade-command-center-pure:start"
PURE_END = "// @shade-command-center-pure:end"


class _RecordingBus(EventBus):
    def __init__(self) -> None:
        super().__init__()
        self.recorded: list[tuple[str, dict[str, Any]]] = []

    def emit_nowait(self, event: Any) -> None:
        self.recorded.append((str(event.topic), dict(event.payload)))


def _extract_pure_ts_module(tmp_path: Path) -> Path:
    src = THRONE_TSX.read_text(encoding="utf-8")
    assert PURE_START in src and PURE_END in src
    block = src.split(PURE_START, 1)[1].split(PURE_END, 1)[0]
    mod_path = tmp_path / "shade_command_center_pure.ts"
    mod_path.write_text(block.strip() + "\n", encoding="utf-8")
    return mod_path


def _run_pure_ts(tmp_path: Path, script_body: str, payload: dict[str, Any] | None = None) -> Any:
    mod_path = _extract_pure_ts_module(tmp_path)
    js = (
        "import { computeShadeLiveStatus, summarizeCommandCenterStatus, "
        f'dispatchShadeQuickCommand }} from "{mod_path.as_uri()}";\n'
        f"const input = {json.dumps(payload or {})};\n"
        f"{script_body}\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        shell=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_live_status_badge_priority_and_summary_counts(tmp_path: Path) -> None:
    out = _run_pure_ts(
        tmp_path,
        """
        const cases = {
          decree: computeShadeLiveStatus({
            shadeId: "reason", status: "exiled", inLiveConclave: true,
            cooldownRemainingS: 30, activeRunId: "r1", activeRunPhase: "streaming",
            activeDecreeStage: true,
          }),
          streaming: computeShadeLiveStatus({
            shadeId: "space", status: "censured", inLiveConclave: true,
            activeRunId: "r2", activeRunPhase: "streaming",
          }),
          working: computeShadeLiveStatus({
            shadeId: "time", status: "active", activeRunId: "r3", activeRunPhase: "thinking",
          }),
          terminalRunIgnored: computeShadeLiveStatus({
            shadeId: "life", status: "active", moodState: "composed",
            activeRunId: "r4", activeRunPhase: "completed",
          }),
          exiled: computeShadeLiveStatus({
            shadeId: "death", status: "exiled", inLiveConclave: true,
            cooldownRemainingS: 15, sanctioned: true,
          }),
          conclave: computeShadeLiveStatus({
            shadeId: "economy", status: "censured", inLiveConclave: true,
            cooldownRemainingS: 20, sanctioned: true,
          }),
          cooldown: computeShadeLiveStatus({
            shadeId: "reason", status: "active", cooldownRemainingS: 31.2,
            sanctioned: true,
          }),
          sanctioned: computeShadeLiveStatus({
            shadeId: "space", status: "stripped", sanctioned: true,
          }),
          stripped: computeShadeLiveStatus({
            shadeId: "life", status: "stripped",
          }),
          censured: computeShadeLiveStatus({
            shadeId: "time", status: "censured", overSoftCap: true,
          }),
          overCap: computeShadeLiveStatus({
            shadeId: "economy", status: "active", overSoftCap: true,
          }),
          active: computeShadeLiveStatus({
            shadeId: "reason", status: "active", moodState: "focused",
          }),
        };
        const summary = summarizeCommandCenterStatus([
          cases.decree,
          cases.conclave,
          cases.exiled,
          cases.sanctioned,
          cases.overCap,
          cases.active,
        ]);
        console.log(JSON.stringify({ cases, summary }));
        """,
    )

    c = out["cases"]
    assert (c["decree"]["label"], c["decree"]["tone"], c["decree"]["pulse"], c["decree"]["isWorking"]) == ("DECREE", "gold", True, True)
    assert (c["streaming"]["label"], c["streaming"]["tone"], c["streaming"]["pulse"], c["streaming"]["activeRunId"]) == ("STREAMING", "cyan", True, "r2")
    assert (c["working"]["label"], c["working"]["tone"], c["working"]["isWorking"]) == ("WORKING", "cyan", True)
    assert (c["terminalRunIgnored"]["label"], c["terminalRunIgnored"]["tone"], c["terminalRunIgnored"]["activeRunId"]) == ("ACTIVE", "ok", None)
    assert (c["exiled"]["label"], c["exiled"]["tone"], c["exiled"]["isExiled"]) == ("EXILED", "err", True)
    assert (c["conclave"]["label"], c["conclave"]["tone"], c["conclave"]["pulse"], c["conclave"]["inConclave"]) == ("CONCLAVE", "gold", True, True)
    assert (c["cooldown"]["label"], c["cooldown"]["tone"], c["cooldown"]["cooldownRemainingS"]) == ("CD 32s", "warn", 32)
    assert (c["sanctioned"]["label"], c["sanctioned"]["tone"]) == ("SANCTIONED", "err")
    assert (c["stripped"]["label"], c["stripped"]["tone"]) == ("STRIPPED", "err")
    assert (c["censured"]["label"], c["censured"]["tone"]) == ("CENSURED", "warn")
    assert (c["overCap"]["label"], c["overCap"]["tone"]) == ("OVER CAP", "warn")
    assert (c["active"]["label"], c["active"]["tone"], c["active"]["detail"]) == ("ACTIVE", "ok", "Ready \u00b7 focused")

    assert out["summary"] == {
        "totalCount": 6,
        "activeCount": 4,
        "workingCount": 1,
        "inConclaveCount": 2,
        "exiledCount": 2,
        "alertCount": 2,
    }


def test_quick_action_button_click_handlers_dispatch_and_error_handling(tmp_path: Path) -> None:
    out = _run_pure_ts(
        tmp_path,
        """
        const calls = [];
        const handlers = {
          summonActive: async (id) => { calls.push(["summonActive", id]); return { ok: true, message: `summoned ${id}` }; },
          pardonExiled: async (id) => { calls.push(["pardonExiled", id]); return { ok: true, message: `pardoned ${id}` }; },
          cancelActiveRun: async (runId) => { calls.push(["cancelActiveRun", runId]); },
          exileShade: async (id) => { calls.push(["exileShade", id]); return { ok: true, message: `exiled ${id}` }; },
          checkStatus: async (id) => { calls.push(["checkStatus", id]); return { ok: true, message: `checked ${id}` }; },
          recallMemory: async (id) => { calls.push(["recallMemory", id]); return { ok: true, message: `recalled ${id}` }; },
        };

        const activeBadge = computeShadeLiveStatus({ shadeId: "reason", status: "active" });
        const exiledBadge = computeShadeLiveStatus({ shadeId: "death", status: "exiled" });
        const workingBadge = computeShadeLiveStatus({ shadeId: "space", status: "active", activeRunId: "run_99", activeRunPhase: "streaming" });

        const rSummonActive = await dispatchShadeQuickCommand("summon", activeBadge, handlers);
        const rSummonExiled = await dispatchShadeQuickCommand("summon", exiledBadge, handlers);
        const rDismissActive = await dispatchShadeQuickCommand("dismiss", activeBadge, handlers);
        const rDismissWorking = await dispatchShadeQuickCommand("dismiss", workingBadge, handlers);
        const rDismissExiled = await dispatchShadeQuickCommand("dismiss", exiledBadge, handlers);
        const rStatus = await dispatchShadeQuickCommand("status_check", activeBadge, handlers);
        const rMemory = await dispatchShadeQuickCommand("memory_recall", activeBadge, handlers);

        const rError = await dispatchShadeQuickCommand("status_check", activeBadge, {
          ...handlers,
          checkStatus: async () => { throw new Error("network down"); },
        });

        console.log(JSON.stringify({
          calls,
          rSummonActive,
          rSummonExiled,
          rDismissActive,
          rDismissWorking,
          rDismissExiled,
          rStatus,
          rMemory,
          rError,
        }));
        """,
    )

    assert out["calls"] == [
        ["summonActive", "reason"],
        ["pardonExiled", "death"],
        ["exileShade", "reason"],
        ["cancelActiveRun", "run_99"],
        ["exileShade", "space"],
        ["checkStatus", "reason"],
        ["recallMemory", "reason"],
    ]
    assert out["rSummonActive"]["ok"] is True and out["rSummonActive"]["message"] == "summoned reason"
    assert out["rSummonExiled"]["ok"] is True and out["rSummonExiled"]["message"] == "pardoned death"
    assert out["rDismissActive"]["ok"] is True and out["rDismissActive"]["message"] == "exiled reason"
    assert out["rDismissWorking"]["ok"] is True and out["rDismissWorking"]["message"] == "exiled space"
    assert out["rDismissExiled"] == {
        "ok": True,
        "action": "dismiss",
        "shadeId": "death",
        "message": "Shade is already exiled.",
    }
    assert out["rStatus"]["ok"] is True and out["rStatus"]["message"] == "checked reason"
    assert out["rMemory"]["ok"] is True and out["rMemory"]["message"] == "recalled reason"
    assert out["rError"] == {
        "ok": False,
        "action": "status_check",
        "shadeId": "reason",
        "message": "network down",
        "error": "network down",
    }


def test_shade_command_center_backend_endpoints_and_live_events(tmp_path: Path) -> None:
    bus = _RecordingBus()
    opt = TokenOptimizer(state_path=tmp_path / "opt.json", event_bus=bus)
    hp = HeavenlyPrinciples(state_path=tmp_path / "hp.json", event_bus=bus, token_optimizer=opt)
    conclave = ShadeConclaveManager(
        hp, archive_path=tmp_path / "conclaves.jsonl", event_bus=bus, token_optimizer=opt
    )
    parliament = CelestiaParliamentEngine(
        hp, state_path=tmp_path / "parliament.json", event_bus=bus
    )

    with hp._lock:
        hp._shades["reason"]["memories"] = [
            {
                "id": "mem_1",
                "ts": "2026-12-20T10:00:00Z",
                "kind": "triumph",
                "weight": 5,
                "pinned": False,
                "count": 1,
                "actors": ["reason"],
                "summary": "Verified cache invariants.",
            },
            {
                "id": "mem_2",
                "ts": "2026-12-22T12:00:00Z",
                "kind": "redemption",
                "weight": 9,
                "pinned": True,
                "count": 2,
                "actors": ["reason", "time"],
                "summary": "Passed Throne review cleanly.",
            },
        ]
        hp._persist_locked()

    mem = MemoryStore(db_path=tmp_path / "wb.db")
    mem.initialize()
    try:
        state = SimpleNamespace(
            trust_mode="full_auto",
            active_thread_id="default",
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
        )
        wctx = WorkbenchContext(
            bus=bus,
            state=state,
            memory=mem,
            token_optimizer=opt,
            heavenly_principles=hp,
            shade_conclave=conclave,
            celestia_parliament=parliament,
            repo_root=tmp_path,
            web_dist_dir=REPO_ROOT / "web" / "dist",
        )
        client = TestClient(build_workbench_app(wctx))

        # 1. Status check endpoints
        r_status = client.get("/api/shades/status")
        assert r_status.status_code == 200
        assert r_status.json()["ok"] is True
        assert "reason" in r_status.json()["shades"]

        r_roster = client.get("/api/celestia/throne/summonable-shades")
        assert r_roster.status_code == 200
        assert r_roster.json()["ok"] is True
        assert len(r_roster.json()["shades"]) == 6

        # 2. Summon active shade
        r_summon = client.post("/api/celestia/throne/summon-ritual", json={"shade_id": "reason"})
        assert r_summon.status_code == 200
        assert r_summon.json()["ok"] is True
        assert r_summon.json()["shade_id"] == "reason"
        assert any(
            t == "celestia.meeting.shade_summoned" and p.get("shade_id") == "reason"
            for t, p in bus.recorded
        )

        # 3. Memory recall dossier endpoint
        r_mem = client.get("/api/shades/reason/dossier?limit_interactions=8")
        assert r_mem.status_code == 200
        d = r_mem.json()
        assert d["ok"] is True
        assert d["memory_total"] == 2
        assert d["memory_pinned_count"] == 1
        assert [m["id"] for m in d["memory_highlights"]] == ["mem_2", "mem_1"]

        # 4. Dismiss shade (exile)
        r_exile = client.post(
            "/api/shades/tribunal",
            json={"action": "exile", "shade_id": "reason", "reason": "Test dismiss"},
        )
        assert r_exile.status_code == 200
        assert r_exile.json()["status"]["shades"]["reason"]["status"] == "exiled"
        assert any(
            t == "celestia.edict.issued"
            and p.get("edict", {}).get("action") == "exile"
            and p.get("edict", {}).get("shade_id") == "reason"
            for t, p in bus.recorded
        )

        # 5. Summon / recall exiled shade (pardon)
        r_pardon = client.post(
            "/api/shades/tribunal",
            json={"action": "pardon", "shade_id": "reason", "reason": "Test recall"},
        )
        assert r_pardon.status_code == 200
        assert r_pardon.json()["status"]["shades"]["reason"]["status"] == "active"
    finally:
        mem.close()


def test_throne_workspace_command_center_wiring_and_zero_polling() -> None:
    throne_src = THRONE_TSX.read_text(encoding="utf-8")

    # Zero polling loops or direct fetch calls in ThroneWorkspace.tsx
    assert "setInterval" not in throne_src
    assert not re.search(r"\bfetch\s*\(", throne_src)

    for snippet in (
        "export function ShadeCommandCenter",
        "<ShadeCommandCenter",
        'aria-label="Shade Command Center"',
        'data-testid="shade-command-center"',
        'data-testid="shade-cmd-summon"',
        'data-testid="shade-cmd-dismiss"',
        'data-testid="shade-cmd-status"',
        'data-testid="shade-cmd-memory"',
        'data-testid="shade-cmd-feedback"',
        'data-testid="shade-cmd-memory-panel"',
        "eventsWsConnected",
        "celestiaRuns",
        "liveConclaves",
        "activeDecree",
        "shadesStatus",
        "dispatchShadeQuickCommand",
        "runTribunalAction",
        "refreshShadesStatus",
        "fetchShadeDossier",
        "onSummonShade",
        "cancelCelestiaRun",
    ):
        assert snippet in throne_src, f"Missing {snippet!r} in ThroneWorkspace.tsx"
