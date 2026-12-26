from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMAND_CENTER_TSX = REPO_ROOT / "web" / "src" / "views" / "CommandCenterView.tsx"
HELPERS_START = "// --- PURE COMMAND PALETTE HELPERS START ---"
HELPERS_END = "// --- PURE COMMAND PALETTE HELPERS END ---"


def _extract_pure_palette_helpers() -> str:
    src = COMMAND_CENTER_TSX.read_text(encoding="utf-8")
    start_idx = src.index(HELPERS_START)
    end_idx = src.index(HELPERS_END)
    assert start_idx < end_idx, "Invalid pure palette helper markers in CommandCenterView.tsx"
    return src[start_idx + len(HELPERS_START) : end_idx].strip()


def _run_node(script: str) -> dict[str, object]:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        shell=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_fuzzy_filter_scoring_and_ranking_via_node(tmp_path: Path) -> None:
    mod_path = tmp_path / "cc_palette_helpers.ts"
    mod_path.write_text(_extract_pure_palette_helpers(), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  mergePaletteHighlightSpans,
  fuzzyScoreText,
  filterCommandCenterPaletteItems,
  createCommandCenterPaletteRegistry,
  buildCommandCenterPaletteCommands,
}} from {json.dumps(mod_path.as_uri())};

// Tier ordering: exact > prefix > word-boundary substring > mid-word substring > subsequence
const exact = fuzzyScoreText("runs", "runs");
const prefix = fuzzyScoreText("runs console", "runs");
const wordBoundary = fuzzyScoreText("open runs console", "runs");
const midWord = fuzzyScoreText("overruns view", "runs");
const subseq = fuzzyScoreText("review units now smoothly", "runs");
assert(exact && prefix && wordBoundary && midWord && subseq);
assert(exact.score > prefix.score, "exact must beat prefix");
assert(prefix.score > wordBoundary.score, "prefix must beat word boundary");
assert(wordBoundary.score > midWord.score, "word boundary must beat mid-word");
assert(midWord.score > subseq.score, "mid-word must beat subsequence");

// Span merging coalesces overlapping and adjacent spans
assert.deepEqual(
  mergePaletteHighlightSpans([[4, 6], [0, 2], [2, 4], [8, 9], [10, 12]]),
  [[0, 6], [8, 9], [10, 12]]
);

const noop = () => {{}};
const commands = buildCommandCenterPaletteCommands(
  {{
    stewardEnabled: true,
    ragPanelCollapsed: false,
    activeMissions: 2,
    pendingProposals: 1,
    recentCelestiaRuns: [
      {{ runId: "r-101", label: "Audit Pantheon", phase: "running", statusDetail: "Scanning" }},
    ],
  }},
  {{
    closePalette: noop,
    openRuns: noop,
    openMemoryJournal: noop,
    openCapabilities: noop,
    openChat: noop,
    openCelestia: noop,
    openShadeConclave: noop,
    runStewardSweep: noop,
    toggleStewardEnabled: noop,
    createSnapshot: noop,
    refreshCockpit: noop,
    toggleRagTraces: noop,
    toggleCouncilMode: noop,
    openSettings: noop,
    openGlobalPalette: noop,
  }}
);
const reg = createCommandCenterPaletteRegistry(commands);

// Empty / whitespace query preserves registration order and score 0
const emptyRes = reg.filter("   ");
assert.equal(emptyRes.length, commands.length);
assert.ok(emptyRes.every((m, idx) => m.score === 0 && m.labelSpans.length === 0 && m.item.id === commands[idx].id));

const validateSpans = (matches) => {{
  for (const m of matches) {{
    let prevEnd = -1;
    for (const [s, e] of m.labelSpans) {{
      assert.ok(s >= 0 && e > s && e <= m.item.label.length, `Out-of-bounds span for ${{m.item.id}}`);
      assert.ok(s > prevEnd, `Overlapping or unordered span for ${{m.item.id}}`);
      prevEnd = e;
    }}
  }}
}};

const expectations = [
  ["runs", "nav:runs"],
  ["memory", "nav:memory"],
  ["mj", "nav:memory"],
  ["cap", "nav:capabilities"],
  ["celestia", "celestia:throne"],
  ["steward", "steward:sweep"],
  ["stwd", "steward:sweep"],
  ["conclave", "celestia:conclaves"],
  ["sc", "celestia:conclaves"],
  ["ouro", "celestia:ouroboros"],
  ["tot", "celestia:tot"],
  ["arena", "celestia:arena"],
  ["shade conclave", "celestia:conclaves"],
  ["memory journal", "nav:memory"],
  ["steward sweep", "steward:sweep"],
];

for (const [q, expectedId] of expectations) {{
  const res = filterCommandCenterPaletteItems(commands, q);
  assert.ok(res.length > 0, `Expected match for query ${{JSON.stringify(q)}}`);
  validateSpans(res);
  const ids = res.map((m) => m.item.id);
  assert.ok(ids.includes(expectedId), `Query ${{JSON.stringify(q)}} missing ${{expectedId}} in ${{ids.join(",")}}`);
  if (["runs", "memory", "cap", "conclave", "ouro", "arena", "shade conclave", "memory journal", "steward sweep"].includes(q)) {{
    assert.equal(res[0].item.id, expectedId, `Expected ${{expectedId}} top for ${{JSON.stringify(q)}}, got ${{res[0].item.id}}`);
  }}
}}

// Non-matching query returns empty list
assert.deepEqual(reg.filter("zzzxxyyqqq999"), []);

console.log(JSON.stringify({{ ok: true, checked: expectations.length }}));
"""
    assert _run_node(js)["ok"] is True


def test_command_registration_dedupe_unregister_and_list_via_node(tmp_path: Path) -> None:
    mod_path = tmp_path / "cc_palette_helpers.ts"
    mod_path.write_text(_extract_pure_palette_helpers(), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{ createCommandCenterPaletteRegistry }} from {json.dumps(mod_path.as_uri())};

const noop = () => {{}};
const reg = createCommandCenterPaletteRegistry();

const cmdA1 = {{ id: "cmd:a", category: "Navigation", label: "Alpha Original", onSelect: noop }};
const cmdA2 = {{ id: "cmd:a", category: "Navigation", label: "Alpha Replacement", onSelect: noop }};
const cmdB = {{ id: "cmd:b", category: "Celestia", label: "Beta Module", onSelect: noop }};

const unsubA1 = reg.register(cmdA1);
const unsubB = reg.register(cmdB);
assert.equal(reg.list().length, 2);
assert.equal(reg.has("cmd:a"), true);

// Re-register replaces in place without duplicate entry
const unsubA2 = reg.register(cmdA2);
assert.equal(reg.list().length, 2);
assert.equal(reg.get("cmd:a")?.label, "Alpha Replacement");

// Stale unsubscribe must not remove replacement
unsubA1();
assert.equal(reg.has("cmd:a"), true);
assert.equal(reg.get("cmd:a")?.label, "Alpha Replacement");

// Current unsubscribe removes replacement
unsubA2();
assert.equal(reg.has("cmd:a"), false);
assert.equal(reg.unregister("cmd:b"), true);
assert.equal(reg.unregister("cmd:missing"), false);

// registerMany and clear
const unsubMany = reg.registerMany([cmdA1, cmdB]);
assert.equal(reg.list().length, 2);
unsubMany();
assert.equal(reg.list().length, 0);

reg.registerMany([cmdA1, cmdB]);
reg.clear();
assert.equal(reg.list().length, 0);
unsubB();

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node(js)["ok"] is True


def test_keyboard_open_close_navigation_and_ctrl_k_via_node(tmp_path: Path) -> None:
    mod_path = tmp_path / "cc_palette_helpers.ts"
    mod_path.write_text(_extract_pure_palette_helpers(), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  resolveCommandPaletteKeyAction,
  stepCommandPaletteIndex,
}} from {json.dumps(mod_path.as_uri())};

// Open/close with Ctrl+K and Cmd+K
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "k", code: "KeyK", ctrlKey: true }}, false), {{ type: "open" }});
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "K", metaKey: true }}, false), {{ type: "open" }});
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "k", code: "KeyK", ctrlKey: true }}, true), {{ type: "close" }});
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "k", code: "KeyK", metaKey: true }}, true), {{ type: "close" }});

// Ctrl+Shift+K yields to global palette
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "K", code: "KeyK", ctrlKey: true, shiftKey: true }}, true), {{ type: "close_for_global" }});
assert.equal(resolveCommandPaletteKeyAction({{ key: "K", code: "KeyK", metaKey: true, shiftKey: true }}, false), null);

// Ctrl+Alt+K ignored
assert.equal(resolveCommandPaletteKeyAction({{ key: "k", code: "KeyK", ctrlKey: true, altKey: true }}, false), null);
assert.equal(resolveCommandPaletteKeyAction({{ key: "k", code: "KeyK", ctrlKey: true, altKey: true }}, true), null);

// Escape & navigation keys only act when open
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "Escape" }}, true), {{ type: "close" }});
assert.equal(resolveCommandPaletteKeyAction({{ key: "Escape" }}, false), null);
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "ArrowDown" }}, true), {{ type: "move", delta: 1 }});
assert.equal(resolveCommandPaletteKeyAction({{ key: "ArrowDown" }}, false), null);
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "ArrowUp" }}, true), {{ type: "move", delta: -1 }});
assert.equal(resolveCommandPaletteKeyAction({{ key: "ArrowUp" }}, false), null);
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "Home" }}, true), {{ type: "first" }});
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "End" }}, true), {{ type: "last" }});
assert.deepEqual(resolveCommandPaletteKeyAction({{ key: "Enter" }}, true), {{ type: "select" }});
assert.equal(resolveCommandPaletteKeyAction({{ key: "Enter" }}, false), null);

// Index stepping wraps around and handles empty list
assert.equal(stepCommandPaletteIndex(0, 0, 1), 0);
assert.equal(stepCommandPaletteIndex(2, 0, -1), 0);
assert.equal(stepCommandPaletteIndex(0, 4, 1), 1);
assert.equal(stepCommandPaletteIndex(3, 4, 1), 0);
assert.equal(stepCommandPaletteIndex(0, 4, -1), 3);
assert.equal(stepCommandPaletteIndex(2, 4, -1), 1);

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node(js)["ok"] is True


def test_default_commands_and_action_dispatch_via_node(tmp_path: Path) -> None:
    mod_path = tmp_path / "cc_palette_helpers.ts"
    mod_path.write_text(_extract_pure_palette_helpers(), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  buildCommandCenterPaletteCommands,
  createCommandCenterPaletteRegistry,
  dispatchCommandPaletteSelection,
}} from {json.dumps(mod_path.as_uri())};

const calls = [];
const commands = buildCommandCenterPaletteCommands(
  {{
    stewardEnabled: false,
    ragPanelCollapsed: true,
    activeMissions: 3,
    pendingProposals: 2,
    recentCelestiaRuns: [
      {{ runId: "cel-1", label: "Sovereign Audit", phase: "running", statusDetail: "Checking" }},
      {{ runId: "cel-2", label: "Ouroboros #7", phase: "completed", statusDetail: "Healthy" }},
    ],
  }},
  {{
    closePalette: () => calls.push(["close"]),
    openRuns: () => calls.push(["runs"]),
    openMemoryJournal: () => calls.push(["memory"]),
    openCapabilities: (tab) => calls.push(["capabilities", tab ?? null]),
    openChat: () => calls.push(["chat"]),
    openCelestia: (tab) => calls.push(["celestia", tab ?? null]),
    openShadeConclave: () => calls.push(["conclaves"]),
    runStewardSweep: () => calls.push(["steward_sweep"]),
    toggleStewardEnabled: () => calls.push(["steward_toggle"]),
    createSnapshot: () => calls.push(["snapshot"]),
    refreshCockpit: () => calls.push(["refresh"]),
    toggleRagTraces: () => calls.push(["rag"]),
    toggleCouncilMode: () => calls.push(["council"]),
    openSettings: (tab) => calls.push(["settings", tab ?? null]),
    openGlobalPalette: () => calls.push(["global"]),
  }}
);

const reg = createCommandCenterPaletteRegistry(commands);
const requiredIds = [
  "nav:runs",
  "nav:memory",
  "nav:capabilities",
  "nav:forge",
  "nav:apps",
  "nav:chat",
  "celestia:throne",
  "celestia:conclaves",
  "celestia:parliament",
  "celestia:tot",
  "celestia:foresight",
  "celestia:evolver",
  "celestia:arena",
  "celestia:ouroboros",
  "steward:sweep",
  "steward:toggle",
  "cockpit:snapshot",
  "cockpit:refresh",
  "cockpit:rag",
  "cockpit:council",
  "cockpit:remote",
  "cockpit:global-palette",
  "celestia-run:cel-1",
  "celestia-run:cel-2",
];
for (const id of requiredIds) {{
  assert.ok(reg.has(id), `Missing default command ${{id}}`);
}}

const dispatchById = (id) => {{
  calls.length = 0;
  const matches = reg.list().map((item) => ({{ item, score: 0, labelSpans: [], matchedField: "all" }}));
  const idx = matches.findIndex((m) => m.item.id === id);
  const picked = dispatchCommandPaletteSelection(matches, idx);
  assert.equal(picked?.id, id);
  assert.deepEqual(calls[0], ["close"], `Expected closePalette first for ${{id}}`);
  return calls.slice();
}};

assert.deepEqual(dispatchById("nav:runs"), [["close"], ["runs"]]);
assert.deepEqual(dispatchById("nav:memory"), [["close"], ["memory"]]);
assert.deepEqual(dispatchById("nav:capabilities"), [["close"], ["capabilities", null]]);
assert.deepEqual(dispatchById("nav:forge"), [["close"], ["capabilities", "forge"]]);
assert.deepEqual(dispatchById("celestia:conclaves"), [["close"], ["conclaves"]]);
assert.deepEqual(dispatchById("celestia:ouroboros"), [["close"], ["celestia", "ouroboros"]]);
assert.deepEqual(dispatchById("steward:sweep"), [["close"], ["steward_sweep"]]);
assert.deepEqual(dispatchById("steward:toggle"), [["close"], ["steward_toggle"]]);
assert.deepEqual(dispatchById("celestia-run:cel-1"), [["close"], ["celestia", "throne"]]);
assert.deepEqual(dispatchById("cockpit:global-palette"), [["close"], ["global"]]);

// Out-of-bounds and empty dispatch safely return null
assert.equal(dispatchCommandPaletteSelection([], 0), null);
assert.equal(dispatchCommandPaletteSelection(reg.filter("runs"), -1), null);
assert.equal(dispatchCommandPaletteSelection(reg.filter("runs"), 999), null);

console.log(JSON.stringify({{ ok: true, count: commands.length }}));
"""
    assert _run_node(js)["ok"] is True


def test_pure_palette_helpers_pass_strict_tsc(tmp_path: Path) -> None:
    mod_path = tmp_path / "cc_palette_helpers.ts"
    mod_path.write_text(_extract_pure_palette_helpers(), encoding="utf-8")

    tsc_bin = shutil.which("tsc")
    if not tsc_bin:
        return

    cmd = (
        [
            "cmd.exe",
            "/c",
            "tsc",
            "--noEmit",
            "--strict",
            "--target",
            "ES2022",
            "--module",
            "ESNext",
            "--skipLibCheck",
            str(mod_path),
        ]
        if sys.platform == "win32"
        else [
            tsc_bin,
            "--noEmit",
            "--strict",
            "--target",
            "ES2022",
            "--module",
            "ESNext",
            "--skipLibCheck",
            str(mod_path),
        ]
    )
    proc = subprocess.run(cmd, cwd=str(tmp_path), capture_output=True, text=True, timeout=60, shell=False)
    assert proc.returncode == 0, f"tsc --strict failed:\n{proc.stdout}\n{proc.stderr}"


def test_command_center_palette_wiring_and_zero_polling() -> None:
    cc_src = COMMAND_CENTER_TSX.read_text(encoding="utf-8")
    helpers_src = _extract_pure_palette_helpers()

    assert "setInterval" not in cc_src

    for forbidden in ("React", "document.", "window.", "fetch(", "setInterval", "setTimeout", "api.", "import "):
        assert forbidden not in helpers_src, f"Forbidden token {forbidden!r} in pure palette helpers block"

    for snippet in (
        "CommandCenterPaletteModal",
        "createCommandCenterPaletteRegistry",
        "buildCommandCenterPaletteCommands",
        "resolveCommandPaletteKeyAction",
        "dispatchCommandPaletteSelection",
        'window.addEventListener("keydown", onKeyDown, true)',
        'window.removeEventListener("keydown", onKeyDown, true)',
        'role="dialog"',
        'role="combobox"',
        'role="listbox"',
        'role="option"',
        "aria-activedescendant",
        "celestiaRuns",
        "celestiaRunOrder",
        'aria-keyshortcuts="Control+K Meta+K"',
    ):
        assert snippet in cc_src, f"Missing {snippet!r} in CommandCenterView.tsx"
