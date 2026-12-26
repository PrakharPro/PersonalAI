from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TYPES_TS = REPO_ROOT / "web" / "src" / "components" / "celestia" / "types.ts"
LAYOUT_STORE_TS = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "celestiaLayoutStore.ts"
)
INSPECTOR_DOCK_TSX = (
    REPO_ROOT / "web" / "src" / "components" / "celestia" / "CelestiaInspectorDock.tsx"
)
BROWSER_LOGIC_TS = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "shadeAttributeBrowserLogic.ts"
)
BROWSER_VIEW_TSX = (
    REPO_ROOT
    / "web"
    / "src"
    / "components"
    / "celestia"
    / "modules"
    / "ShadeAttributeBrowser.tsx"
)


def _run_browser_ts(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure shadeAttributeBrowserLogic.ts directly via Node 24 native TS stripping."""
    module_url = BROWSER_LOGIC_TS.as_uri()
    js = (
        "import { createEmptyBrowserFilters, deriveShadeRole, buildShadeBrowserRows, "
        "extractShadeBrowserFacets, toggleFilterChip, hasActiveBrowserFilters, "
        "filterShadeBrowserRows, resolveSelectedShadeRow } "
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
    assert proc.returncode == 0, (
        f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def _sample_shades() -> dict[str, dict[str, Any]]:
    return {
        "economy": {
            "id": "economy",
            "alias": "gremory",
            "name": "Gremory",
            "title": "Iron Chancellor · Spymaster",
            "current_tier": "oracle",
            "default_tier": "oracle",
            "status": "censured",
            "mood_state": "guarded",
            "motto": "Count every token twice.",
            "cognitive_bias": "Loss aversion",
            "merit_score": 71,
            "pride": 65,
            "resentment": 32,
            "loyalty": 78,
            "error_streak": 1,
            "authorities": ["budget_audit"],
            "effective_authorities": ["budget_audit", "tariff_review"],
        },
        "reason": {
            "id": "reason",
            "alias": "logos",
            "name": "Logos",
            "title": "Shade of Reason",
            "current_tier": "sovereign",
            "default_tier": "sovereign",
            "status": "active",
            "mood_state": "composed",
            "motto": "Structure defeats noise.",
            "cognitive_bias": "Over-formalization",
            "merit_score": 92,
            "pride": 54,
            "resentment": 8,
            "loyalty": 94,
            "error_streak": 0,
            "authorities": ["tot_arbitration", "architecture_review"],
        },
        "death": {
            "id": "death",
            "alias": "ronova",
            "name": "Ronova",
            "title": "Shade of Death",
            "current_tier": "oracle",
            "default_tier": "oracle",
            "status": "stripped",
            "mood_state": "defiant",
            "motto": "Every flaw deserves a blade.",
            "cognitive_bias": "Catastrophic thinking",
            "merit_score": 68,
            "pride": 88,
            "resentment": 74,
            "loyalty": 41,
            "error_streak": 3,
            "authorities": [],
            "effective_authorities": ["arena_probe"],
        },
        "custom": {
            "id": "custom",
            "alias": "aurora",
            "name": "Aurora",
            "title": "Shade of Harmony",
            "current_tier": "standard",
            "default_tier": "standard",
            "status": "active",
            "mood_state": "calm",
            "motto": "Balance endures.",
            "cognitive_bias": "Consensus seeking",
            "merit_score": 80,
            "pride": 30,
            "resentment": 5,
            "loyalty": 89,
            "error_streak": 0,
            "authorities": ["mediation"],
        },
    }


def _sample_meetings() -> list[dict[str, Any]]:
    return [
        {
            "id": "mtg_budget",
            "topic": "Token Budget Charter",
            "status": "completed",
            "caller_id": "gremory",
            "invitee_ids": ["reason"],
            "attendees": ["economy", "reason"],
            "rsvps": {"logos": {"decision": "accepted"}},
            "transcript": [{"speaker_id": "death", "text": "Stress test the caps."}],
        },
        {
            "id": "mtg_harmony",
            "topic": "Council Mediation Pact",
            "status": "active",
            "caller_id": "reason",
            "invitee_ids": ["custom"],
            "attendees": ["reason", "custom"],
            "rsvps": {},
            "transcript": [],
        },
    ]


def test_build_rows_order_roles_conclaves_and_attributes() -> None:
    res = _run_browser_ts(
        """
        const rows = buildShadeBrowserRows(input.shades, input.meetings);
        console.log(JSON.stringify({
          ids: rows.map((r) => r.id),
          roles: Object.fromEntries(rows.map((r) => [r.id, r.role])),
          conclaves: Object.fromEntries(rows.map((r) => [r.id, r.conclaveIds])),
          reasonAttrs: rows.find((r) => r.id === "reason")?.attributes,
          economyAuths: rows.find((r) => r.id === "economy")?.authorities,
          harmonyRole: deriveShadeRole({ id: "custom", title: "Shade of Harmony" }),
          chancellorRole: deriveShadeRole({ id: "misc", title: "High Arbiter · Envoy" }),
        }));
        """,
        {"shades": _sample_shades(), "meetings": _sample_meetings()},
    )
    assert res["ids"] == ["reason", "death", "economy", "custom"]
    assert res["roles"] == {
        "reason": "Reason",
        "death": "Death",
        "economy": "Economy",
        "custom": "Harmony",
    }
    assert res["conclaves"]["economy"] == ["mtg_budget"]
    assert res["conclaves"]["reason"] == ["mtg_budget", "mtg_harmony"]
    assert res["conclaves"]["death"] == ["mtg_budget"]
    assert res["conclaves"]["custom"] == ["mtg_harmony"]
    assert res["economyAuths"] == ["budget_audit", "tariff_review"]
    assert res["harmonyRole"] == "Harmony"
    assert res["chancellorRole"] == "High Arbiter"

    attr_keys = {a["key"] for a in res["reasonAttrs"]}
    assert {
        "alias",
        "role",
        "tier",
        "status",
        "mood",
        "bias",
        "merit",
        "loyalty",
        "pride",
        "resentment",
        "error_streak",
        "authorities",
        "conclaves",
    }.issubset(attr_keys)


def test_search_filtering_matches_name_alias_attribute_and_multi_token() -> None:
    res = _run_browser_ts(
        """
        const rows = buildShadeBrowserRows(input.shades, input.meetings);
        const q = (query) =>
          filterShadeBrowserRows(rows, { ...createEmptyBrowserFilters(), query }).map((r) => r.id);
        console.log(JSON.stringify({
          byName: q("ronova"),
          byAlias: q("logos"),
          byBias: q("loss aversion"),
          byAuthority: q("tariff_review"),
          byConclaveTopic: q("mediation pact"),
          multiToken: q("active harmony"),
          noMatch: q("nonexistent_attribute_xyz"),
          empty: q("   "),
        }));
        """,
        {"shades": _sample_shades(), "meetings": _sample_meetings()},
    )
    assert res["byName"] == ["death"]
    assert res["byAlias"] == ["reason"]
    assert res["byBias"] == ["economy"]
    assert res["byAuthority"] == ["economy"]
    assert res["byConclaveTopic"] == ["reason", "custom"]
    assert res["multiToken"] == ["reason", "custom"]
    assert res["noMatch"] == []
    assert res["empty"] == ["reason", "death", "economy", "custom"]


def test_filter_chip_toggle_and_multidimensional_filtering() -> None:
    res = _run_browser_ts(
        """
        const rows = buildShadeBrowserRows(input.shades, input.meetings);
        const facets = extractShadeBrowserFacets(rows);

        const toggledOn = toggleFilterChip([], "active");
        const toggledMulti = toggleFilterChip(toggledOn, "censured");
        const toggledOff = toggleFilterChip(toggledMulti, "active");

        const statusOr = filterShadeBrowserRows(rows, {
          ...createEmptyBrowserFilters(),
          statuses: toggledMulti,
        }).map((r) => r.id);

        const roleAndConclave = filterShadeBrowserRows(rows, {
          ...createEmptyBrowserFilters(),
          roles: ["Reason", "Death"],
          conclaves: ["mtg_harmony"],
        }).map((r) => r.id);

        const queryAndStatus = filterShadeBrowserRows(rows, {
          ...createEmptyBrowserFilters(),
          query: "token",
          statuses: ["stripped"],
        }).map((r) => r.id);

        const activeEmpty = hasActiveBrowserFilters(createEmptyBrowserFilters());
        const activeWithRole = hasActiveBrowserFilters({
          ...createEmptyBrowserFilters(),
          roles: ["Reason"],
        });

        console.log(JSON.stringify({
          facets,
          toggledOn,
          toggledMulti,
          toggledOff,
          statusOr,
          roleAndConclave,
          queryAndStatus,
          activeEmpty,
          activeWithRole,
        }));
        """,
        {"shades": _sample_shades(), "meetings": _sample_meetings()},
    )
    assert res["toggledOn"] == ["active"]
    assert res["toggledMulti"] == ["active", "censured"]
    assert res["toggledOff"] == ["censured"]
    assert res["statusOr"] == ["reason", "economy", "custom"]
    assert res["roleAndConclave"] == ["reason"]
    assert res["queryAndStatus"] == ["death"]
    assert res["activeEmpty"] is False
    assert res["activeWithRole"] is True

    role_counts = {o["value"]: o["count"] for o in res["facets"]["roles"]}
    status_counts = {o["value"]: o["count"] for o in res["facets"]["statuses"]}
    conclave_counts = {o["value"]: o["count"] for o in res["facets"]["conclaves"]}
    assert role_counts == {"Death": 1, "Economy": 1, "Harmony": 1, "Reason": 1}
    assert status_counts == {"active": 2, "censured": 1, "stripped": 1}
    assert conclave_counts == {"mtg_budget": 3, "mtg_harmony": 2}


def test_resolve_selected_shade_row_selection_and_fallbacks() -> None:
    res = _run_browser_ts(
        """
        const rows = buildShadeBrowserRows(input.shades, input.meetings);
        const filteredOnlyActive = filterShadeBrowserRows(rows, {
          ...createEmptyBrowserFilters(),
          statuses: ["active"],
        });
        console.log(JSON.stringify({
          explicit: resolveSelectedShadeRow(rows, "economy")?.id ?? null,
          fallbackWhenFilteredOut: resolveSelectedShadeRow(filteredOnlyActive, "death")?.id ?? null,
          emptyList: resolveSelectedShadeRow([], "reason"),
          missingId: resolveSelectedShadeRow(rows, null)?.id ?? null,
        }));
        """,
        {"shades": _sample_shades(), "meetings": _sample_meetings()},
    )
    assert res["explicit"] == "economy"
    assert res["fallbackWhenFilteredOut"] == "reason"
    assert res["emptyList"] is None
    assert res["missingId"] == "reason"


def test_inspector_dock_tab_wiring_and_no_dead_island() -> None:
    types_src = TYPES_TS.read_text(encoding="utf-8")
    store_src = LAYOUT_STORE_TS.read_text(encoding="utf-8")
    dock_src = INSPECTOR_DOCK_TSX.read_text(encoding="utf-8")
    browser_src = BROWSER_VIEW_TSX.read_text(encoding="utf-8")

    # 1. "browse" is a first-class CelestiaInspectorTab and validated in layout store
    tab_union = re.search(r"export type CelestiaInspectorTab\s*=\s*([^;]+);", types_src)
    assert tab_union is not None
    assert '"browse"' in tab_union.group(1)

    valid_tabs = re.search(r"VALID_INSPECTOR_TABS\s*=\s*new Set<CelestiaInspectorTab>\(\[([^\]]+)\]\)", store_src)
    assert valid_tabs is not None
    assert '"browse"' in valid_tabs.group(1)

    # 2. Store exposes selectShade and openShadeBrowser wired to "browse"
    assert "selectShade:" in store_src
    assert "openShadeBrowser:" in store_src
    assert 'rightInspectorTab: "browse"' in store_src

    # 3. CelestiaInspectorDock wires "browse" into tabs, click handler, and body render path
    assert 'id: "browse"' in dock_src
    assert "data-inspector-tab={t.id}" in dock_src
    assert 'setRightInspectorTab(t.id, true)' in dock_src
    assert 'inspectorTab === "browse"' in dock_src
    assert "<ShadeAttributeBrowser" in dock_src
    assert "selectShade(shadeId, true)" in dock_src

    # 4. Command palette registers act:shade-browser via openShadeBrowser
    registry_src = (
        REPO_ROOT / "web" / "src" / "components" / "celestia" / "celestiaCommandRegistry.ts"
    ).read_text(encoding="utf-8")
    palette_src = (
        REPO_ROOT / "web" / "src" / "components" / "celestia" / "CelestiaQuickPalette.tsx"
    ).read_text(encoding="utf-8")
    assert '"act:shade-browser"' in registry_src
    assert "openShadeBrowser" in registry_src
    assert "openShadeBrowser" in palette_src

    # 5. ShadeAttributeBrowser has real-time search, filter chips, row selection, detail panel, zero polling/hidden wrappers
    assert 'type="search"' in browser_src
    assert "aria-pressed={active}" in browser_src
    assert 'role="option"' in browser_src
    assert "onSelectShade(row.id)" in browser_src
    assert "onOpenDetail(selectedRow.id)" in browser_src
    assert "setInterval" not in browser_src
    assert 'display: "none"' not in browser_src
    assert "display:'none'" not in browser_src
