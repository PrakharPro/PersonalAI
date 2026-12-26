from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMAND_CENTER_TSX = REPO_ROOT / "web" / "src" / "views" / "CommandCenterView.tsx"
MEMORY_VIEW_TSX = REPO_ROOT / "web" / "src" / "views" / "MemoryJournalView.tsx"
HELPERS_START = "// --- PURE MEMORY JUMP HELPERS START ---"
HELPERS_END = "// --- PURE MEMORY JUMP HELPERS END ---"


def _extract_pure_jump_helpers(path: Path) -> str:
    src = path.read_text(encoding="utf-8")
    start_idx = src.index(HELPERS_START)
    end_idx = src.index(HELPERS_END)
    assert start_idx < end_idx, f"Invalid helper markers in {path.name}"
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


def test_command_center_jump_payload_construction_via_node(tmp_path: Path) -> None:
    cc_mod = tmp_path / "cc_jump_helpers.ts"
    cc_mod.write_text(_extract_pure_jump_helpers(COMMAND_CENTER_TSX), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  parsePositiveMemoryId,
  extractMemoryIdFromText,
  parseJsonObject,
  extractMemoryIdFromRecord,
  buildMemoryJournalJumpFromChunk,
  buildMemoryJournalJumpFromCitation,
  buildMemoryJournalJumpFromActivity,
  buildMemoryJournalJumpUrl,
  buildMemoryJournalJumpHistoryState,
  MEMORY_JOURNAL_JUMP_STATE_KEY,
}} from {json.dumps(cc_mod.as_uri())};

// parsePositiveMemoryId edge cases
assert.equal(parsePositiveMemoryId(42), 42);
assert.equal(parsePositiveMemoryId(" 108 "), 108);
assert.equal(parsePositiveMemoryId(0), null);
assert.equal(parsePositiveMemoryId(-7), null);
assert.equal(parsePositiveMemoryId(3.14), null);
assert.equal(parsePositiveMemoryId(true), null);
assert.equal(parsePositiveMemoryId(false), null);
assert.equal(parsePositiveMemoryId("12abc"), null);
assert.equal(parsePositiveMemoryId(NaN), null);
assert.equal(parsePositiveMemoryId({{}}), null);

// extractMemoryIdFromText
assert.equal(extractMemoryIdFromText("Saved memory #42 for theme"), 42);
assert.equal(extractMemoryIdFromText("memory_id=19 updated"), 19);
assert.equal(extractMemoryIdFromText("id: 77 [facts]"), 77);
assert.equal(extractMemoryIdFromText("no id present here"), null);

// parseJsonObject & extractMemoryIdFromRecord
assert.deepEqual(parseJsonObject('{{"id": 9}}'), {{ id: 9 }});
assert.equal(parseJsonObject("[1,2,3]"), null);
assert.equal(parseJsonObject("not json"), null);
assert.equal(extractMemoryIdFromRecord({{ id: 999, target_ids: [42] }}, {{ allowBareId: false }}), 42);
assert.equal(extractMemoryIdFromRecord({{ memory: {{ id: 61 }} }}), 61);
assert.equal(extractMemoryIdFromRecord({{ memories: [{{ id: 62 }}] }}), 62);
assert.equal(extractMemoryIdFromRecord({{ id: 999 }}, {{ allowBareId: false }}), null);

// buildMemoryJournalJumpFromChunk
const memChunk = buildMemoryJournalJumpFromChunk({{
  source_type: "memory",
  memory_id: 42,
  category: "preferences",
  snippet: "User prefers dark obsidian theme",
}}, 1000);
assert.deepEqual(memChunk, {{
  entryId: 42,
  tab: "facts",
  category: "preferences",
  snippet: "User prefers dark obsidian theme",
  query: undefined,
  source: "command_center_rag_chunk",
  ts: 1000,
}});

const memLabelChunk = buildMemoryJournalJumpFromChunk({{
  source_type: "memory",
  label: "Memory #55 [facts]",
  content: "Remember WAL mode",
}}, 1001);
assert.equal(memLabelChunk?.entryId, 55);
assert.equal(memLabelChunk?.tab, "facts");

const memSnippetOnly = buildMemoryJournalJumpFromChunk({{
  source_type: "memory",
  snippet: "Obsidian dark theme preference",
}}, 1002);
assert.equal(memSnippetOnly?.entryId, null);
assert.equal(memSnippetOnly?.query, "Obsidian dark theme preference");

assert.equal(buildMemoryJournalJumpFromChunk({{
  source_type: "file",
  file_path: "core/web_server.py",
  snippet: "def api(): pass",
}}), null);

// buildMemoryJournalJumpFromCitation
const citWithReplay = buildMemoryJournalJumpFromCitation(
  {{ source_type: "memory", label: "Memory [facts]", snippet: "old snippet" }},
  {{ id: 73, category: "decisions", content: "Use SQLite WAL mode" }},
  2000
);
assert.equal(citWithReplay?.entryId, 73);
assert.equal(citWithReplay?.category, "decisions");
assert.equal(citWithReplay?.snippet, "Use SQLite WAL mode");
assert.equal(citWithReplay?.source, "command_center_citation");

const citNoReplay = buildMemoryJournalJumpFromCitation(
  {{ source_type: "memory", memory_id: 88, label: "Memory #88", snippet: "Direct cit" }},
  null,
  2001
);
assert.equal(citNoReplay?.entryId, 88);
assert.equal(buildMemoryJournalJumpFromCitation({{ source_type: "file", file_path: "a.py" }}, null), null);

// buildMemoryJournalJumpFromActivity: memory.written
const evWritten = buildMemoryJournalJumpFromActivity({{
  id: "mem:rec:55",
  category: "memory",
  topic: "memory.written",
  title: "Memory write [facts]",
  summary: "Prefers dark mode",
  details: {{ category: "facts", content: "Prefers dark mode" }},
}}, 3000);
assert.equal(evWritten?.entryId, 55);
assert.equal(evWritten?.tab, "facts");
assert.equal(evWritten?.category, "facts");

const evWrittenDetails = buildMemoryJournalJumpFromActivity({{
  id: "mem:custom",
  category: "memory",
  topic: "memory.written",
  title: "Memory write",
  summary: "Saved",
  details: {{ id: 101, content: "Saved via details.id" }},
}}, 3001);
assert.equal(evWrittenDetails?.entryId, 101);

// buildMemoryJournalJumpFromActivity: memory.activity must prefer target_ids over activity log details.id
const evActivityWithTarget = buildMemoryJournalJumpFromActivity({{
  id: "mem:act:999",
  category: "memory",
  topic: "memory.activity",
  title: "memory_add",
  summary: "Added memory",
  details: {{ id: 999, target_ids: [42], summary: "Added memory" }},
}}, 3002);
assert.equal(evActivityWithTarget?.entryId, 42);
assert.equal(evActivityWithTarget?.activityId, 999);
assert.equal(evActivityWithTarget?.tab, "facts");

const evActivityNoTarget = buildMemoryJournalJumpFromActivity({{
  id: "mem:act:999",
  category: "memory",
  topic: "memory.activity",
  title: "memory_prune",
  summary: "Pruned stale items",
  details: {{ id: 999, target_ids: [], summary: "Pruned stale items" }},
}}, 3003);
assert.equal(evActivityNoTarget?.entryId, null);
assert.equal(evActivityNoTarget?.activityId, 999);
assert.equal(evActivityNoTarget?.tab, "activity");

// buildMemoryJournalJumpFromActivity: chat.tool_trace memory tools
const evToolOut = buildMemoryJournalJumpFromActivity({{
  id: "tool:t1",
  category: "memory",
  topic: "chat.tool_trace",
  title: "Memory tool: memory_add",
  summary: "Added preference",
  details: {{
    tool_name: "memory_add",
    output_preview: JSON.stringify({{ ok: true, id: 77 }}),
  }},
}}, 3004);
assert.equal(evToolOut?.entryId, 77);
assert.equal(evToolOut?.tab, "facts");

const evToolArgs = buildMemoryJournalJumpFromActivity({{
  id: "tool:t2",
  category: "memory",
  topic: "chat.tool_trace",
  title: "Memory tool: memory_update",
  summary: "Updated entry",
  details: {{
    tool_name: "memory_update",
    args_preview: JSON.stringify({{ memory_id: 81, content: "new" }}),
  }},
}}, 3005);
assert.equal(evToolArgs?.entryId, 81);

const evToolSummary = buildMemoryJournalJumpFromActivity({{
  id: "tool:t3",
  category: "memory",
  topic: "chat.tool_trace",
  title: "Memory tool: memory_forget",
  summary: "Forgot memory #91",
  details: {{ tool_name: "memory_forget" }},
}}, 3006);
assert.equal(evToolSummary?.entryId, 91);

const evExpTool = buildMemoryJournalJumpFromActivity({{
  id: "tool:t4",
  category: "memory",
  topic: "chat.tool_trace",
  title: "Memory tool: experience_record",
  summary: "Recorded fix",
  details: {{ tool_name: "experience_record" }},
}}, 3007);
assert.equal(evExpTool?.entryId, null);
assert.equal(evExpTool?.tab, "graph");

// buildMemoryJournalJumpFromActivity: experience.*
const evExp = buildMemoryJournalJumpFromActivity({{
  id: "exp:1",
  category: "memory",
  topic: "experience.fix.recorded",
  title: "TimeoutError",
  summary: "Retry with backoff",
  details: {{ error_signature: "TimeoutError", winning_fix: "Retry with backoff" }},
}}, 3008);
assert.equal(evExp?.entryId, null);
assert.equal(evExp?.tab, "graph");
assert.equal(evExp?.query, "TimeoutError");

// buildMemoryJournalJumpFromActivity: self_rag with memory citation vs file-only
const evRagMem = buildMemoryJournalJumpFromActivity({{
  id: "rag:cite:1",
  category: "self_rag",
  topic: "self_rag.citation_ready",
  title: "Citations ready",
  summary: "Memory #64",
  details: {{
    citations: [
      {{ source_type: "file", file_path: "core/brain.py" }},
      {{ source_type: "memory", memory_id: 64, category: "facts", snippet: "Fact 64" }},
    ],
  }},
}}, 3009);
assert.equal(evRagMem?.entryId, 64);
assert.equal(evRagMem?.source, "command_center_activity_rag");

assert.equal(buildMemoryJournalJumpFromActivity({{
  id: "rag:cite:2",
  category: "self_rag",
  topic: "self_rag.citation_ready",
  title: "Citations ready",
  summary: "brain.py:1-10",
  details: {{
    citations: [{{ source_type: "file", file_path: "core/brain.py" }}],
  }},
}}), null);

// Non-memory events return null
assert.equal(buildMemoryJournalJumpFromActivity({{
  id: "steward:1",
  category: "steward",
  topic: "steward.action.handled",
  title: "Cleaned temp",
  summary: "Moved tmp",
  details: {{ id: 12 }},
}}), null);

assert.equal(buildMemoryJournalJumpFromActivity({{
  id: "tool:read1",
  category: "tool",
  topic: "chat.tool_trace",
  title: "Tool: read_file",
  summary: "Read README.md",
  details: {{ tool_name: "read_file" }},
}}), null);

// URL and history state preserve unrelated params/hash/state keys
const nextUrl = buildMemoryJournalJumpUrl(
  "http://127.0.0.1:8768/workbench?foo=bar&entry_id=1&memory_tab=graph#section",
  {{ entryId: 42, tab: "facts", source: "command_center_activity", ts: 1234 }}
);
assert.equal(nextUrl, "/workbench?foo=bar&route=memory&memory_id=42#section");

const actUrl = buildMemoryJournalJumpUrl(
  "http://127.0.0.1:8768/?thread=t1",
  {{ entryId: null, activityId: 999, tab: "activity", query: "Pruned stale", source: "command_center_activity", ts: 1235 }}
);
assert.equal(actUrl, "/?thread=t1&route=memory&activity_id=999&memory_tab=activity&memory_query=Pruned+stale");

const nextState = buildMemoryJournalJumpHistoryState(
  {{ existingKey: "keep" }},
  {{ entryId: 42, tab: "facts", source: "command_center_activity", ts: 1234 }}
);
assert.equal(nextState.existingKey, "keep");
assert.equal(nextState[MEMORY_JOURNAL_JUMP_STATE_KEY].entryId, 42);

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node(js)["ok"] is True


def test_memory_journal_jump_consumption_and_selection_via_node(tmp_path: Path) -> None:
    cc_mod = tmp_path / "cc_jump_helpers.ts"
    mj_mod = tmp_path / "mj_jump_helpers.ts"
    cc_mod.write_text(_extract_pure_jump_helpers(COMMAND_CENTER_TSX), encoding="utf-8")
    mj_mod.write_text(_extract_pure_jump_helpers(MEMORY_VIEW_TSX), encoding="utf-8")

    js = f"""
import assert from "node:assert/strict";
import {{
  buildMemoryJournalJumpUrl,
  buildMemoryJournalJumpHistoryState,
}} from {json.dumps(cc_mod.as_uri())};
import {{
  readPendingMemoryJournalJump,
  stripMemoryJournalJumpParams,
  stripMemoryJournalJumpHistoryState,
  selectJumpedMemoryEntry,
  MEMORY_JOURNAL_JUMP_STATE_KEY,
}} from {json.dumps(mj_mod.as_uri())};

// Round-trip: CommandCenter -> MemoryJournal
const payload = {{
  entryId: 42,
  tab: "facts",
  category: "preferences",
  snippet: "Prefers obsidian theme",
  source: "command_center_citation",
  ts: 5000,
}};
const builtUrl = buildMemoryJournalJumpUrl("http://127.0.0.1:8768/?thread=t9#top", payload);
const builtState = buildMemoryJournalJumpHistoryState({{ keep: 1 }}, payload);
const parsedUrl = new URL(builtUrl, "http://127.0.0.1");
const consumed = readPendingMemoryJournalJump(parsedUrl.search, builtState, null);
assert.deepEqual(consumed, {{
  entryId: 42,
  activityId: undefined,
  tab: "facts",
  query: undefined,
  category: "preferences",
  snippet: "Prefers obsidian theme",
  source: "command_center_citation",
  ts: 5000,
}});

// Direct URL query params
assert.equal(readPendingMemoryJournalJump("?memory_id=42", null, null)?.entryId, 42);
assert.equal(readPendingMemoryJournalJump("?entry_id=42", null, null)?.entryId, 42);
assert.equal(readPendingMemoryJournalJump("?memory_id=invalid", null, null), null);

// History state only
const hsOnly = readPendingMemoryJournalJump("", {{ [MEMORY_JOURNAL_JUMP_STATE_KEY]: {{ entryId: 17, tab: "facts", source: "s", ts: 10 }} }}, null);
assert.equal(hsOnly?.entryId, 17);

// sessionStorage fallback & malformed JSON
const ssOnly = readPendingMemoryJournalJump("", null, JSON.stringify({{ entryId: 23, tab: "facts", source: "s", ts: 11 }}));
assert.equal(ssOnly?.entryId, 23);
assert.equal(readPendingMemoryJournalJump("", null, "{{not-json"), null);

// Strip helpers preserve unrelated params/hash/state
assert.equal(
  stripMemoryJournalJumpParams("http://127.0.0.1:8768/?route=memory&memory_id=42&entry_id=42&activity_id=9&memory_tab=activity&memory_query=q&keep=1#h"),
  "/?route=memory&keep=1#h"
);
assert.deepEqual(
  stripMemoryJournalJumpHistoryState({{ keep: "yes", [MEMORY_JOURNAL_JUMP_STATE_KEY]: payload }}),
  {{ keep: "yes" }}
);
assert.equal(
  stripMemoryJournalJumpHistoryState({{ [MEMORY_JOURNAL_JUMP_STATE_KEY]: payload }}),
  null
);

// selectJumpedMemoryEntry
const memories = [
  {{ id: 10, category: "facts", content: "Use TypeScript strict mode" }},
  {{ id: 42, category: "preferences", content: "Always use obsidian dark theme" }},
];

const exact = selectJumpedMemoryEntry(memories, payload);
assert.equal(exact.matched?.id, 42);
assert.equal(exact.fallbackMemory, null);
assert.equal(exact.shouldResetFilters, true);
assert.equal(exact.scrollKey, "memory:42");

const missing = selectJumpedMemoryEntry(memories, {{
  entryId: 404,
  tab: "facts",
  category: "decisions",
  snippet: "Archived decision",
  source: "test",
  ts: 6000,
}});
assert.equal(missing.matched, null);
assert.deepEqual(missing.fallbackMemory, {{
  id: 404,
  category: "decisions",
  content: "Archived decision",
}});
assert.equal(missing.shouldResetFilters, true);
assert.equal(missing.scrollKey, null);

const byQuery = selectJumpedMemoryEntry(memories, {{
  entryId: null,
  tab: "facts",
  query: "obsidian",
  source: "test",
  ts: 6001,
}});
assert.equal(byQuery.matched?.id, 42);
assert.equal(byQuery.shouldResetFilters, true);
assert.equal(byQuery.scrollKey, "memory:42");

const actSel = selectJumpedMemoryEntry(memories, {{
  entryId: null,
  activityId: 999,
  tab: "activity",
  source: "test",
  ts: 6002,
}});
assert.equal(actSel.matched, null);
assert.equal(actSel.shouldResetFilters, false);
assert.equal(actSel.scrollKey, "activity:999");

const graphSel = selectJumpedMemoryEntry(memories, {{
  entryId: null,
  tab: "graph",
  query: "TimeoutError",
  source: "test",
  ts: 6003,
}});
assert.equal(graphSel.matched, null);
assert.equal(graphSel.scrollKey, null);

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node(js)["ok"] is True


def test_pure_ts_helpers_pass_strict_tsc(tmp_path: Path) -> None:
    cc_mod = tmp_path / "cc_jump_helpers.ts"
    mj_mod = tmp_path / "mj_jump_helpers.ts"
    cc_mod.write_text(_extract_pure_jump_helpers(COMMAND_CENTER_TSX), encoding="utf-8")
    mj_mod.write_text(_extract_pure_jump_helpers(MEMORY_VIEW_TSX), encoding="utf-8")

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
                str(cc_mod),
                str(mj_mod),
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
                str(cc_mod),
                str(mj_mod),
            ]
        )
        proc = subprocess.run(cmd, cwd=str(tmp_path), capture_output=True, text=True, timeout=60, shell=False)
        assert proc.returncode == 0, f"tsc --strict failed:\n{proc.stdout}\n{proc.stderr}"

    if (REPO_ROOT / "web" / "node_modules").is_dir():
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


def test_wiring_shared_constants_and_zero_polling() -> None:
    cc_src = COMMAND_CENTER_TSX.read_text(encoding="utf-8")
    mj_src = MEMORY_VIEW_TSX.read_text(encoding="utf-8")

    assert "setInterval" not in cc_src
    assert "setInterval" not in mj_src

    for const_name in (
        "MEMORY_JOURNAL_JUMP_EVENT",
        "MEMORY_JOURNAL_JUMP_STORAGE_KEY",
        "MEMORY_JOURNAL_JUMP_STATE_KEY",
    ):
        pat = rf'export const {const_name} = "([^"]+)";'
        cc_match = re.search(pat, cc_src)
        mj_match = re.search(pat, mj_src)
        assert cc_match and mj_match, f"Missing {const_name} in one of the views"
        assert cc_match.group(1) == mj_match.group(1), f"Mismatched {const_name} values"

    for snippet in (
        "Open in Memory Journal",
        "CustomEvent",
        "window.dispatchEvent",
        "window.history.replaceState",
        "jumpToMemoryJournal",
        "buildMemoryJournalJumpFromActivity",
        "buildMemoryJournalJumpFromChunk",
        "buildMemoryJournalJumpFromCitation",
        'setNav("memory")',
    ):
        assert snippet in cc_src, f"Missing {snippet!r} in CommandCenterView.tsx"

    for snippet in (
        "window.addEventListener(MEMORY_JOURNAL_JUMP_EVENT",
        "window.removeEventListener(MEMORY_JOURNAL_JUMP_EVENT",
        "readPendingMemoryJournalJump",
        "selectJumpedMemoryEntry",
        'scrollIntoView({ behavior: "smooth", block: "center" })',
        "data-memory-entry-id",
        "openReplay(",
        "// --- PURE REPLAY HELPERS START ---",
        "// --- PURE REPLAY HELPERS END ---",
    ):
        assert snippet in mj_src, f"Missing {snippet!r} in MemoryJournalView.tsx"
