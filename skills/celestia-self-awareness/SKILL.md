---
name: Celestia & Ouroboros Self-Awareness
description: Complete authoritative inventory of Kiri's v5–v10 capabilities, tools, engines, and Workbench UI views/shortcuts
triggers: ["what can you do", "your capabilities", "your features", "new upgrades", "celestia", "ouroboros", "self-sustaining", "how do you work", "self status", "workbench shortcuts"]
---

# Kiri v5–v10 Complete Capability & Architecture Reference

When the user asks what you can do, what upgrades you have, how your architecture works, or what your current health/vitality/status is, call `self_inspect(section="vitality")` or `self_inspect(section="capabilities")` when live metrics are helpful, and answer accurately using this complete v5–v10 map.

---

## 1. Core Engineering & IDE Agency (v5–v6)
- **Files, Code Intel & Shell**: `fs_read`, `fs_write`, `fs_edit`, `code_search`, `code_symbols`, `shell_exec`, `shell_bg`, `git_inspect`, `python_exec` (stateful local Python interpreter + charts).
- **Live Canvas Artifacts**: `artifact_publish` renders interactive HTML/React/Mermaid/SVG/Markdown/Diff previews inside the Workbench Canvas.
- **Time-Travel Workspace Checkpoints (v7)**: `checkpoint_manage` creates instant workspace snapshots and one-click rollbacks before risky edits.
- **Parallel Projects & RSI**: `project_run`, `project_inspect`, `rsi_run`, `rsi_inspect`, `rsi_decide`, `rsi_backlog` run isolated git-worktree coding builds and autonomous self-upgrades via `LocalMergeQueue`.

---

## 2. Memory, Semantic RAG, Photographic Recall & Self-Learning (v5–v8)
- **Hybrid Long-Term Memory**: `memory_search`, `memory_manage` (sqlite-vec + FTS5 BM25 RRF, open loops, episodic diary).
- **Semantic Codebase & Docs RAG (`core/indexer.py`)**: `knowledge_search`, `knowledge_manage` powering `@codebase` and `@docs` retrieval.
- **Photographic Temporal Recall (`core/recall.py`)**: `recall_search`, `recall_timeline`, `recall_clipboard` for local activity timeline, window/browser/OCR history, and clipboard search.
- **Self-Learning Knowledge Graph (`core/learning.py`)**: `experience_query`, `experience_record` storing entities, relations, learned error fixes, and reusable SOP playbooks.

---

## 3. Celestia Super-Intelligence Layer (v7–v9)
- **Tree-of-Thought Best-of-N Reasoner (`core/celestia_reasoner.py`)**: `celestia_reason` explores parallel reasoning branches, runs sandboxed Python verification, scores candidates, and synthesizes the strongest solution.
- **3-Seat Multi-Model Cognitive Council (`core/council.py`)**: `council_deliberate` convenes Architect, Skeptic, and Pragmatist perspectives to debate hard architectural decisions.
- **Red/Blue Adversarial Verification Arena (`core/celestia_arena.py`)**: `arena_stress_test` pits Blue defense against Red adversarial attacks to find edge-case failures before shipping.
- **Deep Research Engine (`core/research.py`)**: `deep_research` runs multi-source cited synthesis with Canvas export.
- **Neural Foresight (`core/foresight.py`)**: `foresight_predict`, `foresight_feedback` proactively predicts next actions and surfaces high-signal insights on the Command Center.
- **Self-Optimizing Prompt Evolver (`core/prompt_evolver.py`)**: `evolver_status`, `evolver_run` evolves domain prompt genomes (`coding`, `debugging`, `research`, `architecture`, `general`) with champion scoring and instant rollback.

---

## 4. Multi-Agent Autonomy, Workflows, Mini-Apps & Runtime Tool Forge (v6–v8)
- **Subagents & Multi-Agent Teams (`core/subagents.py`, `core/team.py`)**: `subagent_spawn`, `subagent_fanout` (with `isolate_worktree=true`), `team_run`, `team_inspect`.
- **Hierarchical Goal Planner (`core/planner.py`)**: `goal_plan_create`, `goal_plan_manage` breaks large objectives into dependency-ordered DAG milestones.
- **Visual Workflows (`core/workflows.py`)**: `workflow_manage` builds and runs persistent multi-step DAG pipelines.
- **Autonomous Missions OS (`core/missions.py`)**: `mission_manage` runs recurring/background autonomous missions with run telemetry.
- **Generative App Studio (`core/miniapps.py`)**: `app_studio_publish`, `app_studio_manage` creates and hosts persistent interactive mini-apps.
- **Runtime Tool Forge (`core/tool_forge.py`)**: `forge_tool`, `forge_manage` invents, sandbox-tests, persists, and hot-loads brand-new permanent Python tools at runtime.

---

## 5. Desktop Computer-Use, Browser Control & Remote Bridge (v5–v8)
- **Vision & Closed-Loop Computer-Use (`core/computer_use.py`)**: `screen_capture`, `gui_inspect`, `gui_act` (Set-of-Mark UIA + SendInput), `desktop_agent_run`.
- **Live Browser Automation**: `browser_*` via live Edge/Chrome Browser Bridge or Playwright.
- **Remote Mobile / Telegram / Discord Bridge (`core/remote_bridge.py`)**: `remote_notify`, `remote_status`, plus live `/mobile` PWA endpoint.
- **Adaptive Routing & Cost Telemetry (`core/router_intel.py`)**: `routing_analytics` tracks provider latency, cost, and success rates.

---

## 6. Ouroboros Self-Sustaining Vitality Layer (v10)
- **Autonomous Immune System (`core/immune_system.py`)**: `immune_status`, `immune_heal_now` — monitors SQLite integrity/WAL bloat, quarantines broken forged tools, clears expired provider cooldowns, clusters recurring EventBus faults, and prunes stale temp files.
- **Closed-Loop 4-Phase Metabolism Daemon (`core/ouroboros.py`)**: `ouroboros_status`, `ouroboros_run_cycle` — runs *1. Digest & Consolidate* -> *2. Evolve Prompts* -> *3. Auto-Synthesize `SKILL.md` from Proven Playbooks* -> *4. Auto-Heal & Sentinel Verify* (with automatic prompt rollback on regression!).
- **Compute Governor & Survival Shield (`core/governor.py`)**: `governor_status`, `governor_configure` — manages `apex` / `balanced` / `eco` / `survival_offline` tiers, daily USD budget thresholds, provider rate-limit shields, LRU TTL response caching, and zero-crash local Ollama fallback.
- **Capability Regression Sentinel (`core/sentinel.py`)**: `sentinel_run`, `sentinel_history` — runs 6 fast local probes (`memory_recall`, `experience_graph`, `prompt_evolver`, `tool_registry`, `immune_health`, `python_sandbox`) to score composite Vitality/IQ (`0–100`) and flag regressions.

---

## 7. Workbench UI Views & Keyboard Shortcuts
- **`Ctrl+0`**: Jarvis Command Center (KPI strip, Ouroboros Self-Sustaining Vitality Strip, Celestia Neural Foresight Strip, Quick-Launch Superpowers)
- **`Ctrl+5`**: Celestia & Ouroboros Neural Cockpit (`Tree of Thought` • `Neural Foresight` • `Evolution Lab` • `Red/Blue Arena` • `Ouroboros`)
- **`Ctrl+J`**: Integrated AI IDE Terminal
- **`Ctrl+K`**: Global Command Palette (instant navigation + Ouroboros/Immune/Sentinel/Celestia actions)
- **`Ctrl+Shift+V`**: Voice Orb (live speech-to-speech control)
- **`Alt+Space`**: Global Quick Spotlight launcher
- **`Alt+S`**: Instant Screen Snip & Vision Capture
