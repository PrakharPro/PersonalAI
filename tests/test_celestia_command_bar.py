from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_TS = REPO_ROOT / "web" / "src" / "components" / "celestia" / "celestiaCommandRegistry.ts"
COMMAND_BAR_TSX = REPO_ROOT / "web" / "src" / "components" / "celestia" / "CelestiaCommandBar.tsx"
QUICK_PALETTE_TSX = REPO_ROOT / "web" / "src" / "components" / "celestia" / "CelestiaQuickPalette.tsx"
SHORTCUTS_TS = REPO_ROOT / "web" / "src" / "components" / "celestia" / "useCelestiaShortcuts.ts"
CELESTIA_VIEW_TSX = REPO_ROOT / "web" / "src" / "views" / "CelestiaView.tsx"
APP_TSX = REPO_ROOT / "web" / "src" / "App.tsx"

SAMPLE_MODULES: list[dict[str, Any]] = [
    {"id": "throne", "label": "Throne & Shades", "shortLabel": "Throne", "group": "governance", "shortcutDigit": 1},
    {"id": "conclaves", "label": "Conclaves & Logs", "shortLabel": "Conclaves", "group": "governance", "shortcutDigit": 2},
    {
        "id": "parliament",
        "label": "Parliament & Petitions",
        "shortLabel": "Parliament",
        "group": "governance",
        "shortcutDigit": 8,
        "rulingEntityId": "heavenly_principles",
        "summonAlias": "@heavenly_principles ",
        "domainNote": "Legislature",
    },
    {
        "id": "tot",
        "label": "Tree of Thought",
        "shortLabel": "Tree",
        "group": "labs",
        "shortcutDigit": 3,
        "rulingEntityId": "reason",
        "summonAlias": "@logos ",
        "domainNote": "Reason",
    },
    {
        "id": "foresight",
        "label": "Neural Foresight",
        "shortLabel": "Foresight",
        "group": "labs",
        "shortcutDigit": 4,
        "rulingEntityId": "time",
        "summonAlias": "@istaroth ",
        "domainNote": "Time",
    },
    {
        "id": "evolver",
        "label": "Evolution Lab",
        "shortLabel": "Evolver",
        "group": "labs",
        "shortcutDigit": 5,
        "rulingEntityId": "life",
        "summonAlias": "@naberius ",
        "domainNote": "Life",
    },
    {
        "id": "arena",
        "label": "Red/Blue Arena",
        "shortLabel": "Arena",
        "group": "labs",
        "shortcutDigit": 6,
        "rulingEntityId": "death",
        "summonAlias": "@ronova ",
        "domainNote": "Death",
    },
    {
        "id": "ouroboros",
        "label": "Ouroboros",
        "shortLabel": "Ouroboros",
        "group": "vitality",
        "shortcutDigit": 7,
        "rulingEntityId": "heavenly_principles",
        "summonAlias": "/decree ",
        "domainNote": "Sovereign",
    },
]

SAMPLE_ENTITIES: list[dict[str, str]] = [
    {"id": "heavenly_principles", "name": "The Heavenly Principles", "shortName": "Throne", "title": "Sovereign Meta-Governor"},
    {"id": "reason", "name": "Logos", "shortName": "Logos", "title": "Shade of Reason"},
    {"id": "space", "name": "Asmoday", "shortName": "Asmoday", "title": "Shade of Space"},
    {"id": "time", "name": "Istaroth", "shortName": "Istaroth", "title": "Shade of Time"},
    {"id": "life", "name": "Naberius", "shortName": "Naberius", "title": "Shade of Life"},
    {"id": "death", "name": "Ronova", "shortName": "Ronova", "title": "Shade of Death"},
    {"id": "economy", "name": "Gremory", "shortName": "Gremory", "title": "Iron Chancellor · Spymaster"},
]

SAMPLE_RUNS: list[dict[str, str]] = [
    {"runId": "run_1", "label": "Sovereign Oversight Audit", "phase": "running", "statusDetail": "Checking invariants"},
    {"runId": "run_2", "label": "Ouroboros Cycle #4", "phase": "completed", "statusDetail": "Healthy"},
]


def _run_registry(script_body: str, payload: dict[str, Any] | None = None) -> Any:
    """Execute pure celestiaCommandRegistry.ts directly via Node 24 native TypeScript stripping."""
    module_url = REGISTRY_TS.as_uri()
    js = (
        f'import {{ '
        f'CELESTIA_MODULE_BY_DIGIT, CELESTIA_MODULE_KEYWORDS, '
        f'mergeHighlightSpans, fuzzyMatchText, scoreCelestiaCommand, rankCelestiaCommands, '
        f'createCelestiaCommandRegistry, buildDefaultCelestiaCommands, resolveCelestiaShortcutAction '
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


def test_registry_register_dedupe_unregister_and_list() -> None:
    res = _run_registry(
        """
        const reg = createCelestiaCommandRegistry();
        const noop = () => {};
        const a1 = { id: "cmd:a", group: "Actions", label: "Alpha One", onSelect: noop };
        const a2 = { id: "cmd:a", group: "Actions", label: "Alpha Replaced", onSelect: noop };
        const b1 = { id: "cmd:b", group: "Modules", label: "Beta", onSelect: noop };

        const unsubA1 = reg.register(a1);
        const unsubB = reg.register(b1);
        const lenAfterTwo = reg.list().length;
        const hasA = reg.has("cmd:a");

        // Re-registering same ID replaces in place without duplicating
        const unsubA2 = reg.register(a2);
        const lenAfterDedupe = reg.list().length;
        const labelAfterReplace = reg.get("cmd:a")?.label;

        // Stale unsubA1 must NOT remove a2
        unsubA1();
        const stillHasA2 = reg.has("cmd:a");

        // Current unsubA2 removes a2
        unsubA2();
        const hasAAfterUnsub = reg.has("cmd:a");
        const removedB = reg.unregister("cmd:b");
        const removedMissing = reg.unregister("cmd:missing");

        reg.registerMany([a1, b1]);
        const lenAfterMany = reg.list().length;
        reg.clear();
        const lenAfterClear = reg.list().length;

        // Also ensure unsubB after clear is safe
        unsubB();

        console.log(JSON.stringify({
          lenAfterTwo,
          hasA,
          lenAfterDedupe,
          labelAfterReplace,
          stillHasA2,
          hasAAfterUnsub,
          removedB,
          removedMissing,
          lenAfterMany,
          lenAfterClear,
        }));
        """
    )
    assert res == {
        "lenAfterTwo": 2,
        "hasA": True,
        "lenAfterDedupe": 2,
        "labelAfterReplace": "Alpha Replaced",
        "stillHasA2": True,
        "hasAAfterUnsub": False,
        "removedB": True,
        "removedMissing": False,
        "lenAfterMany": 2,
        "lenAfterClear": 0,
    }


def test_default_commands_cover_workspaces_shades_inspector_and_telemetry_actions() -> None:
    res = _run_registry(
        """
        const calls = [];
        const handlers = {
          closePalette: () => calls.push(["close"]),
          setCelestiaTab: (tab) => calls.push(["tab", tab]),
          openChamber: (id) => calls.push(["chamber", id]),
          inspectShade: (id) => calls.push(["inspect", id]),
          applyPreset: (p) => calls.push(["preset", p]),
          cycleLeftDock: () => calls.push(["cycleLeft"]),
          toggleRightInspector: () => calls.push(["toggleRight"]),
          toggleBottomDrawer: (t) => calls.push(["toggleBottom", t ?? null]),
          setDensity: (d) => calls.push(["density", d]),
          resetLayout: () => calls.push(["reset"]),
          clearSplit: () => calls.push(["clearSplit"]),
          openConveneModal: () => calls.push(["convene"]),
          openOversight: () => calls.push(["oversight"]),
          runOversightAudit: () => calls.push(["audit"]),
          runOuroborosCycle: () => calls.push(["ouro"]),
          setAdminMode: (v) => calls.push(["admin", v]),
          openGlobalPalette: () => calls.push(["globalPalette"]),
        };
        const items = buildDefaultCelestiaCommands(
          {
            modules: input.modules,
            entities: input.entities,
            adminMode: false,
            density: "comfortable",
            pinnedSplitKind: "none",
            recentRuns: input.runs,
          },
          handlers
        );
        const reg = createCelestiaCommandRegistry(items);

        const trigger = (id) => {
          calls.length = 0;
          const item = reg.get(id);
          if (!item) throw new Error("Missing command: " + id);
          item.onSelect();
          return calls.slice();
        };

        console.log(JSON.stringify({
          totalCount: items.length,
          hasAllModules: input.modules.every((m) => reg.has("mod:" + m.id)),
          hasAllEntitiesChat: input.entities.every((e) => reg.has("chat:" + e.id)),
          hasNonSovereignInspect: input.entities
            .filter((e) => e.id !== "heavenly_principles")
            .every((e) => reg.has("inspect:" + e.id)),
          noSovereignInspect: !reg.has("inspect:heavenly_principles"),
          throne: trigger("mod:throne"),
          conclaves: trigger("mod:conclaves"),
          parliament: trigger("mod:parliament"),
          ouroboros: trigger("mod:ouroboros"),
          arena: trigger("mod:arena"),
          inspectReason: trigger("inspect:reason"),
          chatDeath: trigger("chat:death"),
          dockBottom: trigger("dock:bottom"),
          globalPalette: trigger("act:global-palette"),
        }));
        """,
        {"modules": SAMPLE_MODULES, "entities": SAMPLE_ENTITIES, "runs": SAMPLE_RUNS},
    )

    assert res["hasAllModules"] is True
    assert res["hasAllEntitiesChat"] is True
    assert res["hasNonSovereignInspect"] is True
    assert res["noSovereignInspect"] is True
    assert res["throne"] == [["close"], ["tab", "throne"]]
    assert res["conclaves"] == [["close"], ["tab", "conclaves"]]
    assert res["parliament"] == [["close"], ["tab", "parliament"]]
    assert res["ouroboros"] == [["close"], ["tab", "ouroboros"]]
    assert res["arena"] == [["close"], ["tab", "arena"]]
    assert res["inspectReason"] == [["close"], ["inspect", "reason"]]
    assert res["chatDeath"] == [["close"], ["chamber", "death"]]
    assert res["dockBottom"] == [["close"], ["toggleBottom", None]]
    assert res["globalPalette"] == [["close"], ["globalPalette"]]


def test_fuzzy_match_ranking_and_highlight_spans() -> None:
    res = _run_registry(
        """
        const noop = () => {};
        const items = buildDefaultCelestiaCommands(
          {
            modules: input.modules,
            entities: input.entities,
            adminMode: false,
            density: "comfortable",
            pinnedSplitKind: "none",
            recentRuns: input.runs,
          },
          {
            closePalette: noop,
            setCelestiaTab: noop,
            openChamber: noop,
            inspectShade: noop,
            applyPreset: noop,
            cycleLeftDock: noop,
            toggleRightInspector: noop,
            toggleBottomDrawer: noop,
            setDensity: noop,
            resetLayout: noop,
            clearSplit: noop,
            openConveneModal: noop,
            openOversight: noop,
            runOversightAudit: noop,
            runOuroborosCycle: noop,
            setAdminMode: noop,
            openGlobalPalette: noop,
          }
        );
        const reg = createCelestiaCommandRegistry(items);

        const checkSpans = (matches) => matches.every((m) => {
          let prevEnd = -1;
          for (const [s, e] of m.matches) {
            if (s < 0 || e > m.item.label.length || e <= s || s <= prevEnd) {
              return false;
            }
            prevEnd = e;
          }
          return true;
        });

        const summarize = (q) => {
          const ms = reg.search(q);
          return {
            ids: ms.map((m) => m.item.id),
            top: ms[0] ? { id: ms[0].item.id, score: ms[0].score, matches: ms[0].matches, field: ms[0].matchedField } : null,
            spansValid: checkSpans(ms),
          };
        };

        const emptySearch = reg.search("   ");

        console.log(JSON.stringify({
          emptyCount: emptySearch.length,
          defaultCount: items.length,
          emptyMatchesAllEmpty: emptySearch.every((m) => m.matches.length === 0 && m.score === 0),
          emptySameOrder: emptySearch.every((m, idx) => m.item.id === items[idx].id),
          ouroboros: summarize("Ouroboros"),
          parl: summarize("parl"),
          bills: summarize("bills"),
          laws: summarize("laws"),
          tot: summarize("tot"),
          rba: summarize("rba"),
          logosInspect: summarize("logos inspect"),
          redBlue: summarize("red blue"),
          telemetryDrawer: summarize("telemetry drawer"),
          noMatch: summarize("zzzzqqqqxxxx"),
          mergedSpans: mergeHighlightSpans([[3, 5], [0, 2], [2, 4], [7, 9]]),
        }));
        """,
        {"modules": SAMPLE_MODULES, "entities": SAMPLE_ENTITIES, "runs": SAMPLE_RUNS},
    )

    assert res["emptyCount"] == res["defaultCount"]
    assert res["emptyMatchesAllEmpty"] is True
    assert res["emptySameOrder"] is True
    assert res["ouroboros"]["top"]["id"] == "mod:ouroboros"
    assert res["ouroboros"]["ids"].index("mod:ouroboros") < res["ouroboros"]["ids"].index("act:run-ouro")
    assert res["parl"]["top"]["id"] == "mod:parliament"
    assert "mod:parliament" in res["bills"]["ids"]
    assert "mod:parliament" in res["laws"]["ids"]
    assert res["tot"]["top"]["id"] == "mod:tot"
    assert len(res["tot"]["top"]["matches"]) > 0
    assert "mod:arena" in res["rba"]["ids"]
    assert res["logosInspect"]["top"]["id"] == "inspect:reason"
    assert "chat:reason" not in res["logosInspect"]["ids"]
    assert res["redBlue"]["top"]["id"] == "mod:arena"
    assert res["telemetryDrawer"]["top"]["id"] == "dock:bottom"
    assert res["noMatch"]["ids"] == []
    assert res["mergedSpans"] == [[0, 5], [7, 9]]
    for key in ("ouroboros", "parl", "bills", "laws", "tot", "rba", "logosInspect", "redBlue", "telemetryDrawer"):
        assert res[key]["spansValid"] is True, f"Invalid highlight spans for {key}: {res[key]}"


def test_keyboard_shortcut_resolution_and_guards() -> None:
    res = _run_registry(
        """
        const baseCtx = {
          editable: false,
          quickPaletteOpen: false,
          hasActiveModal: false,
          hasMobileDrawer: false,
          inCelestiaDeck: true,
        };
        const call = (ev, ctx) => resolveCelestiaShortcutAction(ev, { ...baseCtx, ...(ctx || {}) });

        console.log(JSON.stringify({
          ctrlK: call({ key: "k", code: "KeyK", ctrlKey: true }),
          cmdK: call({ key: "k", code: "KeyK", metaKey: true }),
          ctrlKInInput: call({ key: "k", code: "KeyK", ctrlKey: true }, { editable: true }),
          cmdKInInput: call({ key: "k", code: "KeyK", metaKey: true }, { editable: true }),
          altK: call({ key: "k", code: "KeyK", altKey: true }),
          ctrlShiftK: call({ key: "K", code: "KeyK", ctrlKey: true, shiftKey: true }),
          cmdShiftK: call({ key: "K", code: "KeyK", metaKey: true, shiftKey: true }),
          escPalette: call({ key: "Escape" }, { quickPaletteOpen: true, hasActiveModal: true, hasMobileDrawer: true, editable: true }),
          escModal: call({ key: "Escape" }, { hasActiveModal: true, hasMobileDrawer: true }),
          escDrawer: call({ key: "Escape" }, { hasMobileDrawer: true }),
          escBlur: call({ key: "Escape" }, { editable: true, inCelestiaDeck: true }),
          escNoopOutside: call({ key: "Escape" }, { editable: true, inCelestiaDeck: false }),
          digits: ["Digit1","Digit2","Digit3","Digit4","Digit5","Digit6","Digit7","Digit8"].map(
            (code) => call({ key: "", code, ctrlKey: true, shiftKey: true })
          ),
          digitInInput: call({ key: "", code: "Digit1", ctrlKey: true, shiftKey: true }, { editable: true }),
          alt1: call({ key: "1", code: "Digit1", altKey: true }),
          alt2: call({ key: "2", code: "Digit2", altKey: true }),
          alt3: call({ key: "3", code: "Digit3", altKey: true }),
          alt0: call({ key: "0", code: "Digit0", altKey: true }),
          altLeft: call({ key: "[", code: "BracketLeft", altKey: true }),
          altRight: call({ key: "]", code: "BracketRight", altKey: true }),
          altT: call({ key: "t", code: "KeyT", altKey: true }),
          altC: call({ key: "c", code: "KeyC", altKey: true }),
          altP: call({ key: "p", code: "KeyP", altKey: true }),
          altTInInput: call({ key: "t", code: "KeyT", altKey: true }, { editable: true }),
          altSpace: call({ key: " ", code: "Space", altKey: true }),
          altS: call({ key: "s", code: "KeyS", altKey: true }),
        }));
        """
    )

    assert res["ctrlK"] == {"type": "toggle_quick_palette"}
    assert res["cmdK"] == {"type": "toggle_quick_palette"}
    assert res["ctrlKInInput"] == {"type": "toggle_quick_palette"}
    assert res["cmdKInInput"] == {"type": "toggle_quick_palette"}
    assert res["altK"] == {"type": "toggle_quick_palette"}
    assert res["ctrlShiftK"] is None
    assert res["cmdShiftK"] is None

    assert res["escPalette"] == {"type": "close_quick_palette"}
    assert res["escModal"] == {"type": "close_modal"}
    assert res["escDrawer"] == {"type": "close_mobile_drawers"}
    assert res["escBlur"] == {"type": "blur_editable"}
    assert res["escNoopOutside"] is None

    assert res["digits"] == [
        {"type": "switch_tab", "tab": "throne"},
        {"type": "switch_tab", "tab": "conclaves"},
        {"type": "switch_tab", "tab": "tot"},
        {"type": "switch_tab", "tab": "foresight"},
        {"type": "switch_tab", "tab": "evolver"},
        {"type": "switch_tab", "tab": "arena"},
        {"type": "switch_tab", "tab": "ouroboros"},
        {"type": "switch_tab", "tab": "parliament"},
    ]
    assert res["digitInInput"] is None

    assert res["alt1"] == {"type": "apply_preset", "preset": "focus"}
    assert res["alt2"] == {"type": "apply_preset", "preset": "command"}
    assert res["alt3"] == {"type": "apply_preset", "preset": "telemetry"}
    assert res["alt0"] == {"type": "reset_layout"}
    assert res["altLeft"] == {"type": "cycle_left_dock"}
    assert res["altRight"] == {"type": "toggle_right_inspector"}
    assert res["altT"] == {"type": "toggle_bottom_drawer"}
    assert res["altC"] == {"type": "open_chamber"}
    assert res["altP"] == {"type": "toggle_split"}
    assert res["altTInInput"] is None
    assert res["altSpace"] is None
    assert res["altS"] is None


def test_static_invariants_and_component_wiring() -> None:
    registry_src = REGISTRY_TS.read_text(encoding="utf-8")
    command_bar_src = COMMAND_BAR_TSX.read_text(encoding="utf-8")
    palette_src = QUICK_PALETTE_TSX.read_text(encoding="utf-8")
    shortcuts_src = SHORTCUTS_TS.read_text(encoding="utf-8")
    view_src = CELESTIA_VIEW_TSX.read_text(encoding="utf-8")
    app_src = APP_TSX.read_text(encoding="utf-8")

    # Pure registry module: import type only, zero DOM/network/timer tokens
    import_lines = [line.strip() for line in registry_src.splitlines() if line.strip().startswith("import ")]
    assert import_lines, "Expected type-only imports in celestiaCommandRegistry.ts"
    for line in import_lines:
        assert line.startswith("import type "), f"Non-type import forbidden in registry: {line}"

    for forbidden in ("React", "document.", "window.", "fetch(", "setInterval", "setTimeout", "api."):
        assert forbidden not in registry_src, f"Forbidden token {forbidden!r} in celestiaCommandRegistry.ts"

    # Zero polling loops across Celestia command bar / palette / shortcuts / view
    for path, src in (
        (COMMAND_BAR_TSX, command_bar_src),
        (QUICK_PALETTE_TSX, palette_src),
        (SHORTCUTS_TS, shortcuts_src),
        (CELESTIA_VIEW_TSX, view_src),
    ):
        assert "setInterval" not in src, f"setInterval forbidden in {path.name}"

    # Wiring checks
    assert 'aria-keyshortcuts="Control+K Meta+K Alt+K"' in command_bar_src
    assert "paletteKeyLabel" in command_bar_src

    for snippet in (
        "createCelestiaCommandRegistry",
        "buildDefaultCelestiaCommands",
        'role="combobox"',
        'role="listbox"',
        'role="option"',
        "aria-activedescendant",
        "scrollIntoView",
        'e.key === "Home"',
        'e.key === "End"',
        "Ctrl+Shift+K Global Palette",
    ):
        assert snippet in palette_src, f"Missing {snippet!r} in CelestiaQuickPalette.tsx"

    assert "resolveCelestiaShortcutAction" in shortcuts_src
    assert "setQuickPaletteOpen(false)" in view_src
    assert 'nav === "celestia" && !e.shiftKey' in app_src
    assert 'nav === "celestia" && useCelestiaLayoutStore.getState().quickPaletteOpen' in app_src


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
