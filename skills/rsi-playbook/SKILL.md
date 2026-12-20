---
name: RSI Self-Improvement Playbook
description: Pre-flight guide for rsi_run, rsi_inspect, rsi_decide, and rsi_backlog — Minimal Root-of-Trust, parallel worktrees with disjoint file selection, warm-session self-repair, smart resource probing, and LocalMergeQueue
triggers: ["rsi", "self-improvement", "upgrade yourself", "rsi_run", "rsi_start_upgrade", "rsi_start_campaign", "rsi_backlog", "rsi_manage_backlog", "improve codebase"]
---

# Kiri's RSI (Recursive Self-Improvement) Playbook

Every RSI run executes via **AGY-Unified** (`pipeline_mode = "agy_unified"`, with `enable_native_fallback = true` so runs transparently fall back to `NativeWorktreeBuilder` if AGY is unavailable or hits quota) in an isolated secret-free sibling git worktree. A single continuous session diagnoses, plans, edits, and tests — staying warm across verification for bounded self-repair turns (`max_repair_turns = 2`) — followed by serialized `LocalMergeQueue` landing onto `main`, one batched zero-blink `launcher.py` hot-swap restart, and automatic `git push origin main` after boot health verification succeeds.

---

## 1. Pre-Flight Checklist

1. **Inspect live RSI state**: Call `rsi_inspect(action="list")` (or `self_inspect(section="rsi")`) to view active runs, recent campaigns, and `merge_queue`.
2. **Choose Single Upgrade vs Parallel Campaign**:
   - Single focused fix/feature -> `rsi_run(goal="...")` (`max_upgrades=1`, default).
   - Multi-bug audit or multi-issue wave (e.g. *"find 5 bugs in yourself and fix them in parallel"*) -> `rsi_run(goal="...", max_upgrades=5)`. `RSIScout` audits the codebase and `select_disjoint_proposals()` enforces Python-level `files_in_scope` disjointness across parallel worktrees.
   - Persistent upgrade ideas -> `rsi_backlog(action="list"|"add"|"prioritize"|"dismiss")`.
3. **Locate the true owner module(s)** before launching (`code_search`, `code_symbols`, `dev_read_file_slice`). Never guess paths.
4. **Confirm RSI is the right tool**:
   - External user repositories -> use `project_run` / `project_inspect` / `project_cancel`, NOT RSI. Projects run independently alongside RSI (`exclusive_with_rsi = false`).
   - Persona / outfit / voice toggles -> use `persona_configure`, NOT RSI.

---

## 2. Minimal Root-of-Trust

Only these boundaries are hard-blocked (both `validate_proposal_safety` and `RSIVerifier` enforce them deterministically by path — no prose regex filtering):

### A. Immutable Protected Safety Modules (`PROTECTED_SAFETY_PATHS`)
- `launcher.py` (external watchdog supervisor and automatic boot rollback)
- `core/tools/catastrophic_fuse.py` (OS/disk catastrophic mass-wipe fuse)

### B. Forbidden Secret & Git-Internal Paths
- Real `.env`, `.env.*` (templates `.env.example`, `.env.sample`, `.env.template` ARE allowed), `.git/*`
- SSH / TLS / keystore files: `*id_rsa*`, `*id_dsa*`, `*id_ecdsa*`, `*id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.kdbx`, `*.keystore`
- Any path component containing `secret`, `credential`, `oauth`, `token`, or `private_key`

### C. Diff-Verifier Checks
- Never delete an existing `tests/test_*.py` or `evals/cases/*.json` suite (adding new tests/evals is encouraged).
- Never use `shell=True` or `--dangerously-skip-permissions` outside `tests/`.
- Diff must contain at least one modified or added file.
- Refactoring and deleting dead/redundant code across `core/`, `plugins/`, `ui/`, and `web/` is explicitly allowed — there are no net-line-removal diff blockers.

---

## 3. Architecture & Runtime Guarantees

1. **Overlay `< 60.00 MB` RSS & AST Import Allowlist**:
   - Rich dashboards and settings live in the unified Workbench (`web/src/*`, `core/web_server.py`) — legacy split-brain windows have been removed.
   - Inside `ui/overlay.py`, AST verification permits ONLY Python stdlib (excluding `sqlite3`), `PySide6.QtCore`, `PySide6.QtGui`, `PySide6.QtWidgets`, and `ui.{protocol,ws_lite,quick_reply}`.
2. **Smart Stage-2 Resource Probe Gating**:
   - `RSIVerifier` runs the ~25s live `scripts/verify_v2_resources.py` probe only when changed files touch runtime/UI/sense/brain paths (`_requires_live_resource_probe`). Disjoint docs/tests/helper edits report `SKIP:scope_disjoint` to keep turnaround fast.
3. **`0.00%` Steady-State Idle CPU**:
   - Strictly event-driven (`EventBus`, OS hooks, `asyncio.Event`, one-shot timers). Zero background polling loops.
4. **Prefix-Cache Invariance**:
   - `STATIC_SYSTEM_PROMPT` in `core/brain.py` stays byte-identical across turns.
5. **High-Signal Autonomous Backlog**:
   - `AutonomousRSIDaemon` clusters repeated runtime errors (`min_error_occurrences = 3`), filters transient errors (timeouts, rate limits, 429/502/503/504, network resets), never loops failed RSI runs back into backlog, and does not launch speculative empty-backlog fishing campaigns.
   - Exact `backlog_id` tracking links scouted proposals cleanly to backlog items.

---

## 4. Parallel Execution, Live Streaming & Fast Landing

- Up to `max_concurrent_runs` (default unlimited/configured) worktrees run concurrently with **100ms lossless structured step coalescing** (`rsi.run.step`, up to 250 steps) and live `rsi.run.diff` streaming to the Workbench UI.
- **Warm-Session Self-Repair**: If `verify_fast` fails after the build turn, the orchestrator sends the verification failure right back into the same open `AgyStreamSession` / `NativeWorktreeBuilder` for up to `max_repair_turns = 2` repair turns (zero cold-start).
- **Direct Diff Inspection**: `rsi_inspect(action="diff", run_id=...)` works on live active worktrees, unmerged branches, and already-merged commits (`merge_commit_sha`) without ceremony or `DIFF_UNREVIEWED` gates.
- **Decisions**: `rsi_decide(action="merge", run_id=...)` merges verified runs (`ToolTier.SAFE_WRITE`); `rsi_decide(action="reject", run_id=..., reason=...)` cleanly removes worktree and branch.

---

## 5. Modern Architecture Map (v6–v10 Core Modules)

When scoping RSI proposals or audits, target the true owning module directly:
- **v6 Agency & Knowledge**: `core/indexer.py` (semantic RAG `@codebase`/`@docs`), `core/team.py` (multi-agent teams), `core/workflows.py` (visual DAG workflows), `core/research.py` (deep research), `core/computer_use.py` (closed-loop UIA/vision desktop agent), `core/voice.py` (voice orb).
- **v7 APEX**: `core/learning.py` (ExperienceEngine knowledge graph & playbooks), `core/tool_forge.py` (runtime Python Tool Forge), `core/snapshots.py` (CheckpointManager), `core/missions.py` (MissionEngine autonomous OS), `core/council.py` (3-seat Cognitive Council).
- **v8 SINGULARITY**: `core/recall.py` (TemporalRecallEngine), `core/miniapps.py` (AppStudioEngine), `core/planner.py` (GoalPlannerEngine), `core/router_intel.py` (RoutingTelemetryEngine), `core/remote_bridge.py` (Mobile `/mobile` PWA, Telegram, Discord).
- **v9 CELESTIA**: `core/celestia_reasoner.py` (Tree-of-Thought Best-of-N), `core/celestia_arena.py` (Red/Blue Adversarial Arena), `core/foresight.py` (Neural Foresight), `core/prompt_evolver.py` (PromptEvolverEngine).
- **v10 OUROBOROS**: `core/immune_system.py` (ImmuneSystem self-healing), `core/ouroboros.py` (OuroborosEngine 4-phase metabolism daemon), `core/governor.py` (ComputeGovernor budget/rate-limit/offline survival shield), `core/sentinel.py` (CapabilitySentinel 6-probe benchmark suite).
- **Unified Gateway & Frontend**: `core/web_server.py` (`WorkbenchContext` + REST/WS API) and `web/src/` (React/Vite/Tailwind Workbench views & components).
