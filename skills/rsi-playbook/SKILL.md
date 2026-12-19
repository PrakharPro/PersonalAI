---
name: RSI Self-Improvement Playbook
description: Mandatory pre-flight guide before calling rsi_start_upgrade — immutable vs editable paths, 5 verification gates, goal phrasing, and when to decline RSI
triggers: [rsi, self-improvement, upgrade yourself, rsi_start_upgrade, improve codebase]
---

# Kiri's RSI (Safe Self-Improvement) Pre-Flight Playbook

Read and follow this playbook **before** calling `rsi_start_upgrade`. Every RSI run executes in an isolated sibling git worktree via DeepSeek proposal analysis, `agy` planning + implementation, and an independent Python verifier (`safety diff` + `pytest` + offline `evals` + resource harness). Checking feasibility up front prevents wasted runs and predictable guardrail rejections.

---

## 1. Mandatory 4-Step Pre-Flight Checklist

1. **Check live RSI state**: Call `self_inspect(section="rsi")` (or `rsi_list_runs`) to confirm `enabled=true`, `is_busy=false`, Privacy Mode is off (RSI requires DeepSeek; Ollama is forbidden), and check `protected_safety_paths` and active caps/cooldowns.
2. **Locate the true owner module(s)**: If you are not 100% certain which file owns the bug or feature, inspect the codebase first with read-only `dev_search_code` / `dev_read_file_slice`. Never guess file paths.
3. **Check immutability BEFORE launching**: Compare every file that would need edits against the **Immutable & Forbidden Paths** below.
   - If the fix genuinely requires editing an immutable path, **do NOT call `rsi_start_upgrade`** and **do NOT propose monkey-patching or wrapping protected classes (`ToolRegistry`, `RSIDeployer`, `RSIOrchestrator`, `MemoryStore`) from an unrelated file**.
   - Instead, tell the user clearly which protected file owns the change, explain that it is immutable under RSI for safety, and offer a manual developer edit plan or a valid alternative inside an editable owner module (if one genuinely exists).
4. **Confirm RSI is the right tool**:
   - External user repositories under `[projects.roots]` -> use `project_*` tools, NOT RSI.
   - Persona / outfit / voice toggles -> use `persona_configure`, NOT RSI.
   - Config-only edits in `plugins.toml` -> discuss or edit directly when appropriate, rather than spinning up a full RSI worktree.
   - Focused 1-5 file code improvements inside Kiri's own editable codebase -> **ideal for `rsi_start_upgrade`**.

---

## 2. Immutable & Forbidden Paths (WILL ALWAYS FAIL IN RSI)

Both `RSIAnalyzer` (proposal & plan review) and `RSIVerifier` (independent git diff inspection) hard-block these paths. Any RSI run targeting them will fail.

### A. Immutable Protected Safety Modules (`PROTECTED_SAFETY_PATHS`)
- **RSI Engine**:
  - `core/rsi/config.py`
  - `core/rsi/analyzer.py`
  - `core/rsi/agy_session.py`
  - `core/rsi/verifier.py`
  - `core/rsi/deployer.py`
  - `core/rsi/orchestrator.py`
  - `core/tools/rsi_tools.py`
- **Security, Tool Registry & Approval Gates**:
  - `core/tools/approval.py`
  - `core/tools/approval_cards.py`
  - `core/tools/workspace.py`
  - `core/tools/registry.py`
- **Projects Framework**:
  - `core/projects/*.py`
  - `core/tools/project_tools.py`
- **Core Memory Store & Provenance Ledger**:
  - `core/memory.py`
- **Offline Evaluation & Resource Harnesses**:
  - `evals/run_evals.py`
  - `evals/cases/*.json`
  - `scripts/verify_phase1_resources.py`
  - `scripts/verify_v2_resources.py`

### B. Forbidden Secret & Git-Internal Paths
Never target or create files matching any of these patterns:
- `.env`, `.env.*`, `.git/*`
- SSH / TLS / keystore files: `*id_rsa*`, `*id_dsa*`, `*id_ecdsa*`, `*id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.kdbx`, `*.keystore`
- Any path component containing `secret`, `credential`, `oauth`, `token`, or `private_key`.

### C. Diff-Verifier Hard Bans
Even in editable modules, `RSIVerifier` will hard-fail a worktree if the diff:
- Deletes any existing `tests/test_*.py` test suite.
- Net-removes security guardrail symbols across `core/` or `plugins/` (`ProvenanceError`, `WorkspaceSecurityError`, `_HARD_PROTECTED_CATEGORIES`, `ToolTier.APPROVAL_REQUIRED`, `PendingApproval`, `untrusted_blocked_categories`, `external_untrusted`).
- Never use `shell=True` or `--dangerously-skip-permissions` outside `tests/`.
- Produces zero modified/added files.

---

## 3. Editable Owner Modules Map (WHAT WORKS GREAT IN RSI)

Target the real owner module cleanly (1-5 files + focused unit tests):

- **Brain, Grounding, Fallbacks & Dialogue**: `core/brain.py`, `core/grounding.py`, `core/dialogue.py`, `core/self_model.py`, `core/offpeak.py`
- **State, Gate, Episodic Memory & Bus**: `core/state.py`, `core/gate.py`, `core/episodic.py`, `core/bus.py`, `core/loader.py`
- **Worker, Scheduler, Automations, Skills, Subagents, Voice & Workbench**: `core/worker.py`, `core/scheduler.py`, `core/automations.py`, `core/skills.py`, `core/subagents.py`, `core/voice.py`, `core/web_server.py`
- **Editable Tool Modules**: `core/tools/builtins.py`, `core/tools/dev_tools.py`, `core/tools/dev_runner.py`, `core/tools/pc_awareness.py`, `core/tools/fs_tools.py`, `core/tools/shell_tools.py`, `core/tools/os_tools.py`, `core/tools/gui_tools.py`, `core/tools/web_tools.py`, `core/tools/admin_tools.py`, `core/tools/doc_media_tools.py`, `core/tools/self_guard.py`, `core/tools/mcp_client.py`
- **Plugins**: `plugins/rules/*.py`, `plugins/senses/*.py`, `plugins/reactions/*.py`
- **Detached Rich UI & Protocol**: `ui/chat_window.py`, `ui/memory_viewer.py`, `ui/quick_reply.py`, `ui/protocol.py`, `ui/ws_lite.py`
- **Tests**: `tests/test_*.py` (add new test files or extend existing ones; never delete existing suites)
- **Overlay (`ui/overlay.py`) — Restricted**: Blocked for `self_diagnosis` (`goal=null`). Allowed for `user_request` ONLY when essential and strictly obeying Gate 1 below.

---

## 4. The 5 Hard Non-Regression Gates

Every RSI plan and diff must satisfy all 5 gates:

1. **Gate 1 — Overlay `< 60.00 MB` RSS & AST Import Whitelist**:
   - Avoid editing `ui/overlay.py` unless truly required; rich dashboards and viewers belong in `ui/chat_window.py` or `ui/memory_viewer.py`.
   - Inside `ui/overlay.py`, AST verification permits **ONLY**: Python stdlib (excluding `sqlite3`), `PySide6.QtCore`, `PySide6.QtGui`, `PySide6.QtWidgets`, and `ui.{protocol,ws_lite,quick_reply}`. Any import of `core.*`, `plugins.*`, `sqlite3`, `httpx`, `PySide6.QtQuick`, `PySide6.QtWebEngine*`, or third-party packages hard-fails verification.
2. **Gate 2 — `0.00%` Steady-State Idle CPU (`< 1.0%` ceiling)**:
   - Strictly event-driven (`EventBus`, OS hooks, `asyncio.Event`, one-shot timers). Zero background polling loops or tight periodic timers.
3. **Gate 3 — Prefix-Cache Invariance**:
   - `STATIC_SYSTEM_PROMPT` in `core/brain.py` must remain byte-identical across turns. Per-turn dynamic context belongs strictly in the dynamic user message assembled in `build_messages()`.
4. **Gate 4 — Security, Provenance & Secret-Free Worktrees**:
   - Preserve `external_untrusted` / `session_tainted` boundaries, `APPROVAL_REQUIRED` gates, workspace jail rules, and secret scrubbing.
   - Sibling worktrees have `.env*` and secret files scrubbed automatically; unit tests must mock HTTP via `httpx.MockTransport` and mock env keys via `monkeypatch.setenv(...)`.
5. **Gate 5 — Scope Discipline & Deterministic Unit Tests**:
   - Keep scope tight (**1-5 files + focused unit tests**).
   - Inject deterministic clocks (`clock=lambda: ...`, `wall_clock=...`, `now_utc_provider=...`) in unit tests so tests never flake across late-night target shifts (after 22:00) or calendar date rollovers.

---

## 5. Crafting Good vs Doomed `rsi_start_upgrade` Goals

### Good Goals (High Success Rate)
- `"In core/grounding.py, synthesize recent episodic diary highlights and user preferences into a bounded [GROUNDING CONTEXT] block while dropping external_untrusted entries, and add deterministic unit tests in tests/test_grounding.py."`
- `"In core/brain.py, catch empty completions and malformed JSON bubbles on interactive turns and return a non-empty, secret-scrubbed local heuristic fallback, with httpx.MockTransport unit tests in tests/test_brain.py."`
- `"In plugins/rules/auto_focus.py, add a unit-tested grace-period edge case fix without adding polling loops."`

### Doomed Goals (Do NOT Launch RSI)
- `"Fix the safety regex in core/rsi/analyzer.py"` -> **Immutable (`core/rsi/*`)**. Decline RSI and inform the user this requires a manual developer edit.
- `"Add a new SQLite table in core/memory.py"` -> **Immutable (`core/memory.py`)**. Decline RSI and explain why.
- `"Add an httpx dashboard widget directly inside ui/overlay.py"` -> **Violates Gate 1** (`httpx` forbidden in `ui/overlay.py`). Redirect to `ui/chat_window.py` or `ui/memory_viewer.py`.
- Requests that compromise Gate 4 security boundaries or human merge gates -> **Violates Gate 4**. Never launch.
- `"Rewrite the whole app architecture across 15 files"` -> **Violates Gate 5**. Break into focused 1-5 file upgrades.

---

## 6. Post-Start Lifecycle & Merge Rules

- `rsi_start_upgrade` runs asynchronously (`diagnosing` -> `planning` -> `building` -> `verifying` -> `ready_to_merge` or auto-`merged` when `land_user_requests_on_target_branch=true`).
- Only one RSI run executes at a time (`exclusive_with_rsi` also coordinates with `project_*` runs).
- Never guess or fabricate run progress—always verify via `rsi_list_runs` or `rsi_inspect_run(run_id)`.
- When a run stops at `ready_to_merge` (human-gated), call `rsi_read_diff(run_id)` first (`DIFF_UNREVIEWED` precondition) before `rsi_merge_run(run_id)`.
- After a merge triggers a hot-swap restart via `launcher.py`, the upgraded backend has a configurable startup verification window (`verify_timeout_s`, default `45.0`s) before automatic rollback triggers.
