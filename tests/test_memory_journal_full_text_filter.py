from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MEMORY_VIEW_TSX = REPO_ROOT / "web" / "src" / "views" / "MemoryJournalView.tsx"
HELPERS_START = "// --- PURE FULL-TEXT FILTER HELPERS START ---"
HELPERS_END = "// --- PURE FULL-TEXT FILTER HELPERS END ---"


def _extract_pure_filter_helpers_ts() -> str:
    src = MEMORY_VIEW_TSX.read_text(encoding="utf-8")
    start_idx = src.index(HELPERS_START)
    end_idx = src.index(HELPERS_END)
    assert start_idx < end_idx, "Invalid helper markers in MemoryJournalView.tsx"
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


def test_full_text_search_filters_entries_by_title_preview_and_metadata(tmp_path: Path) -> None:
    mod_path = tmp_path / "filter_helpers.ts"
    mod_path.write_text(_extract_pure_filter_helpers_ts(), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  parseSearchTerms,
  getEntrySearchableFields,
  matchesFullTextQuery,
  filterJournalEntries,
}} from {json.dumps(mod_path.as_uri())};

// parseSearchTerms edge cases
assert.deepEqual(parseSearchTerms(""), []);
assert.deepEqual(parseSearchTerms("   \\t  "), []);
assert.deepEqual(parseSearchTerms("WAL mode"), ["wal", "mode"]);
assert.deepEqual(parseSearchTerms('"WAL mode" sqlite WAL'), ["wal mode", "sqlite", "wal"]);
assert.deepEqual(parseSearchTerms('"unclosed phrase here'), ["unclosed", "phrase", "here"]);
assert.deepEqual(parseSearchTerms("C++ foo.bar C++"), ["c++", "foo.bar"]);

const entries = [
  {{
    id: 1,
    title: "SQLite Concurrency",
    preview: "Enable WAL mode for readers and writers",
    category: "decisions",
    created_at: "2026-12-20T10:00:00Z",
    entity_tags: ["database", "sqlite"],
  }},
  {{
    id: 2,
    topic: "Obsidian Theme",
    context_summary: "Keep high-contrast dark mode defaults",
    category: "preferences",
    created_at: "2026-12-22T09:00:00Z",
  }},
  {{
    id: 3,
    diary_date: "2026-12-24",
    entry_text: "Reviewed C++ bindings and foo.bar integration tests",
    highlights: ["performance tuning"],
  }},
  {{
    id: 4,
    action_type: "memory_forget",
    summary: "Pruned stale temp note from November",
    created_at: "2026-12-25T08:00:00Z",
  }},
];

// Searchable fields include scalar and list metadata
const fields1 = getEntrySearchableFields(entries[0]);
assert.ok(fields1.includes("SQLite Concurrency"));
assert.ok(fields1.includes("database"));

// Empty query returns all entries
assert.equal(filterJournalEntries(entries, {{ query: "" }}).length, 4);
assert.equal(filterJournalEntries(entries, {{ query: "   " }}).length, 4);

// Match by title
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "obsidian" }}).map((e) => e.id),
  [2]
);
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "memory_forget" }}).map((e) => e.id),
  [4]
);

// Match by preview / body
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "wal mode" }}).map((e) => e.id),
  [1]
);
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "dark mode" }}).map((e) => e.id),
  [2]
);

// Multi-term AND spanning title + preview
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "sqlite writers" }}).map((e) => e.id),
  [1]
);
assert.equal(matchesFullTextQuery(entries[0], "sqlite obsidian"), false);

// Metadata tags & highlights
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "database" }}).map((e) => e.id),
  [1]
);
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "performance tuning" }}).map((e) => e.id),
  [3]
);

// Quoted phrase enforces contiguity
assert.deepEqual(
  filterJournalEntries(entries, {{ query: '"wal mode"' }}).map((e) => e.id),
  [1]
);
assert.deepEqual(
  filterJournalEntries(entries, {{ query: '"mode wal"' }}).map((e) => e.id),
  []
);

// Regex metacharacters matched literally
assert.deepEqual(
  filterJournalEntries(entries, {{ query: "C++ foo.bar" }}).map((e) => e.id),
  [3]
);

// Non-matching query returns empty list
assert.deepEqual(filterJournalEntries(entries, {{ query: "nonexistent-token-xyz" }}), []);

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node(js)["ok"] is True


def test_date_range_picker_excludes_out_of_range_entries(tmp_path: Path) -> None:
    mod_path = tmp_path / "filter_helpers.ts"
    mod_path.write_text(_extract_pure_filter_helpers_ts(), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  normalizeDateInput,
  extractEntryDateKey,
  normalizeDateRange,
  isDateInRange,
  filterEntriesByDateRange,
  filterJournalEntries,
  hasActiveJournalFilters,
}} from {json.dumps(mod_path.as_uri())};

// Calendar validation
assert.equal(normalizeDateInput("2026-12-25"), "2026-12-25");
assert.equal(normalizeDateInput("2024-02-29"), "2024-02-29");
assert.equal(normalizeDateInput("2026-02-29"), "");
assert.equal(normalizeDateInput("2026-02-30"), "");
assert.equal(normalizeDateInput("not-a-date"), "");
assert.equal(normalizeDateInput(""), "");

// Timestamp extraction across formats & priority
const secTs = Date.UTC(2026, 11, 15, 14, 0, 0) / 1000;
const msTs = Date.UTC(2026, 11, 20, 9, 30, 0);
assert.equal(extractEntryDateKey(secTs), "2026-12-15");
assert.equal(extractEntryDateKey(msTs), "2026-12-20");
assert.equal(extractEntryDateKey(String(secTs)), "2026-12-15");
assert.equal(extractEntryDateKey("2026-12-25T23:59:59Z"), "2026-12-25");
assert.equal(extractEntryDateKey(0), "");
assert.equal(extractEntryDateKey(-100), "");
assert.equal(
  extractEntryDateKey({{ diary_date: "2026-12-21", created_at: "2026-12-01T00:00:00Z" }}),
  "2026-12-21"
);
assert.equal(
  extractEntryDateKey({{ day_key: "2026-12-22", iso_ts: "2026-12-05T00:00:00Z" }}),
  "2026-12-22"
);
assert.equal(extractEntryDateKey({{ content: "undated" }}), "");

// Date range normalization & inversion detection
assert.deepEqual(normalizeDateRange("2026-12-10", "2026-12-20"), {{
  startDate: "2026-12-10",
  endDate: "2026-12-20",
  inverted: false,
}});
assert.deepEqual(normalizeDateRange("2026-12-25", "2026-12-10"), {{
  startDate: "2026-12-25",
  endDate: "2026-12-10",
  inverted: true,
}});

const entries = [
  {{ id: 1, content: "Alpha wal note", created_at: "2026-12-10T10:00:00Z" }},
  {{ id: 2, content: "Beta wal note", created_at: secTs }}, // 2026-12-15
  {{ id: 3, content: "Gamma theme note", created_at: msTs }}, // 2026-12-20
  {{ id: 4, content: "Delta wal note", diary_date: "2026-12-25" }},
  {{ id: 5, content: "Undated wal note" }},
];

// Empty range returns all entries including undated
assert.equal(filterEntriesByDateRange(entries, "", "").length, 5);
assert.equal(isDateInRange("", "", ""), true);

// Closed inclusive range excludes before/after and undated entries
assert.deepEqual(
  filterEntriesByDateRange(entries, "2026-12-15", "2026-12-20").map((e) => e.id),
  [2, 3]
);
assert.equal(isDateInRange("2026-12-15", "2026-12-15", "2026-12-15"), true);
assert.equal(isDateInRange("2026-12-14", "2026-12-15", "2026-12-15"), false);
assert.equal(isDateInRange("2026-12-16", "2026-12-15", "2026-12-15"), false);

// Open-ended ranges
assert.deepEqual(
  filterEntriesByDateRange(entries, "2026-12-20", "").map((e) => e.id),
  [3, 4]
);
assert.deepEqual(
  filterEntriesByDateRange(entries, "", "2026-12-15").map((e) => e.id),
  [1, 2]
);

// Inverted range returns empty
assert.deepEqual(filterEntriesByDateRange(entries, "2026-12-25", "2026-12-10"), []);

// Combined full-text query + date range intersection
assert.deepEqual(
  filterJournalEntries(entries, {{
    query: "wal",
    startDate: "2026-12-12",
    endDate: "2026-12-22",
  }}).map((e) => e.id),
  [2]
);

// hasActiveJournalFilters
assert.equal(hasActiveJournalFilters({{}}), false);
assert.equal(hasActiveJournalFilters({{ categoryFilter: "all", dateFilter: "all" }}), false);
assert.equal(hasActiveJournalFilters({{ query: "wal" }}), true);
assert.equal(hasActiveJournalFilters({{ startDate: "2026-12-15" }}), true);
assert.equal(hasActiveJournalFilters({{ endDate: "2026-12-20" }}), true);
assert.equal(hasActiveJournalFilters({{ startDate: "invalid" }}), false);
assert.equal(hasActiveJournalFilters({{ categoryFilter: "decisions" }}), true);
assert.equal(hasActiveJournalFilters({{ dateFilter: "7d" }}), true);

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node(js)["ok"] is True


def test_match_highlighting_segments_and_markup_rendering(tmp_path: Path) -> None:
    mod_path = tmp_path / "filter_helpers.ts"
    mod_path.write_text(_extract_pure_filter_helpers_ts(), encoding="utf-8")

    react_ssr_available = False
    try:
        react_ssr_available = (REPO_ROOT / "web" / "node_modules" / "react-dom" / "server.js").is_file()
    except OSError:
        react_ssr_available = False

    ssr_check = ""
    if react_ssr_available:
        ssr_check = f"""
import React from {json.dumps((REPO_ROOT / "web" / "node_modules" / "react" / "index.js").as_uri())};
import ReactDOMServer from {json.dumps((REPO_ROOT / "web" / "node_modules" / "react-dom" / "server.node.js").as_uri())};
const renderHighlighted = (text, query) => {{
  const segs = splitHighlightSegments(text, query);
  const children = segs.map((seg, i) =>
    seg.matched
      ? React.createElement("mark", {{ key: i, "data-highlight-match": "true" }}, seg.text)
      : React.createElement("span", {{ key: i }}, seg.text)
  );
  return ReactDOMServer.renderToStaticMarkup(React.createElement(React.Fragment, null, children));
}};
const html = renderHighlighted("Use <SQLite> WAL mode for SQLite", "sqlite wal");
assert.equal(
  html,
  '<span>Use &lt;</span><mark data-highlight-match="true">SQLite</mark><span>&gt; </span><mark data-highlight-match="true">WAL</mark><span> mode for </span><mark data-highlight-match="true">SQLite</mark>'
);
"""

    js = f"""
import assert from "node:assert/strict";
import {{ splitHighlightSegments }} from {json.dumps(mod_path.as_uri())};

// Empty inputs
assert.deepEqual(splitHighlightSegments("", "wal"), []);
assert.deepEqual(splitHighlightSegments("Hello world", ""), [{{ text: "Hello world", matched: false }}]);
assert.deepEqual(splitHighlightSegments("Hello world", "   "), [{{ text: "Hello world", matched: false }}]);

// Single & multiple occurrences preserving original case
const s1 = splitHighlightSegments("Use SQLite WAL mode with sqlite backups", "sqlite wal");
assert.deepEqual(s1, [
  {{ text: "Use ", matched: false }},
  {{ text: "SQLite", matched: true }},
  {{ text: " ", matched: false }},
  {{ text: "WAL", matched: true }},
  {{ text: " mode with ", matched: false }},
  {{ text: "sqlite", matched: true }},
  {{ text: " backups", matched: false }},
]);

// Longest-first avoids partial split on overlapping terms
const s2 = splitHighlightSegments("Enable wal-mode now", "wal wal-mode");
assert.deepEqual(s2, [
  {{ text: "Enable ", matched: false }},
  {{ text: "wal-mode", matched: true }},
  {{ text: " now", matched: false }},
]);

// Quoted phrase highlighting
const s3 = splitHighlightSegments("Switch to dark mode quickly", '"dark mode"');
assert.deepEqual(s3, [
  {{ text: "Switch to ", matched: false }},
  {{ text: "dark mode", matched: true }},
  {{ text: " quickly", matched: false }},
]);

// Regex metacharacters escaped safely
const s4 = splitHighlightSegments("Cost $100 for C++ [facts] foo.bar", "C++ [facts] $100 foo.bar");
assert.deepEqual(
  s4.filter((seg) => seg.matched).map((seg) => seg.text),
  ["$100", "C++", "[facts]", "foo.bar"]
);

// No match preserves full string as unmatched segment
assert.deepEqual(splitHighlightSegments("No match here", "xyz"), [
  {{ text: "No match here", matched: false }},
]);

// Reconstruction invariant for every case
for (const [text, q] of [
  ["Use SQLite WAL mode", "sqlite wal"],
  ["Enable wal-mode now", "wal wal-mode"],
  ["Cost $100 for C++ [facts] foo.bar", "C++ [facts] $100 foo.bar"],
  ["No match here", "xyz"],
  ["Switch to dark mode quickly", '"dark mode"'],
]) {{
  assert.equal(
    splitHighlightSegments(text, q).map((seg) => seg.text).join(""),
    text
  );
}}

{ssr_check}

console.log(JSON.stringify({{ ok: true, ssr: {str(react_ssr_available).lower()} }}));
"""
    assert _run_node(js)["ok"] is True


def test_pure_filter_helpers_and_web_typecheck(tmp_path: Path) -> None:
    mod_path = tmp_path / "filter_helpers.ts"
    mod_path.write_text(_extract_pure_filter_helpers_ts(), encoding="utf-8")

    tsc_bin = shutil.which("tsc")
    if tsc_bin:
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

    if (REPO_ROOT / "web" / "node_modules").is_dir():
        npm_cmd = (
            ["cmd.exe", "/c", "npm.cmd", "run", "typecheck"]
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


def test_memory_journal_full_text_filter_wiring_and_zero_polling() -> None:
    src = MEMORY_VIEW_TSX.read_text(encoding="utf-8")
    assert "setInterval" not in src
    for snippet in (
        "// --- PURE REPLAY HELPERS START ---",
        "// --- PURE REPLAY HELPERS END ---",
        "// --- PURE MEMORY JUMP HELPERS START ---",
        "// --- PURE MEMORY JUMP HELPERS END ---",
        "// --- PURE FULL-TEXT FILTER HELPERS START ---",
        "// --- PURE FULL-TEXT FILTER HELPERS END ---",
        "function HighlightedText",
        "<mark",
        'data-highlight-match="true"',
        'data-memory-search-input="true"',
        'aria-label="Date range picker"',
        'type="date"',
        'data-date-range-start="true"',
        'data-date-range-end="true"',
        "filterJournalEntries",
        "splitHighlightSegments",
        "normalizeDateRange",
        "hasActiveJournalFilters",
        "Clear range",
        "Reset filters",
        "aria-label=\"Timeline date filter\"",
        "openReplay(",
    ):
        assert snippet in src, f"Missing expected wiring {snippet!r} in MemoryJournalView.tsx"
    assert re.search(r"onClick=\{\(\) => \{\s*if \(!isEditing\) void openReplay\(m\);\s*\}\}", src)
