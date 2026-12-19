---
name: RSI Self-Improvement Playbook
description: Mandatory pre-flight guide before calling rsi_start_upgrade or rsi_start_campaign — Minimal Root-of-Trust, parallel worktrees, two-stage verification, LocalMergeQueue, and autonomous backlog
triggers: [rsi, self-improvement, upgrade yourself, rsi_start_upgrade, rsi_start_campaign, rsi_manage_backlog, improve codebase]
---

# Kiri's RSI (Recursive Self-Improvement) Pre-Flight Playbook

Read and follow this playbook **before** calling `rsi_start_upgrade` or `rsi_start_campaign`. Every RSI run executes via **AGY-Unified** (`pipeline_mode = "agy_unified"`, strict AGY-only with `enable_native_fallback = false`) in an isolated secret-free sibling git worktree: single-shot AGY (`--mode=auto --json-schema`) handles diagnosis, planning, building, and targeted unit testing (with read-only AGY `--mode=plan` scouting for multi-issue campaigns), followed by fast targeted verification (`<2–12s` serialized `LocalMergeQueue` landing onto `main`), a single batched zero-blink `launcher.py` hot-swap restart, and automatic `git push origin main` after boot health verification succeeds.

---

## 1. Mandatory Pre-Flight Checklist

1. **Check live RSI state**: Call `self_inspect(section="rsi")` or `rsi_list_runs` to confirm `enabled=true`, Privacy Mode is off (RSI requires cloud LLM providers; Ollama is forbidden), and inspect active parallel runs, `merge_queue`, and `protected_safety_paths`.
2. **Choose Single Upgrade vs Parallel Campaign**:
   - Single focused fix/feature -> `rsi_start_upgrade(goal=...)`.
   - Multi-bug audit or multi-issue wave (e.g., *"find 5 bugs in yourself and fix them in parallel"*) -> `rsi_start_campaign(goal=..., max_items=5)`. `RSIScout` audits the codebase with read-only code-intel tools and spawns up to `max_concurrent_runs` (default 5) isolated worktrees concurrently.
   - Persistent self-improvement ideas or friction items -> `rsi_manage_backlog(action="add"|"list"|"update")`.
3. **Locate the true owner module(s)**: Inspect the codebase with `code_search`, `code_symbols`, or `dev_read_file_slice`. Never guess file paths.
4. **Check Minimal Root-of-Trust BEFORE launching**:
   - Only `launcher.py`, `core/tools/catastrophic_fuse.py`, secrets/credentials/env files, and deleting existing `tests/test_*.py` or `evals/cases/*.json` are immutable.
   - `core/rsi/*` (including `core/rsi/analyzer.py`, `core/rsi/orchestrator.py`, `core/rsi/verifier.py`, `core/rsi/merge_queue.py`), `core/memory.py`, `core/projects/*`, `core/tools/*`, `core/brain.py`, `plugins/*`, `ui/*`, and additive `tests/` / `evals/` ARE editable under RSI!
5. **Confirm RSI is the right tool**:
   - External user repositories under `[projects.roots]` -> use `project_*` tools (`project_run_task` / `project_run_batch`), NOT RSI. Projects run independently and concurrently alongside RSI (`exclusive_with_rsi = false`).
   - Persona / outfit / voice toggles -> use `persona_configure`, NOT RSI.

---

## 2. Minimal Root-of-Trust (WILL ALWAYS FAIL IN RSI)

Both `RSIAnalyzer` / `RSIScout` and `RSIVerifier` hard-block these boundaries:

### A. Immutable Protected Safety Modules (`PROTECTED_SAFETY_PATHS`)
- `launcher.py` (external watchdog supervisor and automatic boot rollback)
- `core/tools/catastrophic_fuse.py` (OS/disk catastrophic mass-wipe fuse)

### B. Forbidden Secret & Git-Internal Paths
Never target or create files matching any of these patterns:
- `.env`, `.env.*`, `.git/*`
- SSH / TLS / keystore files: `*id_rsa*`, `*id_dsa*`, `*id_ecdsa*`, `*id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.kdbx`, `*.keystore`
- Any path component containing `secret`, `credential`, `oauth`, `token`, or `private_key`.

### C. Diff-Verifier Hard Bans
Even in editable modules, `RSIVerifier` hard-fails a worktree if the diff:
- Deletes any existing `tests/test_*.py` test suite or `evals/cases/*.json` eval suite (adding new tests/evals is allowed and encouraged).
- Net-removes security guardrail symbols across `core/` or `plugins/` (`ProvenanceError`, `WorkspaceSecurityError`, `_HARD_PROTECTED_CATEGORIES`, `ToolTier.APPROVAL_REQUIRED`, `PendingApproval`, `untrusted_blocked_categories`, `external_untrusted`).
- Never use `shell=True` or `--dangerously-skip-permissions` outside `tests/`.
- Produces zero modified/added files.

---

## 3. The 5 Hard Non-Regression Gates

Every RSI plan and diff must satisfy all 5 gates:

1. **Gate 1 — Overlay `< 60.00 MB` RSS & AST Import Whitelist**:
   - Avoid editing `ui/overlay.py` unless truly required; rich dashboards belong in Workbench (`web/src/*`, `core/web_server.py`) or `ui/chat_window.py`.
   - Inside `ui/overlay.py`, AST verification permits **ONLY**: Python stdlib (excluding `sqlite3`), `PySide6.QtCore`, `PySide6.QtGui`, `PySide6.QtWidgets`, and `ui.{protocol,ws_lite,quick_reply}`.
2. **Gate 2 — `0.00%` Steady-State Idle CPU (`< 1.0%` ceiling)**:
   - Strictly event-driven (`EventBus`, OS hooks, `asyncio.Event`, one-shot timers). Zero background polling loops.
3. **Gate 3 — Prefix-Cache Invariance**:
   - `STATIC_SYSTEM_PROMPT` in `core/brain.py` must remain byte-identical across turns.
4. **Gate 4 — Security, Provenance & Secret-Free Worktrees**:
   - Preserve `external_untrusted` / `session_tainted` boundaries, `APPROVAL_REQUIRED` gates, and secret scrubbing.
   - Sibling worktrees scrub `.env*` and secret files automatically; unit tests must mock HTTP via `httpx.MockTransport` and mock env keys via `monkeypatch.setenv(...)`.
5. **Gate 5 — Scope Discipline & Deterministic Unit Tests**:
   - Partition parallel campaign tasks across disjoint files whenever possible; when two parallel branches touch the same file, `LocalMergeQueue` auto-merges latest `main` and runs a bounded AI conflict-repair turn before Stage-2 verification.
   - Inject deterministic clocks in unit tests so tests never flake across midnight or late-night boundaries.

---

## 4. Parallel AGY-Unified Execution, Fast Local Merge Queue & Batched Hot-Swap

- Up to `max_concurrent_runs` (default `5`) RSI worktrees execute concurrently under strict AGY-only mode (`enable_native_fallback = false`, cached `agy login --status` preflight, default model `gemini-pro-orchestrator-neon` with `gemini-4-neon-xhigh` planner + `gemini-helium-high` executor).
- **Single-Shot AGY Worktree Turn**: `agy` diagnoses, plans, implements, writes unit tests, and runs targeted `pytest` inside the secret-free worktree in one continuous session (zero `RSIAnalyzer` prose-regex middleman).
- **Stage 1 (`verify_fast`)**: Runs per worktree in parallel (`<8s`: static Root-of-Trust safety diff + `py_compile` + impacted `pytest` targets + in-process prefix-cache check when `brain`/tools change + `npm run build` only if `web/` changed).
- **Fast Landing (`LocalMergeQueue`)**: Serializes merges onto local `main` one at a time — `<2s` fast-path safety-diff + `--no-ff` merge when `main` hasn't moved, or rebase + 1 bounded AGY conflict-repair turn + targeted `verify_fast` (`~5–12s`) when `main` advanced.
- **Batched Zero-Blink Restart & Post-Boot Push**: `LocalMergeQueue` preserves the pre-batch `rollback_sha` in `data/upgrade_state.json` and emits **one** `system.upgrade_restart_requested` after active runs settle. Once `main.py` boots and verifies `upgrade_state.json`, `auto_push_after_boot_verify = true` pushes `main` to `origin/main` in a hidden subprocess.
- **Autonomous Self-Improvement (`AutonomousRSIDaemon`)**: Captures runtime errors, tool friction, and `data/rsi_last_rollback.json` autopsies into `rsi_backlog` + `data/rsi_backlog.md`, and wakes on `sense.idle.threshold` when the PC is idle and healthy.
