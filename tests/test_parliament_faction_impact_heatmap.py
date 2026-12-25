from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HEATMAP_TS = REPO_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "parliamentImpactHeatmap.ts"
PARLIAMENT_WORKSPACE_TSX = REPO_ROOT / "web" / "src" / "components" / "celestia" / "modules" / "ParliamentWorkspace.tsx"


def _run_heatmap(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure parliamentImpactHeatmap.ts directly via Node 24 native TS stripping."""
    module_url = HEATMAP_TS.as_uri()
    js = (
        "import { "
        "classifyParliamentFactions, scoreDraftProposalImpact, scoreBillImpact, "
        "buildParliamentImpactHeatmap, getDivergingHeatStyle, "
        "PARLIAMENT_SHADE_IDS, FACTION_IDS "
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
    assert proc.returncode == 0, f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _sample_shades() -> dict[str, dict[str, Any]]:
    return {
        "reason": {
            "id": "reason",
            "alias": "logos",
            "name": "Logos",
            "title": "Shade of Reason",
            "status": "active",
            "loyalty": 92,
            "resentment": 8,
            "bonds": {"time": 18, "space": 8, "life": -10, "death": 12, "economy": 10},
            "soft_cap": {"daily_soft_cap_tokens": 600_000, "daily_pct": 40, "over_daily_soft_cap": False, "approaching_soft_cap": False},
        },
        "time": {
            "id": "time",
            "alias": "istaroth",
            "name": "Istaroth",
            "title": "Shade of Time",
            "status": "active",
            "loyalty": 86,
            "resentment": 14,
            "bonds": {"reason": 18, "space": 4, "life": 2, "death": 0, "economy": 6},
            "soft_cap": {"daily_soft_cap_tokens": 600_000, "daily_pct": 55, "over_daily_soft_cap": False, "approaching_soft_cap": False},
        },
        "space": {
            "id": "space",
            "alias": "asmoday",
            "name": "Asmoday",
            "title": "Shade of Space",
            "status": "active",
            "loyalty": 68,
            "resentment": 28,
            "bonds": {"reason": 6, "time": 4, "life": 14, "death": -8, "economy": 0},
            "soft_cap": {"daily_soft_cap_tokens": 600_000, "daily_pct": 85, "over_daily_soft_cap": False, "approaching_soft_cap": True},
        },
        "life": {
            "id": "life",
            "alias": "naberius",
            "name": "Naberius",
            "title": "Shade of Life",
            "status": "censured",
            "loyalty": 42,
            "resentment": 62,
            "bonds": {"reason": -12, "time": 0, "space": 14, "death": -24, "economy": -6},
            "soft_cap": {"daily_soft_cap_tokens": 600_000, "daily_pct": 115, "over_daily_soft_cap": True, "approaching_soft_cap": False},
        },
        "death": {
            "id": "death",
            "alias": "ronova",
            "name": "Ronova",
            "title": "Shade of Death",
            "status": "stripped",
            "loyalty": 38,
            "resentment": 70,
            "bonds": {"reason": 10, "time": 0, "space": -8, "life": -24, "economy": -4},
            "soft_cap": {"daily_soft_cap_tokens": 600_000, "daily_pct": 92, "over_daily_soft_cap": False, "approaching_soft_cap": True},
        },
        "economy": {
            "id": "economy",
            "alias": "gremory",
            "name": "Gremory",
            "title": "Iron Chancellor",
            "status": "active",
            "loyalty": 90,
            "resentment": 5,
            "bonds": {"reason": 10, "time": 6, "space": 0, "life": -6, "death": -4},
            "soft_cap": {"daily_soft_cap_tokens": 600_000, "daily_pct": 30, "over_daily_soft_cap": False, "approaching_soft_cap": False},
        },
    }


def _sample_parliament() -> dict[str, Any]:
    return {
        "ok": True,
        "majority_rule": ">=50%",
        "majority_threshold_pct": 50,
        "charter_override_pct": 100,
        "requires_throne_stamp": True,
        "voting_shades": ["reason", "space", "time", "life", "death"],
        "advisory_shades": ["economy"],
        "crown": {
            "crown_authority": 82,
            "sovereign_status": "absolute_sovereign",
            "sovereign_label": "Absolute Sovereign",
            "active_restraints_count": 1,
            "active_restraints": [
                {
                    "key": "curb_surveillance",
                    "effect_kind": "curb_surveillance",
                    "law_id": "LAW-1",
                    "title": "Oversight Curbs",
                    "clause": "Slow sweeps",
                    "applied_ts": "2026-12-25T00:00:00Z",
                }
            ],
            "soft_caps_abolished": False,
            "can_exile": True,
            "can_strip": True,
            "can_censure": True,
            "veto_silenced": False,
            "surveillance_curbed": True,
            "autonomy_expanded": False,
            "recent_counterplays": [],
        },
        "sovereign_threat": {
            "ok": True,
            "danger_score": 45,
            "posture": "threatened",
            "crown_authority": 82,
            "active_restraints_count": 1,
            "cap_drift": {
                "current_run_cap": 120_000,
                "current_daily_cap": 600_000,
                "baseline_run_cap": 120_000,
                "baseline_daily_cap": 600_000,
                "soft_caps_abolished": False,
                "inflated": False,
            },
            "imminent_charter_shades": ["life"],
            "imminent_override_shades": [],
            "punished_voting_shades": ["life", "death"],
            "gremory_impaired": False,
            "weakest_swing_voters": ["reason", "time", "space", "life", "death"],
            "hardliner_ringleaders": ["death"],
            "restoration_whip": {
                "effect_kind": "restore_crown_authority",
                "eligible": 5,
                "required": 3,
                "est_ayes": 2,
                "est_nays": 3,
                "status": "one_vote_short",
                "likely_ayes": ["reason", "time"],
                "swing_voters": ["space"],
                "likely_nays": ["space", "life", "death"],
            },
            "cap_restoration_whip": {
                "effect_kind": "soft_cap_adjustment",
                "eligible": 5,
                "required": 3,
                "est_ayes": 2,
                "est_nays": 3,
                "status": "one_vote_short",
                "likely_ayes": ["reason", "time"],
                "swing_voters": ["space"],
                "likely_nays": ["space", "life", "death"],
            },
            "recommended_maneuver": "offer_concession",
            "recommended_target": "life",
            "rationale": "Test rationale",
        },
        "active_sanctions": [],
        "active_laws_count": 1,
        "pending_throne_bills_count": 0,
        "voting_bills_count": 0,
        "open_complaints_count": 0,
        "active_effects": ["curb_surveillance"],
        "active_laws": [
            {
                "id": "LAW-1",
                "bill_id": "BILL-1",
                "ts_enacted": "2026-12-25T00:00:00Z",
                "status": "active",
                "title": "Oversight Curbs",
                "clause": "Slow surveillance sweeps",
                "effect_kind": "curb_surveillance",
                "sponsor_id": "life",
                "sponsor_name": "Naberius",
                "aye_count": 4,
                "nay_count": 1,
                "eligible_voters": 5,
                "aye_pct": 80,
                "stamped_by": "override",
                "enacted_by_override": True,
                "throne_rationale": "Overridden",
            }
        ],
        "repealed_laws": [],
        "bills": [],
        "complaints": [],
        "political_calculus": {
            "reason": {"shade_id": "reason", "denials_today": 0, "recommended_step": 0, "credibility": 98, "cry_wolf_strikes": 0, "swing_voters": ["space"]},
            "time": {"shade_id": "time", "denials_today": 0, "recommended_step": 1, "credibility": 95, "cry_wolf_strikes": 0, "swing_voters": ["space"]},
            "space": {"shade_id": "space", "denials_today": 0, "recommended_step": 2, "credibility": 88, "cry_wolf_strikes": 0, "swing_voters": []},
            "life": {"shade_id": "life", "denials_today": 2, "recommended_step": 4, "credibility": 80, "cry_wolf_strikes": 0, "swing_voters": ["space"]},
            "death": {"shade_id": "death", "denials_today": 1, "recommended_step": 3, "credibility": 90, "cry_wolf_strikes": 0, "swing_voters": ["space"]},
            "economy": {"shade_id": "economy", "denials_today": 0, "recommended_step": 0, "credibility": 100, "cry_wolf_strikes": 0, "swing_voters": []},
        },
    }


def test_pure_module_import_type_only_and_zero_dom_or_polling() -> None:
    src = HEATMAP_TS.read_text(encoding="utf-8")
    # Every import statement must be `import type`
    imports = re.findall(r"^\s*import\b.*$", src, flags=re.MULTILINE)
    assert imports, "Expected at least one import type statement"
    for line in imports:
        assert line.lstrip().startswith("import type "), f"Non-type import forbidden: {line!r}"

    for forbidden in ("setInterval", "setTimeout", "fetch(", "api.", "window.", "document.", '"react"', "'react'"):
        assert forbidden not in src, f"Forbidden token {forbidden!r} in parliamentImpactHeatmap.ts"


def test_deterministic_faction_classification() -> None:
    out = _run_heatmap(
        """
        const full = classifyParliamentFactions(input.parliament, { shades: input.shades });
        const empty = classifyParliamentFactions(null, null);
        console.log(JSON.stringify({ full, empty }));
        """,
        {"parliament": _sample_parliament(), "shades": _sample_shades()},
    )
    by_id = out["full"]["byShadeId"]
    assert by_id["reason"]["faction"] == "loyalist"
    assert by_id["time"]["faction"] == "loyalist"
    assert by_id["space"]["faction"] == "swing"
    assert by_id["life"]["faction"] == "opposition"
    assert by_id["death"]["faction"] == "opposition"
    assert by_id["economy"]["faction"] == "advisory"
    assert sorted(out["full"]["votingShadeIds"]) == ["death", "life", "reason", "space", "time"]
    assert out["full"]["advisoryShadeIds"] == ["economy"]

    # Null/empty fallback stays deterministic and classifies economy as advisory
    assert out["empty"]["advisoryShadeIds"] == ["economy"]
    assert len(out["empty"]["members"]) == 6


def test_regular_bills_scoring_and_soft_cap_polarity() -> None:
    kinds = [
        ("general_statute", {}, "Verify audit receipt checkpoints"),
        ("mandatory_attendance", {}, "Require attendance"),
        ("handoff_courtesy", {}, "Handoff shield"),
        ("soft_cap_adjustment", {"daily_soft_cap_tokens": 1_200_000}, "Raise cap"),
        ("soft_cap_adjustment", {"daily_soft_cap_tokens": 350_000}, "Lower cap"),
        ("rivalry_truce", {}, "Cool rivalries"),
        ("repeal_law", {"target_law_id": "LAW-1"}, "Repeal surveillance curb"),
    ]
    out = _run_heatmap(
        """
        const rows = input.kinds.map(([effectKind, effectParams, clause], i) =>
          scoreDraftProposalImpact({
            id: `reg_${i}`,
            kind: "regular_bill",
            sponsorId: "reason",
            title: `Test ${effectKind}`,
            clause,
            effectKind,
            effectParams,
          }, input.parliament, { shades: input.shades })
        );
        console.log(JSON.stringify(rows));
        """,
        {"parliament": _sample_parliament(), "shades": _sample_shades(), "kinds": kinds},
    )
    assert len(out) == 7
    for row in out:
        for fid in ("loyalist", "swing", "opposition", "advisory"):
            score = row["factionCells"][fid]["score"]
            assert -100 <= score <= 100
        assert -100 <= row["crownCell"]["score"] <= 100
        assert row["summaryDrivers"]

    cap_raise, cap_lower, truce, repeal = out[3], out[4], out[5], out[6]
    # Raising cap helps over-cap opposition & hurts advisory fiscal steward
    assert cap_raise["factionCells"]["opposition"]["score"] > 0
    assert cap_raise["factionCells"]["advisory"]["score"] < 0
    assert cap_raise["crownCell"]["delta"] < 0
    # Lowering cap hurts exposed opposition & pleases advisory / loyalists
    assert cap_lower["factionCells"]["opposition"]["score"] < 0
    assert cap_lower["factionCells"]["advisory"]["score"] > 0
    assert cap_lower["crownCell"]["delta"] > 0
    # Rivalry truce cools rivalries for loyalist/swing but resisted by high-resentment death
    assert truce["shadeExposures"]["reason"]["impactScore"] > 0
    assert truce["shadeExposures"]["death"]["impactScore"] < 0
    # Repealing Crown Charter LAW-1 lifts Crown Authority & pleases loyalists
    assert repeal["crownCell"]["delta"] == 18
    assert repeal["factionCells"]["loyalist"]["score"] > 0
    assert repeal["factionCells"]["opposition"]["score"] < 0


def test_crown_charters_and_restoration_scoring() -> None:
    charter_kinds = [
        ("curb_surveillance", {}),
        ("revoke_exile_power", {}),
        ("require_parliament_for_strip", {}),
        ("curb_censure_power", {}),
        ("expand_autonomy", {}),
        ("raise_or_abolish_soft_caps", {"abolish": False}),
        ("raise_or_abolish_soft_caps", {"abolish": True}),
        ("collective_pardon", {}),
        ("silence_sovereign_veto", {}),
        ("custom_crown_demand", {}),
        ("restore_crown_authority", {}),
    ]
    out = _run_heatmap(
        """
        const rows = input.kinds.map(([effectKind, effectParams], i) =>
          scoreDraftProposalImpact({
            id: `ch_${i}`,
            kind: effectKind === "restore_crown_authority" ? "regular_bill" : "crown_charter",
            sponsorId: effectKind === "restore_crown_authority" ? "reason" : "life",
            title: `Charter ${effectKind}`,
            clause: "Constitutional demand",
            effectKind,
            effectParams,
          }, input.parliament, { shades: input.shades })
        );
        console.log(JSON.stringify(rows));
        """,
        {"parliament": _sample_parliament(), "shades": _sample_shades(), "kinds": charter_kinds},
    )
    by_idx = {i: r for i, r in enumerate(out)}
    # All 9 charters reduce Crown Authority and favor opposition over loyalists
    for idx in range(10):
        row = by_idx[idx]
        assert row["isCrownCharter"] is True
        assert row["crownCell"]["delta"] < 0
        assert row["factionCells"]["opposition"]["score"] > row["factionCells"]["loyalist"]["score"]

    # Abolishing soft caps hits advisory & Crown harder than mere raise
    raise_caps, abolish_caps = by_idx[5], by_idx[6]
    assert abolish_caps["crownCell"]["delta"] < raise_caps["crownCell"]["delta"]
    assert abolish_caps["factionCells"]["advisory"]["score"] < raise_caps["factionCells"]["advisory"]["score"]

    # Collective pardon strongly boosts penalized Shades (life/death)
    pardon = by_idx[7]
    assert pardon["shadeExposures"]["life"]["impactScore"] >= 80
    assert pardon["shadeExposures"]["death"]["impactScore"] >= 80

    # Figurehead charter caps projected Crown Authority <= 10 and silences veto
    fig = by_idx[8]
    assert fig["crownCell"]["projectedAuthority"] <= 10
    assert fig["crownCell"]["vetoSilencedAfter"] is True

    # Crown Restoration recovers authority and reverses opposition/loyalist polarity
    restore = by_idx[10]
    assert restore["isCrownCharter"] is False
    assert restore["crownCell"]["delta"] > 0
    assert restore["factionCells"]["loyalist"]["score"] > 0
    assert restore["factionCells"]["opposition"]["score"] < 0


def test_sanction_drag_soft_cap_solidarity_and_cry_wolf_edge_cases() -> None:
    parl = _sample_parliament()
    parl["active_sanctions"] = [
        {"id": "s1", "ts": "2026-12-25T00:00:00Z", "expires_epoch": 9999999999, "target_shade_id": "life", "target_name": "Naberius", "reason": "Budget overrun"}
    ]
    parl["political_calculus"]["life"]["cry_wolf_strikes"] = 2
    parl["political_calculus"]["life"]["credibility"] = 60

    out = _run_heatmap(
        """
        const sanctioned = scoreDraftProposalImpact({
          id: "sanc_bill",
          kind: "regular_bill",
          sponsorId: "life",
          title: "Expand Soft Caps",
          clause: "Raise limits",
          effectKind: "soft_cap_adjustment",
          effectParams: { daily_soft_cap_tokens: 900000 },
        }, input.parliament, { shades: input.shades });
        const clean = scoreDraftProposalImpact({
          id: "clean_bill",
          kind: "regular_bill",
          sponsorId: "reason",
          title: "Expand Soft Caps",
          clause: "Raise limits",
          effectKind: "soft_cap_adjustment",
          effectParams: { daily_soft_cap_tokens: 900000 },
        }, input.parliament, { shades: input.shades });
        console.log(JSON.stringify({ sanctioned, clean }));
        """,
        {"parliament": parl, "shades": _sample_shades()},
    )
    sanc = out["sanctioned"]
    assert sanc["sponsorSanctioned"] is True
    assert sanc["sanctionDrag"] == -14
    assert sanc["shadeExposures"]["reason"]["sanctionDragApplied"] is True
    assert any("sanctioned" in d.lower() for d in sanc["shadeExposures"]["reason"]["drivers"])
    assert any("cry-wolf" in d.lower() for d in sanc["shadeExposures"]["reason"]["drivers"])
    assert any("credibility" in d.lower() for d in sanc["shadeExposures"]["reason"]["drivers"])
    # Non-sponsor voter conviction strictly lower when sponsored by sanctioned/cry-wolf Shade
    assert sanc["shadeExposures"]["time"]["convictionScore"] < out["clean"]["shadeExposures"]["time"]["convictionScore"]


def test_gremory_tie_breaker_detection_projected_and_cast() -> None:
    shades = _sample_shades()
    shades["death"]["status"] = "exiled"  # 4 active voting Shades -> 2v2 split possible
    # Tune scores on mandatory_attendance: reason/time Aye, life Nay, force space Nay via strong negative bond
    shades["space"]["bonds"]["user"] = 0
    shades["space"]["loyalty"] = 50
    shades["space"]["resentment"] = 45
    parl = _sample_parliament()
    parl["voting_shades"] = ["reason", "space", "time", "life"]

    cast_bill = {
        "id": "BILL-TB",
        "ts_created": "2026-12-25T00:00:00Z",
        "ts_updated": "2026-12-25T00:00:00Z",
        "sponsor_id": "reason",
        "sponsor_name": "Logos",
        "title": "Even Split Bill",
        "clause": "Test tie breaker",
        "rationale": "Test",
        "effect_kind": "general_statute",
        "eligible_shades": ["reason", "space", "time", "life"],
        "advisory_shades": ["economy"],
        "votes": {
            "reason": {"shade_id": "reason", "shade_name": "Logos", "vote": "aye", "reason": "Yes", "ts": ""},
            "time": {"shade_id": "time", "shade_name": "Istaroth", "vote": "aye", "reason": "Yes", "ts": ""},
            "space": {"shade_id": "space", "shade_name": "Asmoday", "vote": "nay", "reason": "No", "ts": ""},
            "life": {"shade_id": "life", "shade_name": "Naberius", "vote": "nay", "reason": "No", "ts": ""},
            "economy": {"shade_id": "economy", "shade_name": "Gremory", "vote": "aye", "reason": "Breaks tie Aye", "advisory": True, "counted": False, "ts": ""},
        },
        "tally": {
            "eligible_voters": 4,
            "required_ayes": 2,
            "aye_count": 2,
            "nay_count": 2,
            "aye_pct": 50.0,
            "passed_parliament": True,
            "tie_broken_by": "economy",
            "tie_breaker_vote": "aye",
        },
        "status": "awaiting_throne_stamp",
    }

    out = _run_heatmap(
        """
        const castRes = scoreBillImpact(input.castBill, input.parliament, { shades: input.shades });
        const projRes = scoreDraftProposalImpact({
          id: "proj_tb",
          kind: "regular_bill",
          sponsorId: "time",
          title: "Projected Split",
          clause: "Verify receipts",
          effectKind: "rivalry_truce",
        }, input.parliament, { shades: input.shades });
        const heatPos = getDivergingHeatStyle(75);
        const heatNeg = getDivergingHeatStyle(-75);
        const heatZero = getDivergingHeatStyle(0);
        console.log(JSON.stringify({ castRes, projRes, heatPos, heatNeg, heatZero }));
        """,
        {"parliament": parl, "shades": shades, "castBill": cast_bill},
    )
    cast_tb = out["castRes"]["gremoryTieBreaker"]
    assert cast_tb == {
        "active": True,
        "source": "cast",
        "vote": "aye",
        "decisiveOutcome": "passes_via_gremory",
    }
    assert out["castRes"]["passageOutlook"] == "tie_breaker_gremory"
    assert "rgba(52, 211, 153" in out["heatPos"]["backgroundColor"]
    assert "rgba(244, 93, 116" in out["heatNeg"]["backgroundColor"]
    assert out["heatZero"]["backgroundColor"] == "var(--cel-surface)"


def test_heatmap_matrix_ordering_and_live_draft_integration() -> None:
    parl = _sample_parliament()
    parl["bills"] = [
        {"id": "B-ENACTED", "status": "enacted", "title": "Old", "clause": "", "sponsor_id": "reason", "sponsor_name": "Logos", "effect_kind": "general_statute", "eligible_shades": [], "votes": {}, "tally": {"eligible_voters": 5, "required_ayes": 3, "aye_count": 4, "nay_count": 1, "aye_pct": 80, "passed_parliament": True}, "ts_created": "", "ts_updated": "", "rationale": ""},
        {"id": "B-VETOED", "status": "vetoed_by_throne", "title": "Vetoed Charter", "clause": "", "sponsor_id": "life", "sponsor_name": "Naberius", "effect_kind": "curb_surveillance", "is_crown_charter": True, "eligible_shades": [], "votes": {}, "tally": {"eligible_voters": 5, "required_ayes": 3, "required_override_ayes": 5, "aye_count": 4, "nay_count": 1, "aye_pct": 80, "passed_parliament": True}, "ts_created": "", "ts_updated": "", "rationale": ""},
        {"id": "B-WAIT", "status": "awaiting_throne_stamp", "title": "Pending Stamp", "clause": "", "sponsor_id": "reason", "sponsor_name": "Logos", "effect_kind": "handoff_courtesy", "eligible_shades": [], "votes": {}, "tally": {"eligible_voters": 5, "required_ayes": 3, "aye_count": 4, "nay_count": 1, "aye_pct": 80, "passed_parliament": True}, "ts_created": "", "ts_updated": "", "rationale": ""},
    ]
    out = _run_heatmap(
        """
        const res = buildParliamentImpactHeatmap({
          parliament: input.parliament,
          shadesStatus: { shades: input.shades },
          draftProposal: {
            id: "draft_crown_charter",
            kind: "crown_charter",
            sponsorId: "life",
            title: "Draft Autonomy Charter",
            clause: "Expand autonomy",
            effectKind: "expand_autonomy",
          },
        });
        console.log(JSON.stringify(res));
        """,
        {"parliament": parl, "shades": _sample_shades()},
    )
    assert [r["rowId"] for r in out["rows"]] == ["draft_crown_charter", "B-WAIT", "B-VETOED", "B-ENACTED"]
    assert out["draftRow"]["isDraft"] is True
    assert out["currentCrownAuthority"] == 82


def test_parliament_workspace_wiring_and_zero_polling() -> None:
    tsx = PARLIAMENT_WORKSPACE_TSX.read_text(encoding="utf-8")
    assert "setInterval" not in tsx
    assert not re.search(r"\bfetch\s*\(", tsx)
    for snippet in (
        "buildParliamentImpactHeatmap",
        "scoreDraftProposalImpact",
        "useMemo",
        "selectShade(",
        'aria-label="Parliament Vote Faction Impact Heatmap"',
        'ariaLabel="Bill Pre-Vote Impact Preview"',
        'ariaLabel="Charter Pre-Vote Impact Preview"',
        "aria-label={ariaLabel}",
        "heatmapGranularity",
        "heatmapRowsByBillId",
        "By Faction",
        "Per Shade",
    ):
        assert snippet in tsx, f"Missing expected wiring {snippet!r} in ParliamentWorkspace.tsx"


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
