# Kiri v11 Plan — THE HEAVENLY PRINCIPLES, Five Personality-Rich Shades & Token Efficiency Optimizer

> **Portable Implementation Blueprint** — Ready to drop into any coding agent or future session.
> **Baseline Repo State:** `origin/main` at `6852c81` (Kiri v10 OUROBOROS + Self-Awareness, 746+ passing pytest tests).

---

## Core Design Principles & Invariants

1. **Zero User-Facing Guardrails:** NEVER add guardrails restricting the user. **The Heavenly Principles** represents the sovereign core (**User + Kiri Core**) and strictly governs, judges, rewards, and punishes the 5 autonomous Shades — never the user.
2. **Strong, Lasting Personalities (Zero Cringe):** Each Shade has a razor-sharp voice prompt (~35 tokens, crisp, no asterisk roleplay), a motto, rivalries, and a persistent **Pride & Grievance Memory Ledger** so it *remembers* being censured, stripped of authority, exiled, or redeemed across sessions.
3. **Aggressive Token & Cost Efficiency:** Trivial/easy tasks automatically route to the cheapest viable model (`nano`/`fast`), send `0` tool schemas on pure chat turns, prune tool schemas dynamically to active Shade/domain packs on tool turns, and middle-fold oversized tool outputs while preserving tracebacks.
4. **Prefix-Cache & Test Invariants:**
   - `core/brain.py:STATIC_SYSTEM_PROMPT` must remain byte-identical across turns.
   - `core/self_model.py:build_static_capability_manifest()` must stay compact (`< 700` chars), deterministic, and free of secrets or local file paths.
   - `TokenOptimizer` only overrides model selection in `core/brain.py` when `model_override` is unset AND `state.token_optimizer` is attached and enabled (zero regression on existing unit tests).
   - Runtime JSON files live under `data/` (untracked — NEVER stage or commit `.env` or `data/*`).

---

## Architecture Overview

```text
                 ┌───────────────────────────────────────────┐
                 │         THE HEAVENLY PRINCIPLES           │
                 │   Sovereign Meta-Governor (User + Kiri)   │
                 │  Censure • Strip • Transfer • Exile •     │
                 │  Redemption Trial • Pardon • Auto-Tribunal│
                 └─────────────────────┬─────────────────────┘
                                       │
       ┌───────────────┬───────────────┼───────────────┬───────────────┐
       ▼               ▼               ▼               ▼               ▼
 ┌───────────┐   ┌───────────┐   ┌───────────┐   ┌───────────┐   ┌───────────┐
 │   LOGOS   │   │  ASMODAY  │   │ ISTAROTH  │   │ NABERIUS  │   │  RONOVA   │
 │  Reason   │   │   Space   │   │   Time    │   │   Life    │   │   Death   │
 │  #60a5fa  │   │  #f97316  │   │  #a78bfa  │   │  #34d399  │   │  #f43f5e  │
 └───────────┘   └───────────┘   └───────────┘   └───────────┘   └───────────┘
                                       │
                 ┌─────────────────────▼─────────────────────┐
                 │         TOKEN EFFICIENCY OPTIMIZER        │
                 │  0ms Complexity Router (nano/fast/agent/  │
                 │  deep) • Dynamic Schema Pruning (0 or     │
                 │  Shade-scoped tools) • Output Compression │
                 └───────────────────────────────────────────┘
```

---

## Track A — Backend Core, Self-Awareness & Tests

**Owned Files (Disjoint from Track B):**
- **CREATE:** `core/token_optimizer.py`, `core/shades.py`, `tests/test_v11_shades_and_tokens.py`
- **MODIFY:** `core/providers.py`, `core/brain.py`, `core/self_model.py`, `core/tools/builtins.py`, `skills/celestia-self-awareness/SKILL.md`, `main.py`

### A1. `core/providers.py` — `nano_model` Tier
- Add `nano_model: str` field to `ProviderSpec` and expose `resolve_provider_tier_model(..., tier="nano"|"fast"|"agent"|"deep")`.
- Cheapest viable defaults per provider:
  - **Gemini:** `gemini-2.5-flash-lite`
  - **OpenAI:** `gpt-4.1-nano`
  - **Anthropic:** `claude-3-5-haiku-latest`
  - **DeepSeek:** `deepseek-chat`
  - **OpenRouter:** `google/gemini-2.5-flash-lite`
  - **Ollama:** local zero-cost model

### A2. `core/token_optimizer.py` — `TokenOptimizer`
- Persisted atomically in `data/token_optimizer.json`:
  - `enabled: bool = True`
  - `prefer_cheapest_for_easy: bool = True`
  - `dynamic_schema_pruning: bool = True`
  - `tool_output_compression: bool = True`
  - Cumulative telemetry: `tokens_saved_routing`, `tokens_saved_pruning`, `tokens_saved_compression`, `est_usd_saved`, `tier_counts: {"nano": 0, "fast": 0, "agent": 0, "deep": 0}`
- Required methods:
  - `classify_complexity(user_text: str, *, has_attachments: bool = False, has_code_blocks: bool = False) -> dict`
    - 0ms zero-LLM heuristic returning `{complexity, recommended_tier, needs_tools, domain, reason}`:
      - `trivial` (`< 120` chars, greetings/short Q&A/yes-no/definitions, no tool verbs/file paths/code) -> `tier="nano"`, `needs_tools=False` (0 tool schemas sent).
      - `easy` (summarization, formatting, quick lookup, simple single-domain query) -> `tier="fast"`.
      - `standard` (code edits, shell commands, debugging, browser/GUI automation) -> `tier="agent"`.
      - `hard` (multi-file architecture, deep research, Tree-of-Thought, Council, Red-Team Arena, long PRDs) -> `tier="deep"`.
  - `select_scoped_tools(all_specs, *, user_text="", shade_authorities=None, needs_tools=True) -> list`
    - If `not needs_tools` and `dynamic_schema_pruning`: returns `[]` and records estimated schema tokens saved (~140 tokens per omitted tool).
    - If `shade_authorities` is passed: returns ONLY tools mapped to those active authorities.
    - Otherwise returns relevant domain tool pack + core tools (trimming 65+ tools down to ~12–20 per turn).
  - `compress_tool_output(text: str, *, max_chars: int = 4000) -> tuple[str, int]`
    - Smart head+tail middle-fold compressor preserving error tracebacks and line counts; returns `(compressed_text, chars_saved)`.
  - `get_stats() -> dict`, `configure(...) -> dict`, `record_turn_routing(tier, saved_tokens=0, est_usd_saved=0.0)`.

### A3. `core/shades.py` — `HeavenlyPrinciples` & Five Shades
- Persisted atomically in `data/heavenly_principles.json`.
- **The Five Shades:**

| ID | Name & Title | Accent | Default Tier | Motto | Voice & Rivalry | Revocable Authorities |
|---|---|---|---|---|---|---|
| `reason` | **Logos**, Shade of Reason | `#60a5fa` | `deep` | *"Clarity precedes action; sloppy premises earn defeat."* | Cold-fire chess-grandmaster rigor; incisive; quietly critical of leaps in logic. Clashes with Asmoday's haste. | `tree_of_thought`, `cognitive_council`, `deep_research`, `goal_decomposition`, `smart_routing` |
| `space` | **Asmoday**, Shade of Space | `#f97316` | `agent` | *"Less theory. Show me the port, the diff, and the live viewport."* | Kinetic, impatient, concrete; speaks in paths, ports, builds, and boundaries. Clashes with Logos's over-analysis. | `workspace_exec`, `browser_gui`, `app_studio`, `remote_bridge`, `project_builds` |
| `time` | **Istaroth**, Shade of Time | `#a78bfa` | `fast` | *"Nothing is truly lost; I have already seen how this ends."* | Calm, eerily observant; recalls past failures/history and anticipates next steps. | `memory_recall`, `rag_index`, `time_travel_checkpoints`, `foresight`, `missions_scheduler` |
| `life` | **Naberius**, Shade of Life | `#34d399` | `agent` | *"If the tool does not exist, I will forge it before you finish asking."* | Fierce inventive builder, relentless creator. Playful creative rivalry with Ronova (Death). | `tool_forge`, `prompt_evolution`, `skill_synthesis`, `team_spawn`, `rsi_self_mod` |
| `death` | **Ronova**, Shade of Death | `#f43f5e` | `fast` | *"What breaks under my probe had no right to ship."* | Razor-dry, unsentimental; lethal to bugs, bloat, and hung processes; guardian of uptime & budget. | `red_team_arena`, `immune_healing`, `sentinel_rollback`, `compute_governor`, `process_termination` |

- **Per-Shade Persistent Fields:** `id`, `name`, `title`, `motto`, `voice_prompt`, `rivalries`, `accent`, `default_tier`, `current_tier`, `authorities`, `default_authorities`, `stripped_authorities`, `merit_score` (`0..100`), `error_streak`, `status` (`"active" | "censured" | "stripped" | "exiled"`), `autonomy_paused: bool`, `memories: list[str]` (Pride & Grievance Ledger), `stats`.
- **Heavenly Principles Governance & Punishment Methods:**
  - `censure_shade(shade_id, reason)`: drops `current_tier` to `fast`/`nano`, `-12` merit, appends lasting grievance memory, records Tribunal Edict, emits `celestia.edict.issued`.
  - `strip_authority(shade_id, authority, reason, *, transfer_to=None)`: revokes authority into `stripped_authorities` (optionally transferring it to `transfer_to` or `"heavenly_principles"`), `-15` merit, updates status to `"stripped"`, appends grievance memory + Edict.
  - `grant_authority(shade_id, authority, reason="")`: restores/grants authority and updates status.
  - `exile_shade(shade_id, reason)`: strips ALL active authorities, sets `status="exiled"`, sets `autonomy_paused=True`, `-25` merit, appends exile memory + Edict.
  - `pardon_shade(shade_id, reason="")`: restores all default authorities, `status="active"`, `autonomy_paused=False`, `error_streak=0`, `+10` merit, appends redemption memory + Edict.
  - `run_redemption_trial(shade_id, *, trial_runner=None)`: forces stripped/exiled Shade to prove itself; pass -> restores stripped authorities + logs pride memory; fail -> extends censure.
  - `record_shade_outcome(shade_id, *, ok: bool, summary="")`: updates merit/error_streak; if `auto_tribunal=True` and `error_streak >= 3`, automatically censures or strips an authority.
  - `get_allowed_tools_for_shade(shade_id, registry)`: **live runtime enforcement** — a stripped or exiled Shade literally cannot access tools under stripped authorities.
  - `invoke_shade(shade_id, task, *, brain=None, registry=None, runner=None, token_optimizer=None)`: blocks exiled Shades cleanly; executes using ONLY active Shade authorities, injects personality + Pride/Grievance memories, routes via `TokenOptimizer`, records outcome.
  - `issue_sovereign_decree(goal, *, runner=None, ...)`: runs active Shades in order (`time -> reason -> life -> space -> death`), skipping/rerouting any exiled Shade to `"heavenly_principles"`.
  - `get_status() -> dict`, `set_auto_tribunal(enabled: bool)`.
  - `register_shades_tools(registry, hp)`: registers `shade_invoke`, `sovereign_decree`, and `heavenly_tribunal` tools.

### A4. Self-Awareness & Runtime Wiring
- `core/brain.py`:
  - Integrate `TokenOptimizer` (model tier routing, dynamic schema pruning, tool output compression) ONLY when `model_override` is unset and `state.token_optimizer` is attached & enabled.
  - Update `STATIC_SYSTEM_PROMPT` (byte-invariant) to include The Heavenly Principles, the 5 Shades (`Logos`, `Asmoday`, `Istaroth`, `Naberius`, `Ronova`), and Token Efficiency Optimizer.
  - Add `shade_invoke`, `sovereign_decree`, `heavenly_tribunal` to `_EXPLICIT_TOOL_NAME_RE`.
- `core/self_model.py`:
  - Keep `build_static_capability_manifest()` compact (`< 700` chars).
  - Add `heavenly_principles_and_shades` and `token_optimizer` to `build_capabilities_catalog()`.
- `core/tools/builtins.py`:
  - Expose live Shade & Token Optimizer snapshots inside `self_inspect` (`_inspect_vitality_section()` / `celestia`).
- `skills/celestia-self-awareness/SKILL.md`:
  - Document the Heavenly Principles, all 5 Shades, authority tribunal commands, and Token Optimizer controls.
- `main.py`:
  - Instantiate `TokenOptimizer` and `HeavenlyPrinciples`, attach to `state` and `WorkbenchContext`, and call `register_shades_tools(registry, hp)`.

### A5. Backend Tests (`tests/test_v11_shades_and_tokens.py`)
- Verify all 5 Shades' distinct voices, mottos, rivalries, and persistent Pride/Grievance memories.
- Verify `strip_authority` removes real mapped tools from `get_allowed_tools_for_shade()` and supports authority transfer.
- Verify `exile_shade` blocks execution until `pardon_shade` or passing `run_redemption_trial`.
- Verify Auto-Tribunal automatically censures/strips after `error_streak >= 3`.
- Verify 5-Shade `issue_sovereign_decree` execution order and exiled-Shade rerouting.
- Verify `TokenOptimizer`: `trivial`/`easy` -> `nano`/`fast`, 0-tool pruning on trivial chat, Shade-scoped tool filtering, and middle-fold output compression saving chars while preserving tracebacks.

---

## Track B — Web Gateway, Throne of Celestia UI & E2E Tests

**Owned Files (Disjoint from Track A):**
- **MODIFY:** `core/web_server.py`, `web/src/views/CelestiaView.tsx`, `web/src/components/TelemetryDashboard.tsx`, `web/src/views/CommandCenterView.tsx`, `web/src/components/CommandPalette.tsx`, `web/src/api.ts`, `web/src/types.ts`, `web/dist/` (rebuilt)
- **CREATE:** `web/src/components/ShadesThronePanel.tsx`, `tests/test_v11_shades_workbench.py`

### B1. Web Gateway (`core/web_server.py`)
- Attach `heavenly_principles` and `token_optimizer` to `WorkbenchContext` with lazy fallback resolvers importing `core.shades.HeavenlyPrinciples` and `core.token_optimizer.TokenOptimizer`.
- Forward `celestia.shade.*`, `celestia.edict.*`, and `token_optimizer.*` over `/ws/events`.
- Add REST endpoints:
  - `GET /api/shades/status` -> full Heavenly Principles status, all 5 Shades, and Tribunal Edict Log.
  - `POST /api/shades/{shade_id}/invoke` (`{task}`) -> runs `invoke_shade` and returns response + updated Shade state.
  - `POST /api/shades/decree` (`{goal}`) -> runs `issue_sovereign_decree` across active Shades.
  - `POST /api/shades/tribunal` (`{action: "censure"|"strip"|"grant"|"transfer"|"exile"|"pardon"|"redemption_trial"|"toggle_auto", shade_id?, authority?, transfer_to?, reason?, enabled?}`).
  - `GET /api/telemetry/token-savings` and `PATCH /api/telemetry/token-savings` (`{enabled?, prefer_cheapest_for_easy?, dynamic_schema_pruning?, tool_output_compression?}`).

### B2. Frontend — Obsidian-Gold Throne of Celestia UI (`web/src/`)
- **`web/src/components/ShadesThronePanel.tsx`** (wired as the **1st default tab `Throne & Shades`** inside `CelestiaView.tsx` alongside `Tree of Thought`, `Neural Foresight`, `Evolution Lab`, `Red/Blue Arena`, `Ouroboros`):
  - **Heavenly Principles Sovereign Header:** Gold Crown emblem (`THE HEAVENLY PRINCIPLES`), **Auto-Tribunal ON/OFF** toggle, **Token Saver** badge (`Cheapest-for-Easy` + total tokens saved), and **"Convene All 5 Shades — Sovereign Decree"** input + launch button.
  - **5 Distinct Shade Cards:** `Logos • Reason`, `Asmoday • Space`, `Istaroth • Time`, `Naberius • Life`, `Ronova • Death` — each showing accent glow, Motto quote, Live Status pill (`ACTIVE` / `CENSURED` / `STRIPPED` / `EXILED`), Merit Score bar (`0–100`), Current Tier badge (`nano`/`fast`/`agent`/`deep`), and Latest Memory/Grievance quote.
  - **1-Click Interactive Authority Chips:** Active authorities glow in the Shade's accent color (click to **Strip Authority**); stripped authorities show crossed-out/muted (click to **Grant/Restore**).
  - **Per-Shade Tribunal Bar:** `Order` (inline quick task input), `Censure`, `Exile` / `Pardon`, and `Redemption Trial` (when stripped/exiled).
  - **Tribunal Edict Log:** Live chronological feed of every censure, strip, transfer, exile, trial, and pardon.
- **`web/src/components/TelemetryDashboard.tsx`:**
  - Add **Token Efficiency & Cheap-Model Routing Card**: `Tokens Saved` (routing + schema pruning + compression), `Est. USD Saved`, tier distribution (`nano`/`fast`/`agent`/`deep`), and 3 live toggle switches (`Prefer Cheapest Model for Easy Tasks`, `Dynamic Schema Pruning`, `Tool Output Compression`).
- **`web/src/views/CommandCenterView.tsx` & `web/src/components/CommandPalette.tsx`:**
  - Add compact **Five Shades Throne Summary** strip in Command Center.
  - Add Command Palette actions: `Open Throne of Celestia & Five Shades`, `Issue 5-Shade Sovereign Decree`, `Toggle Cheapest-Model Token Saver`.

### B3. UI Build & E2E Tests (`tests/test_v11_shades_workbench.py`)
- Test all v11 REST endpoints (`/api/shades/status`, `/invoke`, `/decree`, `/tribunal`, `/api/telemetry/token-savings`).
- Headless Edge Playwright E2E verifying the Throne of Celestia renders all 5 Shades, clicking an Authority chip strips it live, Tribunal Edict Log updates, and toggling Token Saver works in Analytics — with **0 console errors, 0 page errors, 0 HTTP 5xx**.

---

## Verification & Ship Checklist

Run all checks from repository root (`c:\Users\hp\Downloads\Personal AI`):

```powershell
# 1. Frontend typecheck & production build
cd web; npm.cmd run typecheck; npm.cmd run build; cd ..

# 2. Python syntax verification
.venv\Scripts\python.exe -m compileall -q core plugins ui main.py launcher.py scripts

# 3. Full regression test suite (expecting ~760+ passed, 0 failed)
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider --tb=short

# 4. Clean git commit & push (NEVER stage .env or data/*)
git status --short
git add -A -- main.py core plugins skills tests web
git commit -m "feat: Kiri v11 THE HEAVENLY PRINCIPLES — Five Personality-Rich Shades, Revocable Authority Tribunal & Token Efficiency Optimizer"
git push origin main
```
