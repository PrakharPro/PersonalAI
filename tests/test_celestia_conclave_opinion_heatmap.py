from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
MATRIX_TS = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "conclaveVoteMatrix.ts"
)
CONCLAVES_WS_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ConclavesWorkspace.tsx"
)
WEB_SERVER_PY = REPO_ROOT / "core" / "web_server.py"


def _run_matrix_ts(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure conclaveVoteMatrix.ts helpers via Node 24 native TS stripping."""
    module_url = MATRIX_TS.as_uri()
    js = (
        "import { "
        "buildConclaveVoteMatrix, "
        "OPINION_STANCE_FILTERS, OPINION_STATUS_FILTERS, "
        "classifyOpinionStance, matchesOpinionStatusFilter, "
        "computePollingBarWidths, getOpinionHeatTileStyle, "
        "filterOpinionHeatmapShades, buildConclaveOpinionHeatmap "
        f'}} from "{module_url}";\n'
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
    assert proc.returncode == 0, (
        f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def _sample_shades_status() -> dict[str, Any]:
    return {
        "ok": True,
        "shades": {
            "reason": {"id": "reason", "name": "Logos", "status": "active", "loyalty": 90, "resentment": 8},
            "time": {"id": "time", "name": "Istaroth", "status": "active", "loyalty": 84, "resentment": 12},
            "space": {"id": "space", "name": "Asmoday", "status": "active", "loyalty": 65, "resentment": 28},
            "life": {"id": "life", "name": "Naberius", "status": "censured", "loyalty": 40, "resentment": 62},
            "death": {"id": "death", "name": "Ronova", "status": "active", "loyalty": 50, "resentment": 55},
            "economy": {"id": "economy", "name": "Gremory", "status": "active", "loyalty": 92, "resentment": 4},
        },
        "parliament": {
            "advisory_shades": ["economy"],
            "political_calculus": {
                "reason": {"recommended_step": 0},
                "time": {"recommended_step": 1},
                "space": {"recommended_step": 2},
                "life": {"recommended_step": 4},
                "death": {"recommended_step": 3},
                "economy": {"recommended_step": 0},
            },
        },
    }


def _sample_sessions() -> list[dict[str, Any]]:
    return [
        # Active streaming session
        {
            "id": "mtg_active_1",
            "mode": "supervised_conclave",
            "topic": "Live Token Quorum",
            "caller_id": "reason",
            "invitee_ids": ["space", "time", "life", "death", "economy"],
            "status": "streaming",
            "isLive": True,
            "live": {
                "meetingId": "mtg_active_1",
                "activeSpeakerId": "time",
                "activeRound": 1,
                "maxRounds": 2,
            },
            "rsvps": {
                "space": {"decision": "accepted", "reply": "Here.", "score": 15},
                "time": {"decision": "accepted", "reply": "Here.", "score": 25},
                "life": {"decision": "accepted", "reply": "Here.", "score": 0},
                "death": {"decision": "rejected", "reply": "No.", "score": -20},
                "economy": {"decision": "accepted", "reply": "Observing.", "score": 10},
            },
            "transcript": [
                {"round": 1, "turn_seq": 1, "speaker_id": "reason", "stance": "accept", "text": "Support."},
                {"round": 1, "turn_seq": 2, "speaker_id": "time", "stance": "propose", "text": "Proposal."},
                {"round": 1, "turn_seq": 3, "speaker_id": "life", "stance": "reluctant", "text": "Unsure."},
                {"round": 1, "turn_seq": 4, "speaker_id": "space", "stance": "accept", "text": "Aligned."},
            ],
            "interventions": [],
        },
        # Pending session (awaiting throne stamp / pending accord)
        {
            "id": "mtg_pending_1",
            "mode": "unsupervised_conclave",
            "topic": "Pending Accord Review",
            "caller_id": "reason",
            "invitee_ids": ["space", "life", "death"],
            "status": "completed",
            "transcript": [
                {"round": 1, "turn_seq": 1, "speaker_id": "reason", "stance": "accept", "text": "Aye."},
                {"round": 1, "turn_seq": 2, "speaker_id": "space", "stance": "rebel", "text": "Nay."},
                {"round": 1, "turn_seq": 3, "speaker_id": "life", "stance": "negotiate", "text": "Terms?"},
                {"round": 1, "turn_seq": 4, "speaker_id": "death", "stance": "refuse", "text": "Reject."},
            ],
            "accord": {"summary": "Needs stamp", "approved": False, "approval_status": "pending"},
        },
        # Concluded approved session
        {
            "id": "mtg_closed_ok",
            "mode": "supervised_conclave",
            "topic": "Approved Charter",
            "caller_id": "time",
            "invitee_ids": ["reason", "space", "life", "economy"],
            "status": "completed",
            "transcript": [
                {"round": 1, "turn_seq": 1, "speaker_id": "time", "stance": "accept", "text": "Yes."},
                {"round": 1, "turn_seq": 2, "speaker_id": "reason", "stance": "refuse", "text": "No."},
                {"round": 1, "turn_seq": 3, "speaker_id": "space", "stance": "refuse", "text": "No."},
                {"round": 1, "turn_seq": 4, "speaker_id": "life", "stance": "accept", "text": "Yes."},
                {"round": 1, "turn_seq": 5, "speaker_id": "economy", "stance": "accept", "text": "Yes."},
            ],
            "accord": {"summary": "Ratified", "approved": True, "approval_status": "approved", "approved_by": "time"},
        },
        # Concluded vetoed session
        {
            "id": "mtg_closed_veto",
            "mode": "unsupervised_conclave",
            "topic": "Vetoed Motion",
            "caller_id": "life",
            "invitee_ids": ["death", "space"],
            "status": "completed",
            "transcript": [
                {"round": 1, "turn_seq": 1, "speaker_id": "life", "stance": "rebel", "text": "Nay."},
                {"round": 1, "turn_seq": 2, "speaker_id": "death", "stance": "accept", "text": "Aye."},
                {"round": 1, "turn_seq": 3, "speaker_id": "space", "stance": "abstain", "text": "Pass."},
            ],
            "accord": {"summary": "Vetoed", "approved": False, "approval_status": "vetoed", "approved_by": "life"},
        },
    ]


def test_classify_opinion_stance_precedence_and_aliases() -> None:
    out = _run_matrix_ts(
        """
        const cases = {
          vetoOverridesAccept: classifyOpinionStance({ accordAction: " Veto_Accord ", stance: "accept", hasTurns: true }),
          approveOverridesRebel: classifyOpinionStance({ accordAction: "APPROVE_ACCORD", stance: "rebel", hasTurns: true }),
          accordVetoShort: classifyOpinionStance({ accordAction: "veto", stance: "for" }),
          accordReject: classifyOpinionStance({ accordAction: "reject", accordStatus: "approved" }),
          accordApproveShort: classifyOpinionStance({ accordAction: "approve", stance: "against" }),
          accordRatify: classifyOpinionStance({ accordAction: "ratify", rsvpDecision: "rejected" }),
          accordStatusVetoed: classifyOpinionStance({ accordStatus: "vetoed", stance: "accept" }),
          accordStatusApproved: classifyOpinionStance({ accordStatus: "approved", stance: "refuse" }),
          stanceAgainst: classifyOpinionStance({ stance: "  Counter " }),
          stanceAbstain: classifyOpinionStance({ stance: "NEGOTIATE" }),
          stanceFor: classifyOpinionStance({ stance: "Decree" }),
          unknownStanceWithTurns: classifyOpinionStance({ stance: "pondering", hasTurns: true }),
          unknownStanceNoTurns: classifyOpinionStance({ stance: "pondering", hasTurns: false }),
          hasTurnsDefaultFor: classifyOpinionStance({ rsvpDecision: "rejected", hasTurns: true }),
          rsvpRejected: classifyOpinionStance({ rsvpDecision: "REJECTED" }),
          rsvpBlockedExile: classifyOpinionStance({ rsvpDecision: "blocked_exile" }),
          rsvpAccepted: classifyOpinionStance({ rsvpDecision: "accepted" }),
          rsvpMandatory: classifyOpinionStance({ rsvpDecision: "mandatory", isCaller: true }),
          callerFallbackFor: classifyOpinionStance({ isCaller: true }),
          emptyDefaultAbstain: classifyOpinionStance({}),
        };
        console.log(JSON.stringify(cases));
        """
    )
    assert out == {
        "vetoOverridesAccept": "against",
        "approveOverridesRebel": "for",
        "accordVetoShort": "against",
        "accordReject": "against",
        "accordApproveShort": "for",
        "accordRatify": "for",
        "accordStatusVetoed": "against",
        "accordStatusApproved": "for",
        "stanceAgainst": "against",
        "stanceAbstain": "abstain",
        "stanceFor": "for",
        "unknownStanceWithTurns": "for",
        "unknownStanceNoTurns": "abstain",
        "hasTurnsDefaultFor": "for",
        "rsvpRejected": "against",
        "rsvpBlockedExile": "against",
        "rsvpAccepted": "abstain",
        "rsvpMandatory": "abstain",
        "callerFallbackFor": "for",
        "emptyDefaultAbstain": "abstain",
    }


def test_compute_polling_bar_widths_determinism_and_edge_cases() -> None:
    out = _run_matrix_ts(
        """
        console.log(JSON.stringify({
          zero: computePollingBarWidths(0, 0, 0),
          allFor: computePollingBarWidths(5, 0, 0),
          allAgainst: computePollingBarWidths(0, 4, 0),
          allAbstain: computePollingBarWidths(0, 0, 3),
          threeWayTie: computePollingBarWidths(1, 1, 1),
          twoOneZero: computePollingBarWidths(2, 1, 0),
          oneTwoZero: computePollingBarWidths(1, 2, 0),
          sevenFiveThree: computePollingBarWidths(7, 5, 3),
          oddSplit: computePollingBarWidths(1, 1, 0),
          zeroBucketStaysZero: computePollingBarWidths(1, 0, 2),
          sanitizedNeg: computePollingBarWidths(-3, 2, 1),
          sanitizedNonFinite: computePollingBarWidths(Number.NaN, Number.POSITIVE_INFINITY, 2.9),
          allInvalid: computePollingBarWidths(-1, Number.NaN, Number.NEGATIVE_INFINITY),
        }));
        """
    )
    assert out["zero"] == {"forPct": 0, "againstPct": 0, "abstainPct": 0, "total": 0}
    assert out["allFor"] == {"forPct": 100, "againstPct": 0, "abstainPct": 0, "total": 5}
    assert out["allAgainst"] == {"forPct": 0, "againstPct": 100, "abstainPct": 0, "total": 4}
    assert out["allAbstain"] == {"forPct": 0, "againstPct": 0, "abstainPct": 100, "total": 3}
    assert out["threeWayTie"] == {"forPct": 34, "againstPct": 33, "abstainPct": 33, "total": 3}
    assert out["twoOneZero"] == {"forPct": 67, "againstPct": 33, "abstainPct": 0, "total": 3}
    assert out["oneTwoZero"] == {"forPct": 33, "againstPct": 67, "abstainPct": 0, "total": 3}
    assert out["oddSplit"] == {"forPct": 50, "againstPct": 50, "abstainPct": 0, "total": 2}
    assert out["zeroBucketStaysZero"]["againstPct"] == 0
    assert out["zeroBucketStaysZero"]["forPct"] + out["zeroBucketStaysZero"]["abstainPct"] == 100
    assert out["sanitizedNeg"] == {"forPct": 0, "againstPct": 67, "abstainPct": 33, "total": 3}
    assert out["sanitizedNonFinite"] == {"forPct": 0, "againstPct": 0, "abstainPct": 100, "total": 2}
    assert out["allInvalid"] == {"forPct": 0, "againstPct": 0, "abstainPct": 0, "total": 0}

    s753 = out["sevenFiveThree"]
    assert s753["total"] == 15
    assert s753["forPct"] + s753["againstPct"] + s753["abstainPct"] == 100
    for key in ("forPct", "againstPct", "abstainPct"):
        assert isinstance(s753[key], int)
        assert 0 <= s753[key] <= 100


def test_opinion_heatmap_status_and_stance_filters() -> None:
    out = _run_matrix_ts(
        """
        const matrix = buildConclaveVoteMatrix(input.sessions, input.shadesStatus);
        const snapshotBefore = JSON.stringify(matrix);
        const hmAll = buildConclaveOpinionHeatmap(matrix, { statusFilter: "all", stanceFilter: "all" });
        const hmActive = buildConclaveOpinionHeatmap(matrix, { statusFilter: "active", stanceFilter: "all" });
        const hmConcluded = buildConclaveOpinionHeatmap(matrix, { statusFilter: "concluded", stanceFilter: "all" });
        const hmFor = buildConclaveOpinionHeatmap(matrix, { statusFilter: "all", stanceFilter: "for" });
        const hmAgainst = buildConclaveOpinionHeatmap(matrix, { statusFilter: "all", stanceFilter: "against" });
        const hmAbstain = buildConclaveOpinionHeatmap(matrix, { statusFilter: "all", stanceFilter: "abstain" });
        const snapshotAfter = JSON.stringify(matrix);
        const matchChecks = {
          activeIncludesActive: matchesOpinionStatusFilter("active", "active"),
          activeIncludesPending: matchesOpinionStatusFilter("pending", "active"),
          activeExcludesClosed: matchesOpinionStatusFilter("closed", "active"),
          concludedIncludesClosed: matchesOpinionStatusFilter("closed", "concluded"),
          concludedExcludesActive: matchesOpinionStatusFilter("active", "concluded"),
          concludedExcludesPending: matchesOpinionStatusFilter("pending", "concluded"),
        };
        const filteredDirect = filterOpinionHeatmapShades(hmAll.allShades, "against").map((e) => e.shadeId);
        console.log(JSON.stringify({
          mutated: snapshotBefore !== snapshotAfter,
          stanceFilters: OPINION_STANCE_FILTERS,
          statusFilters: OPINION_STATUS_FILTERS,
          matchChecks,
          hmAll,
          hmActive,
          hmConcluded,
          hmForIds: hmFor.visibleShades.map((s) => s.shadeId),
          hmAgainstIds: hmAgainst.visibleShades.map((s) => s.shadeId),
          hmAbstainIds: hmAbstain.visibleShades.map((s) => s.shadeId),
          filteredDirect,
        }));
        """,
        {"sessions": _sample_sessions(), "shadesStatus": _sample_shades_status()},
    )
    assert out["mutated"] is False
    assert [f["id"] for f in out["stanceFilters"]] == ["all", "for", "against", "abstain"]
    assert [f["id"] for f in out["statusFilters"]] == ["all", "active", "concluded"]
    assert out["matchChecks"] == {
        "activeIncludesActive": True,
        "activeIncludesPending": True,
        "activeExcludesClosed": False,
        "concludedIncludesClosed": True,
        "concludedExcludesActive": False,
        "concludedExcludesPending": False,
    }

    hm_all = out["hmAll"]
    hm_active = out["hmActive"]
    hm_concluded = out["hmConcluded"]

    assert hm_all["statusCounts"] == {"all": 4, "active": 2, "concluded": 2}
    assert hm_all["statusCounts"]["all"] == hm_all["statusCounts"]["active"] + hm_all["statusCounts"]["concluded"]
    assert hm_active["matchedConclaves"] == 2
    assert hm_active["activeConclavesCount"] == 1
    assert hm_concluded["matchedConclaves"] == 2
    assert hm_concluded["activeConclavesCount"] == 0

    # Aggregate counts across active + concluded equal total
    for key in ("forCount", "againstCount", "abstainCount"):
        assert hm_all["aggregateCounts"][key] == (
            hm_active["aggregateCounts"][key] + hm_concluded["aggregateCounts"][key]
        )

    # Bar widths match per-shade totals & aggregate sum
    for model in (hm_all, hm_active, hm_concluded):
        agg = model["aggregateBars"]
        assert agg["forPct"] + agg["againstPct"] + agg["abstainPct"] == 100
        for shade in model["allShades"]:
            bars = shade["bars"]
            if bars["total"] > 0:
                assert bars["forPct"] + bars["againstPct"] + bars["abstainPct"] == 100

    # Stance filters match stanceCounts
    assert len(out["hmForIds"]) == hm_all["stanceCounts"]["for"]
    assert len(out["hmAgainstIds"]) == hm_all["stanceCounts"]["against"]
    assert len(out["hmAbstainIds"]) == hm_all["stanceCounts"]["abstain"]
    assert out["filteredDirect"] == out["hmAgainstIds"]

    # First row is mtg_active_1 -> reason/space/time are for, life/economy abstain, death against
    assert set(out["hmForIds"]) == {"reason", "space", "time"}
    assert set(out["hmAgainstIds"]) == {"death"}
    assert set(out["hmAbstainIds"]) == {"life", "economy"}


def test_opinion_heatmap_focus_conclave_momentum_and_heat_styles() -> None:
    # Build 8 sessions to confirm recentCells cap at 6
    many_sessions = _sample_sessions()
    for i in range(4):
        many_sessions.append(
            {
                "id": f"mtg_extra_{i}",
                "mode": "unsupervised_conclave",
                "topic": f"Extra Check {i}",
                "caller_id": "reason",
                "invitee_ids": ["space"],
                "status": "completed",
                "transcript": [
                    {"round": 1, "turn_seq": 1, "speaker_id": "reason", "stance": "accept", "text": "Yes."},
                    {"round": 1, "turn_seq": 2, "speaker_id": "space", "stance": "accept", "text": "Yes."},
                ],
                "accord": {"summary": "OK", "approved": True, "approval_status": "approved"},
            }
        )

    out = _run_matrix_ts(
        """
        const matrix = buildConclaveVoteMatrix(input.sessions, input.shadesStatus);
        const focused = buildConclaveOpinionHeatmap(matrix, {
          statusFilter: "all",
          stanceFilter: "all",
          focusConclaveId: "mtg_closed_ok",
        });
        const emptyMatrix = buildConclaveVoteMatrix([], null);
        const emptyHeatmap = buildConclaveOpinionHeatmap(emptyMatrix);
        const styles = {
          forLow: getOpinionHeatTileStyle("for", 0),
          forHigh: getOpinionHeatTileStyle("for", 1),
          forOver: getOpinionHeatTileStyle("for", 99),
          against: getOpinionHeatTileStyle("against", 0.5),
          abstain: getOpinionHeatTileStyle("abstain", 0.5),
          uninvolved: getOpinionHeatTileStyle("uninvolved", 0.8),
        };
        console.log(JSON.stringify({ focused, emptyHeatmap, styles }));
        """,
        {"sessions": many_sessions, "shadesStatus": _sample_shades_status()},
    )
    by_id = {s["shadeId"]: s for s in out["focused"]["allShades"]}

    # In mtg_closed_ok: reason refused, life accepted, death did not participate (falls back to mtg_active_1 -> against)
    assert by_id["reason"]["currentStance"] == "against"
    assert by_id["reason"]["latestConclaveId"] == "mtg_closed_ok"
    assert by_id["life"]["currentStance"] == "for"
    assert by_id["life"]["latestConclaveId"] == "mtg_closed_ok"
    assert by_id["death"]["currentStance"] == "against"
    assert by_id["death"]["latestConclaveId"] == "mtg_active_1"

    # Bounds & recentCells cap
    for shade in out["focused"]["allShades"]:
        assert -100 <= shade["momentumScore"] <= 100
        assert 0.0 <= shade["heatIntensity"] <= 1.0
        assert len(shade["recentCells"]) <= 6
    assert len(by_id["reason"]["recentCells"]) == 6

    # Empty sessions -> zeroed deterministic heatmap with 6 uninvolved shades
    empty = out["emptyHeatmap"]
    assert empty["totalConclaves"] == 0
    assert empty["matchedConclaves"] == 0
    assert empty["aggregateBars"] == {"forPct": 0, "againstPct": 0, "abstainPct": 0, "total": 0}
    assert len(empty["allShades"]) == 6
    assert all(s["currentStance"] == "uninvolved" and s["momentumScore"] == 0 and s["heatIntensity"] == 0 for s in empty["allShades"])

    # Heat tile styles distinct and clamped
    styles = out["styles"]
    assert "rgba(52, 211, 153" in styles["forLow"]["backgroundColor"]
    assert styles["forHigh"]["backgroundColor"] == styles["forOver"]["backgroundColor"]
    assert styles["forLow"]["backgroundColor"] != styles["forHigh"]["backgroundColor"]
    assert "rgba(244, 93, 116" in styles["against"]["backgroundColor"]
    assert "rgba(240, 180, 41" in styles["abstain"]["backgroundColor"]
    assert styles["uninvolved"]["backgroundColor"] == "var(--cel-void)"


def test_purity_zero_polling_workspace_wiring_and_no_new_routes() -> None:
    src = MATRIX_TS.read_text(encoding="utf-8")
    ws = CONCLAVES_WS_TSX.read_text(encoding="utf-8")

    imports = re.findall(r"^\s*import\b.*$", src, flags=re.MULTILINE)
    assert imports, "Expected import type statement in conclaveVoteMatrix.ts"
    for line in imports:
        assert line.lstrip().startswith("import type "), f"Non-type import forbidden: {line!r}"

    for forbidden in ("setInterval", "setTimeout", "fetch(", "window.", "document.", '"react"', "'react'"):
        assert forbidden not in src, f"Forbidden token {forbidden!r} in conclaveVoteMatrix.ts"

    assert "setInterval" not in ws, "Polling via setInterval is forbidden in ConclavesWorkspace.tsx"
    assert not re.search(r"\bfetch\s*\(", ws), "Direct fetch() is forbidden in ConclavesWorkspace.tsx"

    for snippet in (
        "ConclaveOpinionHeatmap",
        "buildConclaveOpinionHeatmap",
        "OPINION_STANCE_FILTERS",
        "OPINION_STATUS_FILTERS",
        'aria-label="Conclave Live Opinion Heatmap"',
        'aria-label="Filter opinion heatmap by status"',
        'aria-label="Filter opinion heatmap by stance"',
        'data-testid="conclave-opinion-heatmap-grid"',
    ):
        assert snippet in ws, f"Missing expected wiring {snippet!r} in ConclavesWorkspace.tsx"

    srv = WEB_SERVER_PY.read_text(encoding="utf-8")
    assert "/api/celestia/conclaves" not in srv


def test_standalone_tsc_on_vote_matrix_module() -> None:
    tsc_cmd = ["cmd.exe", "/c", "tsc"] if sys.platform == "win32" else ["tsc"]
    cmd = [
        *tsc_cmd,
        "--noEmit",
        "--strict",
        "--target",
        "ES2022",
        "--module",
        "ESNext",
        "--moduleResolution",
        "bundler",
        "--skipLibCheck",
        str(MATRIX_TS),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        shell=False,
    )
    assert proc.returncode == 0, f"standalone tsc failed:\n{proc.stdout}\n{proc.stderr}"
