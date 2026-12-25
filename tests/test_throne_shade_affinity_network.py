from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
AFFINITY_GRAPH_TS = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "shadeAffinityGraph.ts"
)
THRONE_WORKSPACE_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ThroneWorkspace.tsx"
)


def _run_affinity_graph(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure shadeAffinityGraph.ts directly via Node 24 native TypeScript stripping."""
    module_url = AFFINITY_GRAPH_TS.as_uri()
    js = (
        "import { buildShadeAffinityGraph, matchesAffinityFilter, filterAffinityEdges, "
        f'computeEgoNetworkHighlight, AFFINITY_SHADE_IDS, AFFINITY_NODE_RADIUS }} from "{module_url}";\n'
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


def _sample_shades() -> dict[str, dict[str, Any]]:
    return {
        "reason": {
            "id": "reason",
            "alias": "logos",
            "name": "Logos",
            "title": "Shade of Reason",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 88,
            "resentment": 8,
            "merit_score": 82,
            "pride": 62,
            "stripped_authorities": {},
            "bonds": {"time": 32, "space": 14, "life": -24, "death": -12, "economy": 18},
        },
        "time": {
            "id": "time",
            "alias": "istaroth",
            "name": "Istaroth",
            "title": "Shade of Time",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 84,
            "resentment": 12,
            "merit_score": 78,
            "pride": 55,
            "stripped_authorities": {},
            "bonds": {"reason": 30, "space": 2, "life": 4, "death": -8, "economy": 6},
        },
        "space": {
            "id": "space",
            "alias": "asmoday",
            "name": "Asmoday",
            "title": "Shade of Space",
            "status": "censured",
            "current_tier": "fast",
            "loyalty": 62,
            "resentment": 28,
            "merit_score": 58,
            "pride": 68,
            "stripped_authorities": {"browser_gui": "heavenly_principles"},
            "bonds": {"reason": 12, "time": 4, "life": 18, "death": -6, "economy": 0},
        },
        "life": {
            "id": "life",
            "alias": "naberius",
            "name": "Naberius",
            "title": "Shade of Life",
            "status": "stripped",
            "current_tier": "fast",
            "loyalty": 42,
            "resentment": 58,
            "merit_score": 52,
            "pride": 74,
            "stripped_authorities": {"tool_forge": "death"},
            "bonds": {"reason": -22, "time": 2, "space": 16, "death": -34, "economy": -4},
        },
        "death": {
            "id": "death",
            "alias": "ronova",
            "name": "Ronova",
            "title": "Shade of Death",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 35,
            "resentment": 68,
            "merit_score": 66,
            "pride": 80,
            "stripped_authorities": {},
            "bonds": {"reason": -14, "time": -6, "space": -4, "life": -30, "economy": -18},
        },
        "economy": {
            "id": "economy",
            "alias": "gremory",
            "name": "Gremory",
            "title": "Iron Chancellor",
            "status": "active",
            "current_tier": "agent",
            "loyalty": 90,
            "resentment": 5,
            "merit_score": 88,
            "pride": 50,
            "stripped_authorities": {},
            "bonds": {"reason": 20, "time": 6, "space": -2, "life": -4, "death": -16},
        },
    }


def _edge_map(graph: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for e in graph["edges"]:
        out[(e["sourceId"], e["targetId"])] = e
        out[(e["targetId"], e["sourceId"])] = e
    return out


def test_deterministic_cluster_placement_collision_free_and_cohesion() -> None:
    out = _run_affinity_graph(
        """
        const g1 = buildShadeAffinityGraph({ shadesStatus: input.clustered });
        const g2 = buildShadeAffinityGraph({ shadesStatus: input.clustered });
        const singleBloc = buildShadeAffinityGraph({ shadesStatus: input.allLoyal });
        console.log(JSON.stringify({ g1, g2, singleBloc }));
        """,
        {
            "clustered": {
                "ok": True,
                "auto_tribunal": True,
                "shades": _sample_shades(),
                "edicts": [],
                "parliament": {"advisory_shades": ["economy"], "bills": [], "complaints": []},
            },
            "allLoyal": {
                "ok": True,
                "auto_tribunal": True,
                "shades": {
                    k: {**v, "status": "active", "loyalty": 90, "resentment": 5, "stripped_authorities": {}}
                    for k, v in _sample_shades().items()
                },
                "edicts": [],
                "parliament": {"advisory_shades": [], "bills": [], "complaints": []},
            },
        },
    )

    g1, g2 = out["g1"], out["g2"]
    assert [(n["id"], n["x"], n["y"]) for n in g1["nodes"]] == [
        (n["id"], n["x"], n["y"]) for n in g2["nodes"]
    ]
    assert len(g1["nodes"]) == 6
    assert len(g1["edges"]) == 15

    w, h = g1["viewBox"]["width"], g1["viewBox"]["height"]
    for node in g1["nodes"]:
        assert 0 < node["x"] < w
        assert 0 < node["y"] < h

    for i in range(len(g1["nodes"])):
        for j in range(i + 1, len(g1["nodes"])):
            a, b = g1["nodes"][i], g1["nodes"][j]
            assert math.hypot(b["x"] - a["x"], b["y"] - a["y"]) >= 80.0

    for edge in g1["edges"]:
        assert re.match(r"^M [-\d.]+ [-\d.]+ Q [-\d.]+ [-\d.]+ [-\d.]+ [-\d.]+$", edge["path"])
        assert 20 <= edge["labelX"] <= w - 20
        assert 12 <= edge["labelY"] <= h - 12
        for node in g1["nodes"]:
            assert math.hypot(edge["labelX"] - node["x"], edge["labelY"] - node["y"]) >= 30.0

    blocs = {c["bloc"]: c for c in g1["clusters"]}
    assert set(blocs.keys()) == {"loyalist", "swing", "opposition", "advisory"}
    assert set(blocs["loyalist"]["shadeIds"]) == {"reason", "time"}
    assert blocs["loyalist"]["internalEdgeCount"] == 1
    assert blocs["loyalist"]["internalAvgBond"] == 31.0
    assert blocs["loyalist"]["externalEdgeCount"] == 8
    assert blocs["loyalist"]["cohesionDelta"] == round(
        blocs["loyalist"]["internalAvgBond"] - blocs["loyalist"]["externalAvgBond"], 1
    )

    # Single-bloc fallback layout stays collision-free as well
    sb_nodes = out["singleBloc"]["nodes"]
    assert len(out["singleBloc"]["clusters"]) == 1
    for i in range(len(sb_nodes)):
        for j in range(i + 1, len(sb_nodes)):
            a, b = sb_nodes[i], sb_nodes[j]
            assert math.hypot(b["x"] - a["x"], b["y"] - a["y"]) >= 80.0


def test_pairwise_bonds_asymmetry_detection_and_tiers() -> None:
    shades = _sample_shades()
    # Explicit asymmetric pair: reason -> space is +30, space -> reason is -18 (asymmetry 48)
    shades["reason"]["bonds"]["space"] = 30
    shades["space"]["bonds"]["reason"] = -18
    # Neutral pair: time <-> economy
    shades["time"]["bonds"]["economy"] = 4
    shades["economy"]["bonds"]["time"] = -2
    # Warm bond pair: space <-> life (18 / 16 => mutual 17)
    # Bitter rival pair: life <-> death (-34 / -30 => mutual -32)
    # Trusted ally pair: reason <-> time (32 / 30 => mutual 31)
    # Friction pair: death <-> economy (-18 / -16 => mutual -17)
    out = _run_affinity_graph(
        "console.log(JSON.stringify(buildShadeAffinityGraph({ shadesStatus: input })));",
        {"ok": True, "auto_tribunal": True, "shades": shades, "edicts": []},
    )

    assert len(out["edges"]) == 15
    emap = _edge_map(out)

    asym = emap[("reason", "space")]
    assert asym["outgoingBond"] == 30
    assert asym["incomingBond"] == -18
    assert asym["mutualBond"] == 6
    assert asym["asymmetry"] == 48
    assert asym["absAsymmetry"] == 48
    assert asym["isAsymmetric"] is True
    assert out["summary"]["asymmetricEdgeCount"] >= 1

    assert emap[("reason", "time")]["tier"] == "trusted_ally"
    assert emap[("space", "life")]["tier"] == "warm_bond"
    assert emap[("time", "economy")]["tier"] == "neutral"
    assert emap[("death", "economy")]["tier"] == "friction"
    assert emap[("life", "death")]["tier"] == "bitter_rival"


def test_directed_authority_grudges_from_stripped_authorities() -> None:
    shades = _sample_shades()
    # Make reason <-> space bonds otherwise warm, then add a stripped authority grudge
    shades["reason"]["bonds"]["space"] = 20
    shades["space"]["bonds"]["reason"] = 20
    shades["space"]["stripped_authorities"] = {
        "browser_gui": "heavenly_principles",
        "workspace_exec": "reason",
    }

    out = _run_affinity_graph(
        "console.log(JSON.stringify(buildShadeAffinityGraph({ shadesStatus: input })));",
        {"ok": True, "auto_tribunal": True, "shades": shades, "edicts": []},
    )
    emap = _edge_map(out)
    nodes = {n["id"]: n for n in out["nodes"]}

    # Shade-to-shade grudge degrades otherwise warm edge to friction
    rs = emap[("reason", "space")]
    assert rs["hasGrudge"] is True
    assert rs["tier"] == "friction"
    assert rs["grudges"] == [
        {
            "authority": "workspace_exec",
            "victimId": "space",
            "holderId": "reason",
            "victimName": "Asmoday",
            "holderName": "Logos",
        }
    ]

    # Pre-existing grudge life -> death (tool_forge held by Ronova)
    ld = emap[("life", "death")]
    assert ld["hasGrudge"] is True
    assert ld["tier"] == "bitter_rival"
    assert ld["grudges"][0]["authority"] == "tool_forge"
    assert ld["grudges"][0]["victimId"] == "life"
    assert ld["grudges"][0]["holderId"] == "death"

    # Throne-held stripped authority stays on node.throneGrudges, not shade-shade edge count
    assert nodes["space"]["throneGrudges"] == ["browser_gui"]
    assert nodes["space"]["strippedCount"] == 2
    assert out["summary"]["grudgeEdgeCount"] == 2
    assert out["summary"]["totalGrudges"] == 2


def test_filter_modes_and_ego_network_highlight() -> None:
    out = _run_affinity_graph(
        """
        const graph = buildShadeAffinityGraph(input);
        const byFilter = {
          all: filterAffinityEdges(graph.edges, "all").map((e) => e.id),
          allies: filterAffinityEdges(graph.edges, "allies").map((e) => e.id),
          rivals: filterAffinityEdges(graph.edges, "rivals").map((e) => e.id),
          grudges: filterAffinityEdges(graph.edges, "grudges").map((e) => e.id),
          conclaves: filterAffinityEdges(graph.edges, "conclaves").map((e) => e.id),
        };
        const egoLife = computeEgoNetworkHighlight(graph, "life");
        const egoNone = computeEgoNetworkHighlight(graph, null);
        console.log(JSON.stringify({ graph, byFilter, egoLife, egoNone }));
        """,
        {
            "shadesStatus": {"ok": True, "auto_tribunal": True, "shades": _sample_shades(), "edicts": []},
            "meetingsCache": [
                {
                    "id": "m1",
                    "ts_start": "2026-12-25T10:00:00Z",
                    "ts_end": "2026-12-25T10:02:00Z",
                    "mode": "unsupervised_conclave",
                    "caller_id": "reason",
                    "invitee_ids": ["time"],
                    "attendees": ["reason", "time"],
                    "status": "completed",
                    "bond_deltas": [],
                }
            ],
        },
    )
    summary = out["graph"]["summary"]
    by_filter = out["byFilter"]
    for mode in ("all", "allies", "rivals", "grudges", "conclaves"):
        assert len(by_filter[mode]) == summary["filterCounts"][mode]
    assert len(by_filter["all"]) == 15
    assert by_filter["conclaves"] == ["reason__time"]
    assert by_filter["grudges"] == ["life__death"]

    ego_life = out["egoLife"]
    assert ego_life["focusShadeId"] == "life"
    assert len(ego_life["highlightedEdgeIds"]) == 5
    assert len(ego_life["dimmedEdgeIds"]) == 10
    assert len(ego_life["highlightedNodeIds"]) == 6
    assert ego_life["dimmedNodeIds"] == []

    ego_none = out["egoNone"]
    assert ego_none["focusShadeId"] is None
    assert len(ego_none["highlightedEdgeIds"]) == 15
    assert ego_none["dimmedEdgeIds"] == []
    assert ego_none["dimmedNodeIds"] == []


def test_conclave_coparticipation_bond_deltas_and_parliament_vote_alignment() -> None:
    out = _run_affinity_graph(
        "console.log(JSON.stringify(buildShadeAffinityGraph(input)));",
        {
            "shadesStatus": {
                "ok": True,
                "auto_tribunal": True,
                "shades": _sample_shades(),
                "edicts": [],
                "parliament": {
                    "advisory_shades": ["economy"],
                    "complaints": [
                        {"complainant_id": "life", "accused_id": "death"},
                    ],
                    "bills": [
                        {
                            "id": "b1",
                            "votes": {
                                "reason": {"vote": "aye"},
                                "time": {"vote": "aye"},
                                "life": {"vote": "nay"},
                            },
                        },
                        {
                            "id": "b2",
                            "votes": {
                                "reason": {"vote": "aye"},
                                "time": {"vote": "aye"},
                                "life": {"vote": "aye"},
                            },
                        },
                    ],
                },
            },
            "liveConclaves": {
                "mtg_shared": {
                    "meetingId": "mtg_shared",
                    "mode": "unsupervised_conclave",
                    "topic": "Live alignment",
                    "callerId": "reason",
                    "inviteeIds": ["time"],
                    "supervised": False,
                    "rsvps": {},
                    "turns": [{"speaker_id": "space", "ts": "2026-12-25T12:00:00Z"}],
                    "interventions": [],
                    "activeSpeakerId": "reason",
                    "activeRound": 1,
                    "maxRounds": 2,
                    "activeTurnSeq": 1,
                    "activeTurnDelta": "",
                    "status": "streaming",
                }
            },
            "meetingsCache": [
                {
                    "id": "mtg_shared",
                    "ts_start": "2026-12-25T11:50:00Z",
                    "ts_end": "2026-12-25T11:55:00Z",
                    "mode": "unsupervised_conclave",
                    "caller_id": "reason",
                    "invitee_ids": ["time"],
                    "attendees": ["reason", "time"],
                    "status": "completed",
                    "bond_deltas": [
                        {"from_id": "reason", "to_id": "time", "delta": 4, "reason": "pact"},
                        {"from_id": "time", "to_id": "reason", "delta": 3, "reason": "echo"},
                    ],
                },
                {
                    "id": "mtg_old",
                    "ts_start": "2026-12-25T09:00:00Z",
                    "ts_end": "2026-12-25T09:05:00Z",
                    "mode": "supervised_conclave",
                    "caller_id": "reason",
                    "invitee_ids": ["time"],
                    "attendees": ["reason", "time"],
                    "status": "completed",
                    "bond_deltas": [
                        {"from_id": "reason", "to_id": "time", "delta": -2, "reason": "clash"},
                    ],
                },
            ],
        },
    )
    emap = _edge_map(out)

    rt = emap[("reason", "time")]
    assert rt["sharedConclaveCount"] == 2
    assert rt["sharedConclaveIds"] == ["mtg_shared", "mtg_old"]
    assert rt["hasLiveSharedConclave"] is True
    assert rt["netConclaveBondDelta"] == 5
    assert rt["sharedBills"] == 2
    assert rt["alignedVotes"] == 2
    assert rt["voteAlignmentPct"] == 100.0

    # Live turn speaker "space" is merged onto deduplicated meeting
    rs = emap[("reason", "space")]
    assert rs["sharedConclaveCount"] == 1
    assert rs["hasLiveSharedConclave"] is True

    # Reason vs Life co-voted 1/2 bills
    rl = emap[("reason", "life")]
    assert rl["sharedBills"] == 2
    assert rl["alignedVotes"] == 1
    assert rl["voteAlignmentPct"] == 50.0

    # Economy had no shared bills
    re_edge = emap[("reason", "economy")]
    assert re_edge["sharedBills"] == 0
    assert re_edge["voteAlignmentPct"] is None

    # Complaints count recorded
    assert emap[("life", "death")]["complaintsCount"] == 1


def test_type_only_imports_tsx_wiring_and_zero_polling() -> None:
    graph_src = AFFINITY_GRAPH_TS.read_text(encoding="utf-8")
    throne_src = THRONE_WORKSPACE_TSX.read_text(encoding="utf-8")

    # Every import statement in shadeAffinityGraph.ts must be type-only
    import_lines = re.findall(r"^\s*import\b.*$", graph_src, flags=re.MULTILINE)
    assert import_lines, "Expected at least one import type statement"
    for line in import_lines:
        assert line.lstrip().startswith("import type "), f"Non-type import found: {line}"

    # Zero runtime side effects / DOM / polling / network calls
    for forbidden in ("setInterval", "setTimeout", "fetch(", "window.", "document.", "api."):
        assert forbidden not in graph_src, f"Unexpected {forbidden!r} in shadeAffinityGraph.ts"

    # Zero polling loops or fetch calls in ThroneWorkspace
    assert "setInterval" not in throne_src
    assert not re.search(r"\bfetch\s*\(", throne_src)

    # Required wiring & preserved sections
    for snippet in (
        "buildShadeAffinityGraph",
        "computeEgoNetworkHighlight",
        "filterAffinityEdges",
        "useMemo",
        'aria-label="Shade Affinity Network Graph"',
        'aria-label="Decree Impact Visualizer"',
        'aria-label="Five Living Shades"',
        "Cluster Halos",
        "Bond Labels",
        "selectShade(",
        'openCelestiaTab(\n                          "conclaves",',
    ):
        if snippet == 'openCelestiaTab(\n                          "conclaves",':
            assert re.search(r'openCelestiaTab\(\s*"conclaves",', throne_src), (
                "Missing openCelestiaTab(\"conclaves\", ...) wiring"
            )
        else:
            assert snippet in throne_src, f"Missing expected wiring {snippet!r} in ThroneWorkspace.tsx"


def test_web_typecheck_passes() -> None:
    npm_cmd = (
        ["cmd.exe", "/c", "npm", "run", "typecheck"]
        if sys.platform == "win32"
        else ["npm", "run", "typecheck"]
    )
    proc = subprocess.run(
        npm_cmd,
        cwd=str(REPO_ROOT / "web"),
        capture_output=True,
        text=True,
        timeout=120,
        shell=False,
    )
    assert proc.returncode == 0, f"npm run typecheck failed:\n{proc.stdout}\n{proc.stderr}"
