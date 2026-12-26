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
    """Execute pure conclaveVoteMatrix.ts directly via Node 24 native TS stripping."""
    module_url = MATRIX_TS.as_uri()
    js = (
        "import { "
        "MATRIX_MEMBER_IDS, VOTE_POSITION_META, FACTION_BLOC_META, CONCLAVE_STATUS_FILTERS, "
        "normalizeShadeKey, classifyShadeFactions, classifyConclaveStatus, "
        "deriveMemberVoteCell, buildConclaveVoteMatrix, filterVoteMatrixRows "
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


def test_pure_module_type_only_imports_and_zero_polling() -> None:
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


def test_vote_matrix_derives_for_against_abstain_and_precedence() -> None:
    sessions = [
        {
            "id": "mtg_live_precedence",
            "mode": "supervised_conclave",
            "topic": "Token Budget Guardrails",
            "caller_id": "logos",
            "invitee_ids": ["asmoday", "istaroth", "naberius", "ronova", "gremory"],
            "attendees": ["logos", "asmoday", "istaroth", "naberius"],
            "status": "streaming",
            "isLive": True,
            "live": {
                "meetingId": "mtg_live_precedence",
                "activeSpeakerId": "@istaroth",
                "activeRound": 2,
                "maxRounds": 3,
            },
            "rsvps": {
                "asmoday": {"decision": "accepted", "reply": "Joining.", "score": 20},
                "istaroth": {"decision": "accepted", "reply": "Here.", "score": 25},
                "naberius": {"decision": "accepted", "reply": "Fine.", "score": 5},
                "ronova": {"decision": "rejected", "reply": "Hard pass.", "score": -20},
                "gremory": {"decision": "accepted", "reply": "Observing.", "score": 15},
            },
            "transcript": [
                # reason: R1 accept -> overridden by explicit veto_accord intervention
                {"round": 1, "turn_seq": 1, "speaker_id": "logos", "stance": "accept", "text": "Open."},
                # space: R1 accept -> R2 rebel flips to against
                {"round": 1, "turn_seq": 2, "speaker_id": "space", "stance": "accept", "text": "Okay."},
                {"round": 2, "turn_seq": 3, "speaker_id": "space", "stance": "rebel", "text": "No!"},
                # time: R1 propose -> for & currently speaking
                {"round": 1, "turn_seq": 4, "speaker_id": "time", "stance": "propose", "text": "Plan."},
                # life: R1 reluctant -> abstain
                {"round": 1, "turn_seq": 5, "speaker_id": "life", "stance": "reluctant", "text": "Maybe."},
            ],
            "interventions": [
                {"ts": "2026-12-26T00:00:00Z", "actor": "reason", "action": "veto_accord"},
            ],
        },
        {
            "id": "mtg_exile_and_uninvolved",
            "mode": "unsupervised_conclave",
            "topic": "Private Check",
            "caller_id": "reason",
            "invitee_ids": ["life"],
            "attendees": ["reason"],
            "status": "completed",
            "rsvps": {
                "life": {"decision": "blocked_exile", "reply": "Exiled.", "score": -99},
            },
            "transcript": [
                {"round": 1, "turn_seq": 1, "speaker_id": "reason", "stance": "accept", "text": "Proceed."},
            ],
            "interventions": [],
            "accord": {
                "id": "acc_1",
                "summary": "Done",
                "approved": True,
                "approval_status": "approved",
                "approved_by": "logos",
            },
        },
    ]

    out = _run_matrix_ts(
        """
        const model = buildConclaveVoteMatrix(input.sessions, input.shadesStatus);
        console.log(JSON.stringify({
          model,
          normLogos: normalizeShadeKey("@Logos"),
          normThrone: normalizeShadeKey("throne"),
        }));
        """,
        {"sessions": sessions, "shadesStatus": _sample_shades_status()},
    )
    assert out["normLogos"] == "reason"
    assert out["normThrone"] == "heavenly_principles"

    r0 = out["model"]["rows"][0]
    cells = r0["cells"]
    # Explicit veto_accord overrides R1 accept
    assert cells["reason"]["position"] == "against"
    assert cells["reason"]["tone"] == "err"
    assert cells["reason"]["reason"] == "Vetoed accord"
    # Latest turn stance R2 rebel overrides R1 accept
    assert cells["space"]["position"] == "against"
    assert cells["space"]["tone"] == "err"
    # Active speaker flagged live & stance propose -> for
    assert cells["time"]["position"] == "for"
    assert cells["time"]["tone"] == "ok"
    assert cells["time"]["isSpeaking"] is True
    # Reluctant -> abstain
    assert cells["life"]["position"] == "abstain"
    assert cells["life"]["tone"] == "warn"
    # Rejected RSVP with no turns -> against
    assert cells["death"]["position"] == "against"
    assert cells["death"]["reason"] == "Declined invite"
    # Accepted RSVP with no turns yet -> abstain
    assert cells["economy"]["position"] == "abstain"
    assert "awaiting turn" in cells["economy"]["reason"]

    r1 = out["model"]["rows"][1]
    assert r1["cells"]["life"]["position"] == "against"
    assert r1["cells"]["life"]["reason"] == "Blocked (exile)"
    assert r1["cells"]["space"]["position"] == "uninvolved"
    assert r1["cells"]["space"]["shortLabel"] == "—"
    assert r1["cells"]["reason"]["position"] == "for"
    assert r1["cells"]["reason"]["reason"] == "Ratified accord"


def test_status_classification_and_client_side_filtering() -> None:
    sessions = [
        {"id": "s_active_live", "status": "completed", "isLive": True, "callerId": "reason", "inviteeIds": ["time"]},
        {"id": "s_active_stream", "status": "streaming", "callerId": "reason", "inviteeIds": ["time"]},
        {
            "id": "s_pending_accord",
            "status": "completed",
            "callerId": "reason",
            "inviteeIds": ["time"],
            "accord": {"summary": "Needs stamp", "approved": False, "approval_status": "pending"},
        },
        {"id": "s_pending_status", "status": "awaiting_throne_stamp", "callerId": "space", "inviteeIds": ["life"]},
        {
            "id": "s_closed_approved",
            "status": "completed",
            "callerId": "reason",
            "inviteeIds": ["time"],
            "accord": {"summary": "OK", "approved": True, "approval_status": "approved"},
        },
        {"id": "s_closed_rejected", "status": "all_rejected", "callerId": "life", "inviteeIds": ["death"]},
    ]
    out = _run_matrix_ts(
        """
        const model = buildConclaveVoteMatrix(input.sessions, null);
        const beforeIds = model.rows.map((r) => r.conclaveId);
        const active = filterVoteMatrixRows(model.rows, "active").map((r) => r.conclaveId);
        const pending = filterVoteMatrixRows(model.rows, "pending").map((r) => r.conclaveId);
        const closed = filterVoteMatrixRows(model.rows, "closed").map((r) => r.conclaveId);
        const all = filterVoteMatrixRows(model.rows, "all").map((r) => r.conclaveId);
        const afterIds = model.rows.map((r) => r.conclaveId);
        console.log(JSON.stringify({ counts: model.statusCounts, active, pending, closed, all, beforeIds, afterIds }));
        """,
        {"sessions": sessions},
    )
    assert out["counts"] == {"all": 6, "active": 2, "pending": 2, "closed": 2}
    assert out["counts"]["all"] == out["counts"]["active"] + out["counts"]["pending"] + out["counts"]["closed"]
    assert out["active"] == ["s_active_live", "s_active_stream"]
    assert out["pending"] == ["s_pending_accord", "s_pending_status"]
    assert out["closed"] == ["s_closed_approved", "s_closed_rejected"]
    assert out["all"] == out["beforeIds"]
    assert out["beforeIds"] == out["afterIds"]


def test_faction_alignment_badges_shifts_and_lead_shade_drill_in() -> None:
    sessions = [
        # Consensus + cross-bloc converging
        {
            "id": "m_consensus",
            "caller_id": "reason",
            "invitee_ids": ["time", "life"],
            "status": "completed",
            "transcript": [
                {"speaker_id": "reason", "stance": "accept", "text": "Yes"},
                {"speaker_id": "time", "stance": "agree", "text": "Yes"},
                {"speaker_id": "life", "stance": "support", "text": "Yes"},
            ],
            "bond_deltas": [{"from_id": "reason", "to_id": "life", "delta": 6}],
        },
        # Bloc split (loyalists for, opposition against) -> fracturing
        {
            "id": "m_split",
            "caller_id": "heavenly_principles",
            "invitee_ids": ["reason", "time", "life", "death"],
            "status": "completed",
            "transcript": [
                {"speaker_id": "reason", "stance": "accept", "text": "Comply"},
                {"speaker_id": "time", "stance": "obey", "text": "Comply"},
                {"speaker_id": "life", "stance": "rebel", "text": "No"},
                {"speaker_id": "death", "stance": "refuse", "text": "No"},
            ],
            "bond_deltas": [],
        },
        # Unified defiance with negative bond drift
        {
            "id": "m_defiance",
            "caller_id": "life",
            "invitee_ids": ["death"],
            "status": "completed",
            "transcript": [
                {"speaker_id": "life", "stance": "rebel", "text": "Strike"},
                {"speaker_id": "death", "stance": "refuse", "text": "Block"},
            ],
            "bond_deltas": [{"from_id": "life", "to_id": "death", "delta": -5}],
        },
        # Pending quorum
        {
            "id": "m_quorum",
            "caller_id": "heavenly_principles",
            "invitee_ids": ["space"],
            "status": "streaming",
            "rsvps": {"space": {"decision": "accepted", "reply": "In", "score": 10}},
            "transcript": [],
        },
        # Loyalist lead
        {
            "id": "m_loy_lead",
            "caller_id": "reason",
            "invitee_ids": ["time", "life", "death"],
            "status": "completed",
            "transcript": [
                {"speaker_id": "reason", "stance": "accept", "text": "Yes"},
                {"speaker_id": "time", "stance": "accept", "text": "Yes"},
                {"speaker_id": "life", "stance": "accept", "text": "Yes"},
                {"speaker_id": "death", "stance": "refuse", "text": "No"},
            ],
        },
        # Opposition lead
        {
            "id": "m_opp_lead",
            "caller_id": "life",
            "invitee_ids": ["death", "reason", "time"],
            "status": "completed",
            "transcript": [
                {"speaker_id": "life", "stance": "accept", "text": "Yes"},
                {"speaker_id": "death", "stance": "accept", "text": "Yes"},
                {"speaker_id": "reason", "stance": "accept", "text": "Yes"},
                {"speaker_id": "time", "stance": "refuse", "text": "No"},
            ],
        },
    ]
    out = _run_matrix_ts(
        """
        const fallbackFactions = classifyShadeFactions(null);
        const liveFactions = classifyShadeFactions(input.shadesStatus);
        const model = buildConclaveVoteMatrix(input.sessions, input.shadesStatus);
        console.log(JSON.stringify({ fallbackFactions, liveFactions, model }));
        """,
        {"sessions": sessions, "shadesStatus": _sample_shades_status()},
    )
    assert out["liveFactions"]["reason"]["bloc"] == "loyalist"
    assert out["liveFactions"]["time"]["bloc"] == "loyalist"
    assert out["liveFactions"]["space"]["bloc"] == "swing"
    assert out["liveFactions"]["life"]["bloc"] == "opposition"
    assert out["liveFactions"]["death"]["bloc"] == "opposition"
    assert out["liveFactions"]["economy"]["bloc"] == "advisory"
    assert out["fallbackFactions"]["economy"]["bloc"] == "advisory"
    assert out["model"]["factionCounts"] == {"loyalist": 2, "swing": 1, "opposition": 2, "advisory": 1}

    by_id = {r["conclaveId"]: r for r in out["model"]["rows"]}
    assert by_id["m_consensus"]["alignment"] == {"label": "Consensus", "tone": "ok"}
    assert by_id["m_consensus"]["alignmentShift"]["kind"] == "converging"
    assert by_id["m_consensus"]["alignmentShift"]["label"] == "+6 Align"

    assert by_id["m_split"]["alignment"] == {"label": "Bloc Split", "tone": "warn"}
    assert by_id["m_split"]["alignmentShift"]["kind"] == "fracturing"
    # Throne-convened audience falls back to first participating Shade for ShadeDetailInspector drill-in
    assert by_id["m_split"]["leadShadeId"] == "reason"

    assert by_id["m_defiance"]["alignment"] == {"label": "Unified Defiance", "tone": "err"}
    assert by_id["m_defiance"]["alignmentShift"]["kind"] == "fracturing"
    assert by_id["m_defiance"]["alignmentShift"]["label"] == "-5 Drift"

    assert by_id["m_quorum"]["alignment"] == {"label": "Pending Quorum", "tone": "warn"}
    assert by_id["m_quorum"]["leadShadeId"] == "space"
    assert by_id["m_loy_lead"]["alignment"] == {"label": "Loyalist Lead", "tone": "ok"}
    assert by_id["m_opp_lead"]["alignment"] == {"label": "Opposition Lead", "tone": "err"}


def test_conclaves_workspace_wiring_drill_in_and_no_new_backend_routes() -> None:
    ws = CONCLAVES_WS_TSX.read_text(encoding="utf-8")
    for snippet in (
        "VoteMatrixGrid",
        "buildConclaveVoteMatrix",
        "filterVoteMatrixRows",
        "CONCLAVE_STATUS_FILTERS",
        "selectShade(",
        "View Detail",
        "Vote Matrix",
        'aria-label="Conclave Live Vote Matrix Grid"',
        'aria-label="Filter conclaves by status"',
        'aria-label="Faction alignment and vote legend"',
        "refreshShadesStatus",
    ):
        assert snippet in ws, f"Missing expected wiring {snippet!r} in ConclavesWorkspace.tsx"

    srv = WEB_SERVER_PY.read_text(encoding="utf-8")
    assert 'Route("/api/shades/meetings"' in srv
    assert 'Route("/api/celestia/shade/{shade_id}/conclaves"' in srv
    assert "/api/celestia/conclaves" not in srv


def test_typescript_check_passes() -> None:
    if sys.platform == "win32":
        standalone_cmd = [
            "cmd.exe",
            "/c",
            "tsc",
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
    else:
        standalone_cmd = [
            "tsc",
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
        standalone_cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        shell=False,
    )
    assert proc.returncode == 0, f"standalone tsc failed:\n{proc.stdout}\n{proc.stderr}"

    if (REPO_ROOT / "web" / "node_modules").is_dir():
        npm_cmd = (
            ["cmd.exe", "/c", "npm", "run", "typecheck"]
            if sys.platform == "win32"
            else ["npm", "run", "typecheck"]
        )
        proc2 = subprocess.run(
            npm_cmd,
            cwd=str(REPO_ROOT / "web"),
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
        assert proc2.returncode == 0, f"npm run typecheck failed:\n{proc2.stdout}\n{proc2.stderr}"
