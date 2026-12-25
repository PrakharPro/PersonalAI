from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DECREE_IMPACT_TS = REPO_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "decreeImpact.ts"
THRONE_WORKSPACE_TSX = REPO_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "ThroneWorkspace.tsx"


def _run_decree_impact(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure decreeImpact.ts directly via Node 24 native TypeScript stripping."""
    module_url = DECREE_IMPACT_TS.as_uri()
    js = (
        f'import {{ resolveEffectivePipeline, computeDecreeImpact, buildEdictImpactLineage, '
        f'DEFAULT_DECREE_PIPELINE }} from "{module_url}";\n'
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
    assert proc.returncode == 0, f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _sample_shades() -> dict[str, dict[str, Any]]:
    return {
        "time": {
            "id": "time",
            "alias": "istaroth",
            "name": "Istaroth",
            "title": "Shade of Time",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 90,
            "resentment": 10,
            "authorities": ["time_travel_checkpoints", "foresight", "missions_scheduler"],
            "default_authorities": ["time_travel_checkpoints", "foresight", "missions_scheduler"],
            "stripped_authorities": {},
            "granted_authorities": [],
            "bonds": {"reason": 22, "life": 5, "space": -5, "death": 0},
            "soft_cap": {"approaching_soft_cap": True, "over_daily_soft_cap": False, "daily_pct": 82},
        },
        "reason": {
            "id": "reason",
            "alias": "logos",
            "name": "Logos",
            "title": "Shade of Reason",
            "status": "censured",
            "current_tier": "agent",
            "loyalty": 70,
            "resentment": 35,
            "authorities": ["tree_of_thought", "cognitive_council", "deep_research"],
            "default_authorities": ["tree_of_thought", "cognitive_council", "deep_research"],
            "stripped_authorities": {},
            "granted_authorities": [],
            "bonds": {"time": 20, "life": -20, "space": 10, "death": -5},
            "soft_cap": {"approaching_soft_cap": False, "over_daily_soft_cap": True, "daily_pct": 118},
        },
        "life": {
            "id": "life",
            "alias": "naberius",
            "name": "Naberius",
            "title": "Shade of Life",
            "status": "stripped",
            "current_tier": "fast",
            "loyalty": 48,
            "resentment": 55,
            "authorities": ["prompt_evolution", "skill_synthesis"],
            "default_authorities": ["tool_forge", "prompt_evolution", "skill_synthesis"],
            "stripped_authorities": {"tool_forge": "death"},
            "granted_authorities": [],
            "bonds": {"reason": -18, "space": 16, "death": -30},
            "soft_cap": {
                "approaching_soft_cap": False,
                "over_daily_soft_cap": True,
                "daily_pct": 105,
                "active_dispensation": {"id": "disp_1", "decision": "approve"},
            },
        },
        "space": {
            "id": "space",
            "alias": "asmoday",
            "name": "Asmoday",
            "title": "Shade of Space",
            "status": "exiled",
            "current_tier": "nano",
            "loyalty": 20,
            "resentment": 88,
            "authorities": [],
            "default_authorities": ["workspace_exec", "browser_gui", "project_builds"],
            "stripped_authorities": {},
            "granted_authorities": [],
            "bonds": {"life": 16, "death": -10, "reason": 5},
        },
        "death": {
            "id": "death",
            "alias": "ronova",
            "name": "Ronova",
            "title": "Shade of Death",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 30,
            "resentment": 72,
            "authorities": ["red_team_arena", "immune_healing", "sentinel_rollback"],
            "default_authorities": ["red_team_arena", "immune_healing", "sentinel_rollback"],
            "stripped_authorities": {},
            "granted_authorities": ["tool_forge"],
            "bonds": {"time": -5, "reason": -16, "life": -30, "space": -12},
            "sanctioned": True,
            "sanction": {"reason": "Exceeded emergency budget"},
        },
        "economy": {
            "id": "economy",
            "alias": "gremory",
            "name": "Gremory",
            "title": "Iron Chancellor",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 88,
            "resentment": 5,
            "authorities": ["token_stewardship", "treasury_sanctions"],
            "default_authorities": ["token_stewardship", "treasury_sanctions"],
            "stripped_authorities": {},
            "granted_authorities": [],
            "bonds": {"reason": 8, "death": -19},
        },
    }


def test_pipeline_resolution_default_vs_custom_subset() -> None:
    out = _run_decree_impact(
        """
        const emptyRes = resolveEffectivePipeline([]);
        const allRes = resolveEffectivePipeline(["reason", "space", "time", "life", "death", "economy"]);
        const subsetRes = resolveEffectivePipeline(["death", "economy", "reason", "death", "  "]);
        console.log(JSON.stringify({ DEFAULT_DECREE_PIPELINE, emptyRes, allRes, subsetRes }));
        """
    )
    assert out["emptyRes"] == {
        "pipeline": ["time", "reason", "life", "space", "death"],
        "isDefaultPipeline": True,
    }
    assert out["allRes"] == {
        "pipeline": ["time", "reason", "life", "space", "death"],
        "isDefaultPipeline": True,
    }
    assert out["subsetRes"] == {
        "pipeline": ["death", "economy", "reason"],
        "isDefaultPipeline": False,
    }
    assert out["DEFAULT_DECREE_PIPELINE"] == ["time", "reason", "life", "space", "death"]


def test_exiled_takeover_sanction_soft_cap_and_compliance_risk() -> None:
    out = _run_decree_impact(
        "console.log(JSON.stringify(computeDecreeImpact(input)));",
        {
            "goal": "Stabilize system",
            "targetShadeIds": [],
            "shadesStatus": {"ok": True, "auto_tribunal": True, "shades": _sample_shades(), "edicts": []},
        },
    )
    by_id = {st["shadeId"]: st for st in out["stages"]}
    assert out["exiledTakeoverShadeIds"] == ["space"]
    assert by_id["space"]["exiledTakeover"] is True
    assert by_id["space"]["effectiveActorId"] == "heavenly_principles"
    assert by_id["space"]["complianceRisk"] == "takeover"
    assert by_id["space"]["disposition"]["label"] == "In Exile"

    assert by_id["time"]["disposition"]["label"] == "Loyal"
    assert by_id["time"]["softCapState"] == "approaching"
    assert by_id["reason"]["softCapState"] == "over"
    assert by_id["reason"]["complianceRisk"] == "elevated"
    assert by_id["life"]["softCapState"] == "bypass"
    assert by_id["death"]["sanctioned"] is True
    assert by_id["death"]["disposition"]["label"] == "Defiant"
    assert by_id["death"]["complianceRisk"] == "high"
    assert out["sanctionedShadeIds"] == ["death"]
    assert out["softCapRiskShadeIds"] == ["time", "reason"]
    assert out["riskLevel"] == "high"

    # Adjacent edges to exiled space are marked takeoverBridged
    bridged = [e for e in out["edges"] if e["takeoverBridged"]]
    assert [(e["fromId"], e["toId"]) for e in bridged] == [("life", "space"), ("space", "death")]


def test_goal_authority_matching_and_stripped_authority_warnings() -> None:
    out = _run_decree_impact(
        "console.log(JSON.stringify(computeDecreeImpact(input)));",
        {
            "goal": "Run tree of thought, forge a tool, edit file, and launch red team stress test",
            "targetShadeIds": [],
            "shadesStatus": {"ok": True, "auto_tribunal": False, "shades": _sample_shades(), "edicts": []},
        },
    )
    by_id = {st["shadeId"]: st for st in out["stages"]}
    assert "tree_of_thought" in by_id["reason"]["matchedActiveAuthorities"]
    assert "red_team_arena" in by_id["death"]["matchedActiveAuthorities"]

    # Stripped tool_forge on Naberius warns with holder Ronova
    life_stripped = by_id["life"]["matchedStrippedAuthorities"]
    assert len(life_stripped) == 1
    assert life_stripped[0]["authority"] == "tool_forge"
    assert life_stripped[0]["holder"] == "death"
    assert life_stripped[0]["holderLabel"] == "Ronova"

    # Exiled Asmoday's matched workspace_exec is flagged as stripped/assumed by Heavenly Principles
    space_stripped = by_id["space"]["matchedStrippedAuthorities"]
    assert len(space_stripped) == 1
    assert space_stripped[0]["authority"] == "workspace_exec"
    assert space_stripped[0]["holder"] == "heavenly_principles"
    assert len(out["strippedAuthorityWarnings"]) == 2


def test_pairwise_handoff_bond_edges_rival_and_warm() -> None:
    shades = _sample_shades()
    # Make asymmetry explicit: time -> reason is +30, reason -> time is -20 -> min <= -15 wins
    shades["time"]["bonds"]["reason"] = 30
    shades["reason"]["bonds"]["time"] = -20
    # Warm edge life -> space is +16/+16
    out = _run_decree_impact(
        "console.log(JSON.stringify(computeDecreeImpact(input)));",
        {
            "goal": "Audit bonds",
            "targetShadeIds": [],
            "shadesStatus": {"ok": True, "auto_tribunal": True, "shades": shades, "edicts": []},
        },
    )
    edges = out["edges"]
    assert [(e["fromId"], e["toId"]) for e in edges] == [
        ("time", "reason"),
        ("reason", "life"),
        ("life", "space"),
        ("space", "death"),
    ]
    assert edges[0]["kind"] == "rival"
    assert edges[0]["bondScore"] == -20
    assert edges[1]["kind"] == "rival"
    assert edges[1]["bondScore"] == -20
    assert edges[2]["kind"] == "warm"
    assert edges[2]["bondScore"] == 16
    assert edges[2]["label"] == "+16"
    assert edges[3]["kind"] == "neutral"
    assert len(out["rivalEdges"]) == 2
    assert len(out["warmEdges"]) == 1


def test_affected_conclaves_live_dedupe_and_ranking() -> None:
    out = _run_decree_impact(
        "console.log(JSON.stringify(computeDecreeImpact(input)));",
        {
            "goal": "Verify cache invariants",
            "targetShadeIds": ["reason", "life"],
            "shadesStatus": {"ok": True, "auto_tribunal": True, "shades": _sample_shades(), "edicts": []},
            "liveConclaves": {
                "mtg_live": {
                    "meetingId": "mtg_live",
                    "mode": "unsupervised_conclave",
                    "topic": "Emergency lock audit",
                    "callerId": "reason",
                    "inviteeIds": ["time"],
                    "supervised": False,
                    "rsvps": {},
                    "turns": [],
                    "interventions": [],
                    "activeSpeakerId": "reason",
                    "activeRound": 1,
                    "maxRounds": 2,
                    "activeTurnSeq": 1,
                    "activeTurnDelta": "",
                    "status": "streaming",
                },
            },
            "meetingsCache": [
                {
                    "id": "mtg_live",
                    "ts_start": "2026-12-25T10:00:00Z",
                    "ts_end": "2026-12-25T10:01:00Z",
                    "mode": "unsupervised_conclave",
                    "caller_id": "reason",
                    "invitee_ids": ["time"],
                    "attendees": ["reason", "time"],
                    "topic": "Emergency lock audit",
                    "status": "completed",
                    "accord": None,
                },
                {
                    "id": "mtg_settled",
                    "ts_start": "2026-12-25T09:00:00Z",
                    "ts_end": "2026-12-25T09:05:00Z",
                    "mode": "supervised_conclave",
                    "caller_id": "life",
                    "invitee_ids": ["space"],
                    "attendees": ["life", "space"],
                    "topic": "Old settled review",
                    "status": "completed",
                    "accord": {"id": "a1", "approved": True, "approval_status": "approved"},
                },
                {
                    "id": "mtg_pending",
                    "ts_start": "2026-12-25T08:00:00Z",
                    "ts_end": "2026-12-25T08:05:00Z",
                    "mode": "supervised_conclave",
                    "caller_id": "reason",
                    "invitee_ids": ["life"],
                    "attendees": ["reason", "life"],
                    "topic": "Pending treaty",
                    "status": "completed",
                    "accord": {"id": "a2", "approved": False, "approval_status": "pending"},
                },
                {
                    "id": "mtg_topic",
                    "ts_start": "2026-12-25T07:00:00Z",
                    "ts_end": "2026-12-25T07:05:00Z",
                    "mode": "unsupervised_conclave",
                    "caller_id": "reason",
                    "invitee_ids": [],
                    "attendees": ["reason"],
                    "topic": "Check cache invariants now",
                    "status": "completed",
                    "accord": None,
                },
                {
                    "id": "mtg_unrelated",
                    "ts_start": "2026-12-25T11:00:00Z",
                    "ts_end": "2026-12-25T11:05:00Z",
                    "mode": "unsupervised_conclave",
                    "caller_id": "economy",
                    "invitee_ids": ["death"],
                    "attendees": ["economy", "death"],
                    "topic": "Treasury ledger review",
                    "status": "completed",
                    "accord": None,
                },
            ],
        },
    )
    ids = [c["meetingId"] for c in out["affectedConclaves"]]
    assert ids == ["mtg_live", "mtg_pending", "mtg_topic", "mtg_settled"]
    assert out["liveConclaveCount"] == 1
    assert out["affectedConclaves"][0]["isLive"] is True
    assert out["affectedConclaves"][2]["topicOverlap"] is True


def test_governance_autonomy_and_crown_restraints_summary() -> None:
    out = _run_decree_impact(
        "console.log(JSON.stringify(computeDecreeImpact(input)));",
        {
            "goal": "Simple decree",
            "targetShadeIds": ["time"],
            "autonomyStatus": {
                "enabled": True,
                "oversight_cadence_s": 120,
                "auto_approve_accords": True,
                "auto_remediate": False,
                "pending_hp_accords": 2,
            },
            "shadesStatus": {
                "ok": True,
                "auto_tribunal": True,
                "shades": _sample_shades(),
                "edicts": [],
                "autonomy": {
                    "enabled": False,
                    "oversight_cadence_s": 300,
                    "auto_approve_accords": False,
                    "auto_remediate": True,
                    "pending_hp_accords": 0,
                },
                "parliament": {
                    "crown": {
                        "crown_authority": 20,
                        "sovereign_status": "figurehead",
                        "sovereign_label": "Figurehead Throne",
                        "active_restraints_count": 3,
                        "active_restraints": [
                            {"key": "r1", "effect_kind": "ban_exile", "law_id": "l1", "title": "No Exile", "clause": "", "applied_ts": ""},
                        ],
                        "can_exile": False,
                        "can_strip": False,
                        "can_censure": True,
                        "veto_silenced": True,
                        "surveillance_curbed": False,
                        "soft_caps_abolished": True,
                        "autonomy_expanded": False,
                    }
                },
            },
        },
    )
    gov = out["governance"]
    assert gov["autoTribunal"] is True
    # explicit autonomyStatus takes precedence over shadesStatus.autonomy
    assert gov["autonomyEnabled"] is True
    assert gov["autoApproveAccords"] is True
    assert gov["autoRemediate"] is False
    assert gov["pendingHpAccords"] == 2
    assert gov["crownAuthority"] == 20
    assert gov["sovereignStatus"] == "figurehead"
    assert gov["activeRestraintsCount"] == 3
    gate_ids = {g["id"] for g in gov["gates"]}
    assert {
        "auto_tribunal",
        "autonomy",
        "auto_accords",
        "auto_remediate",
        "crown_status",
        "restraint_exile",
        "restraint_strip",
        "restraint_veto",
        "restraint_soft_caps",
    }.issubset(gate_ids)
    assert out["riskLevel"] == "high"


def test_edict_impact_lineage_structured_chips() -> None:
    out = _run_decree_impact(
        """
        const samples = input.edicts.map((e) => buildEdictImpactLineage(e, input.shades));
        console.log(JSON.stringify(samples));
        """,
        {
            "shades": _sample_shades(),
            "edicts": [
                {
                    "id": "e1",
                    "ts": "2026-12-25T10:00:00Z",
                    "action": "strip",
                    "shade_id": "life",
                    "authority": "tool_forge",
                    "transfer_to": "death",
                    "proclamation": "Revoked tool_forge.",
                },
                {
                    "id": "e2",
                    "ts": "2026-12-25T10:01:00Z",
                    "action": "grant",
                    "shade_id": "reason",
                    "authority": "deep_research",
                    "proclamation": "Granted deep_research.",
                },
                {
                    "id": "e3",
                    "ts": "2026-12-25T10:02:00Z",
                    "action": "exile",
                    "shade_id": "space",
                    "proclamation": "Exiled Asmoday.",
                },
                {
                    "id": "e4",
                    "ts": "2026-12-25T10:03:00Z",
                    "action": "commend",
                    "shade_id": "time",
                    "proclamation": "Commended Istaroth.",
                },
                {
                    "id": "e5",
                    "ts": "2026-12-25T10:04:00Z",
                    "action": "pardon",
                    "shade_id": "space",
                    "proclamation": "Pardoned Asmoday.",
                },
                {
                    "id": "e6",
                    "ts": "2026-12-25T10:05:00Z",
                    "action": "law_enacted",
                    "shade_id": None,
                    "proclamation": "Statute enacted.",
                },
                {
                    "id": "e7",
                    "ts": "2026-12-25T10:06:00Z",
                    "action": "figurehead_enacted",
                    "shade_id": "life",
                    "proclamation": "Objection overruled.",
                },
            ],
        },
    )
    by_id = {x["edictId"]: x for x in out}

    strip_lin = by_id["e1"]
    assert [c["kind"] for c in strip_lin["chips"]] == [
        "source",
        "action",
        "target",
        "authority",
        "transfer",
        "effect",
    ]
    assert strip_lin["chips"][2]["clickableShadeId"] == "life"
    assert strip_lin["chips"][4]["clickableShadeId"] == "death"
    assert strip_lin["effectSummary"] == "Transferred → Ronova"

    assert by_id["e2"]["actionLabel"] == "Grant"
    assert by_id["e3"]["actionLabel"] == "Exile"
    assert by_id["e4"]["actionTone"] == "ok"
    assert by_id["e5"]["actionLabel"] == "Pardon"
    assert by_id["e6"]["targetLabel"] == "Pantheon"
    assert by_id["e6"]["targetShadeId"] is None
    assert by_id["e7"]["actionLabel"] == "Figurehead Enacted"
    assert by_id["e7"]["actionTone"] == "warn"


def test_throne_workspace_wiring_and_zero_polling() -> None:
    impact_src = DECREE_IMPACT_TS.read_text(encoding="utf-8")
    throne_src = THRONE_WORKSPACE_TSX.read_text(encoding="utf-8")

    # Zero polling / network calls in pure projection module
    for forbidden in ("setInterval", "setTimeout", "fetch(", "api."):
        assert forbidden not in impact_src, f"Unexpected {forbidden!r} in decreeImpact.ts"

    # Zero polling loops introduced in ThroneWorkspace
    assert "setInterval" not in throne_src
    assert not re.search(r"\bfetch\s*\(", throne_src)

    # Required ThroneWorkspace wiring
    for snippet in (
        "computeDecreeImpact",
        "buildEdictImpactLineage",
        "useMemo",
        "s.liveConclaves",
        "s.meetingsCache",
        "s.autonomyStatus",
        'aria-label="Decree Impact Visualizer"',
        'aria-label="Decree pipeline impact flow"',
        'aria-label="Edict target-effect lineage"',
        "<svg",
        "selectShade(",
        'openCelestiaTab("conclaves",',
    ):
        assert snippet in throne_src, f"Missing expected wiring {snippet!r} in ThroneWorkspace.tsx"


def test_web_typecheck_passes() -> None:
    npm_cmd = ["cmd.exe", "/c", "npm", "run", "typecheck"] if sys.platform == "win32" else ["npm", "run", "typecheck"]
    proc = subprocess.run(
        npm_cmd,
        cwd=str(REPO_ROOT / "web"),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc.returncode == 0, f"npm run typecheck failed:\n{proc.stdout}\n{proc.stderr}"
