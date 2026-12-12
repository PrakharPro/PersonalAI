# Sentient Home (Kiri) v2 — Master Architectural Blueprint & `/teamwork` Execution Roadmap

> **Campaign Status:** Read-Only Research & Architecture Synthesis Complete  
> **Synthesizer & Auditor:** `@verifier`  
> **Source Domain Specs Audited & Verified:**
> - [01_SOUL_AND_IDENTITY.md](file:///c:/Users/hp/Downloads/Personal%20AI/docs/v2_sentient_home/01_SOUL_AND_IDENTITY.md) (`@soul_identity_architect`)
> - [02_LIVING_AVATAR_AND_UI.md](file:///c:/Users/hp/Downloads/Personal%20AI/docs/v2_sentient_home/02_LIVING_AVATAR_AND_UI.md) (`@living_avatar_architect`)
> - [03_SENSORY_AND_HOME.md](file:///c:/Users/hp/Downloads/Personal%20AI/docs/v2_sentient_home/03_SENSORY_AND_HOME.md) (`@sensory_home_architect`)
> - [04_AGENCY_AND_SAFETY.md](file:///c:/Users/hp/Downloads/Personal%20AI/docs/v2_sentient_home/04_AGENCY_AND_SAFETY.md) (`@agency_safety_auditor`)

---

## 1. Executive Synthesis & Verification Verdict

All four domain specifications were audited line-by-line against the live repository, `plugins.toml`, `ui/assets/`, `evals/`, `tests/`, and a strictly read-only inspection of `data/memory.db` (`sqlite3.connect("file:data/memory.db?mode=ro", uri=True)`). Every cited file path, line range, SQLite schema, and empirical measurement was confirmed accurate.

### Core Ground-Truth Findings Confirmed Across Domains
1. **SQLite Schema & Job Findings (`data/memory.db`):**
   - The jobs table is `background_jobs` (not `worker_jobs`). `schema_version = '2'` (`memory_meta`), with 16 `memories` rows, 2 `focus_sessions`, 62 `chat_turns`, 96 `chat_messages`, 68 `assistant_activity_log` rows, 2 `background_jobs`, and 1 `rsi_runs` row.
   - **Job #1 (`{` bug):** `_build_job_prompt()` (`core/worker.py:77-107`) requested JSON `"bubble"`, and hitting `tool_calls=8 == max_tool_calls_per_job` forced `step_tools=None` -> `response_format={"type":"json_object"}` (`core/brain.py:1735, 2348`) under `chat_max_tokens=2048` + `tutor_reasoning_effort="high"`. Output truncated at 3,982 chars mid-string; `parse_brain_response()` (`core/brain.py:870`) returned the broken raw JSON string as `bubble`, and `_execute_claimed_job()` (`core/worker.py:331`) stored line 1 (`"{"`) in `result_summary`.
   - **Job #2 (MCP research brief):** Completed cleanly (`result_summary` 89 chars, `result_markdown` 6,430 chars) because `tool_calls=1 < 8` skipped `response_format={"type":"json_object"}`. Recommended `@playwright/mcp` with isolated Chromium and zero `--user-data-dir` so `extension/` (`browser_bridge` on `127.0.0.1:8766`) is never conflicted or poisoned.
   - **Tool-Tier Mislabelling:** 9 mutating tools (`memory_add`, `memory_forget`, `memory_supersede`, `memory_restore`, `contract_manage`, `queue_job`, `cancel_job`, `rsi_start_upgrade`, `rsi_reject_run`) currently register with `tier=ToolTier.READ_ONLY` despite `mutating=True`, causing `assistant_activity_log` rows `#59`/`#62` and `self_inspect` to label mutations as `READ_ONLY`.
2. **Prefix-Cache & Soul Boundary:** `STATIC_SYSTEM_PROMPT` + boot-frozen `[RUNTIME CAPABILITIES]` (`core/self_model.py:113-206`, `core/brain.py:1164-1172`) guarantees 100% KV prefix-cache hit stability (`evals/cases/05_prefix_cache_stability.json`). All v2 per-turn context (`inner_life`, `open_loops`, `recent_diary`, `familiarity` perks, `auto_grounded`) belongs strictly in `messages[-1]` `[DYNAMIC CONTEXT]`.
3. **Security & `external_untrusted` Taint Gaps:** Auditing uncovered concrete v1 taint/secret leaks that M0/M1 must close before adding Browser MCP or bounded curiosity: `win32_window.py` missing `provenance="external_untrusted"` + newline injection in `brain.py:1488`; `study_copilot.py` downgrading quiz turns to `system_observed`; `memories` accepting `external_untrusted` in `session_logs`/`running_jokes` + unfiltered retrieval; `AgyStreamSession`/`dev_run_check`/`mcp_client` inheriting `DEEPSEEK_API_KEY`; `workspace.py:248` `is_symlink()` missing Windows NTFS junctions (`FILE_ATTRIBUTE_REPARSE_POINT`); `HybridBrain.respond()` emergency Ollama returning `actions`/`memory_candidate`; and `verifier.py` protecting only 3 files from deletion rather than full safety-module immutability.

---

## 2. Resolved Cross-Domain Architectural Decisions

The following reconciles every overlap and minor divergence across `01`–`04` into single authoritative v2 contracts.

### 2.1 Avatar Rendering & Idle CPU: **Option A (Portrait-First `QPainter` 2.5D Puppet + Optional `assets/kiri/manifest.json` Fallback)**
- **Decision:** Adopt **Option A** (portrait-first `QPainter` enhancement of Kiri's existing `ui/assets/{pose}.png` character PNGs + optional `assets/kiri/<pose>/{base,eyes_*,mouth_*}.png` & `props/*.png` loaded via `assets/kiri/manifest.json` fallback + adaptive `30 / 10 / 0 FPS` scheduler). Reject Option B (`QQuickView`/QML/mesh) and strictly forbid geometric "programmer-art debug shapes".
- **Visual Craft Invariant:** Code alone cannot conjure anime art out of thin air. Out of the box, M3 animates Kiri's existing character PNGs cleanly (sub-pixel breathing transform, natural blink swap, cached ambient lighting multiply/tint, soft `QRadialGradient` ground contact shadow, smooth Win32 perching/peeking/dodge physics, tasteful drawn props/indicators) and upgrades per-pose only when real multi-layer art is supplied under `assets/kiri/manifest.json`.
- **Empirical Justification:** On Windows `.venv\Scripts\python.exe`, current `AvatarOverlay.show()` uses **`53.71 MB` RSS** (`6.29 MB` headroom under `60.00 MB`). Option A adds only `~1.28 MiB` total graphics buffers (**`~54.8 MB` projected RSS**). An *empty* translucent `156x156` `QQuickView.show()` immediately jumps to **`85.15 MB` RSS** (`95–130 MB` projected with atlas/mesh), breaking `< 60.00 MB`.
- **Cross-Spec Resolution (Idle `0-FPS` vs. Music Cadence):**
  - `03_SENSORY_AND_HOME.md` proposed `cadence_bpm = 100` while music plays. To guarantee `< 1.0%` idle CPU and `delta_paint_count == 0` during idle benchmarks:
    - **Tier 3 (`30 FPS`, `33 ms`):** Drag/drop ballistics, bounce/squash settle, `220 ms` pose crossfade, `160/240 ms` bubble fade, poke/pat recoil, active cursor proximity (`< 260 DIP` with moving cursor).
    - **Tier 2 (`10 FPS`, `100 ms`):** Active music cadence (`cadence_bpm > 0`) OR active ambient micro-breathing ONLY while desktop is non-idle (`GetLastInputInfo < 20s` AND cursor moved within `4.0s` or hover active).
    - **Tier 1 (`0 FPS`, `_anim_timer.stop()`):** `fullscreen_active == True`, `manual_hidden == True` (`suspend_render=True`), `idle_seconds >= 20.0`, OR cursor stationary `> 4.0s` with no active physics/fade/crossfade. When Tier 1 triggers during music playback, `headphones` prop remains rendered statically and `cadence_bpm` pauses to `0` until user activity resumes.
  - `scripts/verify_v2_resources.py` settles for `4.5s` (past the `4.0s` stationary threshold) before sampling `get_perf_stats` across the `10.0s` steady-state window (`delta_paint_count == 0`).

### 2.2 Tool-Tier Reconciliation (`SAFE_WRITE` vs `APPROVAL_REQUIRED`)
- **Conflict Resolved:** `03` proposed `ToolTier.SAFE_WRITE` for all 9 mutating chat tools (`memory_*`, `contract_manage`, `queue_job`, `cancel_job`, `rsi_start_upgrade`, `rsi_reject_run`), whereas `04` proposed upgrading `rsi_start_upgrade` and `rsi_reject_run` to `ToolTier.APPROVAL_REQUIRED`.
- **Verification Ground Truth:** `tests/test_rsi_engine.py:1322-1329` explicitly asserts `reg.execute("rsi_start_upgrade", {"goal": "..."}, ..., approved=False, scope="chat")` returns `ok=True` (because `rsi_start_upgrade` only touches an isolated git worktree, never `main`, and `rsi_merge_run` holds the hard `APPROVAL_REQUIRED` gate).
- **Resolution:**
  1. Add `ToolTier.SAFE_WRITE = "SAFE_WRITE"` to `core/tools/registry.py` (auto-executed on untainted `user_explicit` chat turns, **always excluded** from `scope="worker"` via `is_worker_eligible()`, and **hard-stripped/denied** whenever `session_tainted == True`).
  2. Re-label the 9 mutating chat tools (`memory_add`, `memory_forget`, `memory_supersede`, `memory_restore`, `contract_manage`, `queue_job`, `cancel_job`, `rsi_start_upgrade`, `rsi_reject_run`) to `ToolTier.SAFE_WRITE`.
  3. Keep `rsi_merge_run` strictly `ToolTier.APPROVAL_REQUIRED`.

### 2.3 Persona Naming & Existing Test Compatibility
- **Conflict Resolved:** `01` rewrites `STATIC_SYSTEM_PROMPT` to start with `"You are Kiri, ..."`, while 5 existing tests (`test_activity_log.py:398`, `test_autonomous_log_and_focus.py:1081`, `test_continuity_and_screen_peek.py:918`, `test_phase4_brain.py:1215`, `test_stuck_vs_dodging.py:644`) assert `.startswith("You are Desktop Friend, ...")`. Meanwhile `test_chat_and_copy.py:679` asserts `win.windowTitle() == CHAT_WINDOW_TITLE` (`"Desktop Friend — Chat"`).
- **Resolution:**
  - In **M1**, update `STATIC_SYSTEM_PROMPT` to Kiri's v2 prompt and update those 5 test assertions in the same M1 worker slice so `pytest` stays 100% green.
  - In **M3**, keep `CHAT_WINDOW_TITLE = "Desktop Friend — Chat"` (preserving `test_chat_and_copy.py` and `win32_window` ignore rules) while updating the visible in-window header label (`self._title_label`) to `"Kiri"`, and add `"Desktop Friend — Memory Viewer"` to `COMPANION_WINDOW_TITLES`.

### 2.4 Canonical Prop, State Band & `open_loops` Harmonization
- **Prop Name:** Unify `01`/`03` (`"wrench"`) and `02` (`"rsi_wrench"`) to **`"rsi_wrench"`**. Canonical `VALID_PROPS = ("headphones", "coffee", "notebook", "rsi_wrench", "zzz")`.
- **5-Axis `band` & `tone_mode`:** Use `01`'s exact enums (`"quiet_sleepy" | "grounded_steady" | "focused_copilot" | "curious_alert" | "restless_fidget" | "warm_chill"` and `tone_mode: "normal" | "grounded"`), discarding `02`'s placeholder `"alert"` / `"dry_warm"` example strings.
- **`open_loops.status`:** Use `01`'s exact `CHECK` enum `('open', 'surfaced', 'resolved', 'expired', 'dismissed')`. `02`'s Journal UI queries `status IN ('open', 'surfaced')` (not `'snoozed'`) and displays `cooldown_until` if active.
- **Familiarity Backwards Compatibility:** Preserve `compute_familiarity_tier(days_active)` (`core/memory.py:315-322`) for `tests/test_phase6b_spontaneity.py:931-1053`; drive v2 tier unlocks and Journal UI progress via `daily_engagement.qualified_days` (`compute_v2_familiarity_tier()`).

### 2.5 `ui/overlay.py` Import Ceiling & `core/rsi/verifier.py` Policy
- **M3 `ui/overlay.py` Rule:** Earlier v1 rules banned edits to `ui/overlay.py`, and `core/rsi/verifier.py:18, 141-142` currently blocks *any* new import line in `ui/overlay.py`. M3 MUST edit `ui/overlay.py` for the Option A `QPainter` rig and `DWMWA_EXTENDED_FRAME_BOUNDS` spatial physics, so `ui/overlay.py` is restricted strictly to **already-loaded PySide6 modules** (`PySide6.QtCore`, `PySide6.QtGui`, `PySide6.QtWidgets`) + **Python stdlib** (`ctypes`, `ctypes.wintypes`, `math`, `time`, `json`, etc.) + existing light helpers (`ui.protocol`, `ui.ws_lite`, `ui.quick_reply`). Zero new third-party packages, zero heavy Qt modules (`QtQuick`/`QtQml`/`QtWebEngine*`), and zero `core.*`/`sqlite3` imports (`tests/test_continuity_and_screen_peek.py:870-909` remains green).
- **M4 `core/rsi/verifier.py` Update:** Update `inspect_worktree_safety_diff` (`core/rsi/verifier.py:18, 141-142`), `core/rsi/analyzer.py:398,423`, `core/rsi/orchestrator.py:64,90`, and `tests/test_rsi_engine.py:521-527` to allow Python stdlib (`sys.stdlib_module_names`) + already-loaded PySide6/light `ui.*` imports in `ui/overlay.py` while continuing to block third-party/heavy imports and enforce `< 60.00 MB` RSS in `verify_v2_resources.py`.

### 2.6 Hardened `@playwright/mcp` Execution on Windows (M2)
- **Concrete Version & Safe Windows Spawn:** Pin **`@playwright/mcp@0.0.87`** (never `@latest`). Because PowerShell blocks unsigned `npx.ps1` on this host, invoke via `command = "cmd.exe"`, `args = ["/c", "npx", "-y", "@playwright/mcp@0.0.87", "--isolated", "--headless"]` using `create_subprocess_exec` (`shell=False`) and `build_sanitized_subprocess_env()`.
- **Isolation & Security Boundaries:** Always pass `--isolated` (prevents default persistent disk profile and zero `--user-data-dir` conflict with `extension/` / `browser_bridge:8766`) and `--headless` when backgrounded. Because `@playwright/mcp`'s `--allowed-origins` / `--blocked-origins` are **non-redirect-safe filters rather than a security boundary**, enforce host-side pre-call SSRF/origin validation + post-call redirect URL checks in `core/tools/mcp_client.py`, tag all outputs `external_untrusted` (tripping `session_tainted`), and force **`browser_evaluate` + `browser_run_code`** to **`ToolTier.BLOCKED`** by default (or strictly `APPROVAL_REQUIRED` opt-in).

---

## 3. Unified Data Contracts

### 3.1 5-Axis Internal State & Sensory Arbitration (`KiriStateVector` + `sensory_choreographer`)

`KiriStateVector` (`core/state.py`) uses **lazy analytical Ornstein-Uhlenbeck decay** (zero background timers, `< 5 µs` per event/turn) and only accepts bounded numeric/enum transitions (zero untrusted strings):

$$x(t_{\text{now}}) = \text{clamp}_{[0.0, 1.0]}\Big(x_{\text{target}}(t_{\text{now}}) + \big(x(t_{\text{last}}) - x_{\text{target}}(t_{\text{last}})\big) \cdot e^{-\lambda_x \cdot \Delta t}\Big), \quad \Delta t = \frac{t_{\text{now}} - t_{\text{last}}}{60.0}$$

| Axis | Default | $T_{1/2}$ | $\lambda_x$ ($\text{min}^{-1}$) | Dynamic Target $x_{\text{target}}(t)$ |
| :--- | :---: | :---: | :---: | :--- |
| `energy` | `0.72` | `180 m` | `0.00385` | `0.30` (`01–05h`), `0.55` (`22–07h`), else `0.72`; `-0.15` if `battery_low` |
| `curiosity` | `0.45` | `45 m` | `0.01540` | `0.55` if `active_contract`, `0.30` if `idle >= 600s`, else `0.45` |
| `warmth` | `0.50` | `240 m` | `0.00289` | `min(0.85, 0.50 + tier_bonus + (0.05 if late_night else 0.0))` (`+0.00/+0.08/+0.15`) |
| `focus_sync` | `0.35` | `30 m` | `0.02310` | `0.75` if `active_contract`, `0.15` if `idle >= 300s`, else `0.35` |
| `restlessness` | `0.20` | `25 m` | `0.02773` | `0.08` if `zzz_active`, `0.35` if `180s <= idle < 900s` (daytime), else `0.20` |

**Sensory-to-Avatar Priority Arbitration (`plugins/rules/sensory_choreographer.py`):**
`sensory_choreographer` is the single deterministic EventBus owner resolving `(pose, props, ambient_env)`:
0. **Hard Hide:** `fullscreen_active == True` -> `suspend_render = True`, `cadence_bpm = 0`, 0-FPS stop.
1. **Safety Lock:** `snark_locked OR frustration_active OR auto_grounded` -> `pose = "grounded"`, `tone_mode = "grounded"` (`side_eye`/`exasperated` forbidden).
2. **Active Speech / Touch:** Active bubble, chat thinking, or poke/pat/drag recoil temporarily holds pose.
3. **Tinkering (`rsi.run.started` / `worker.job.started`, `5s` min-hold):** `pose = "copilot"`, `tinkering_active = True`, `props += {"rsi_wrench", "notebook"}` (when `settled`+ or active job).
4. **High Load (`sense.system.high_load`, `30s` min-hold, hysteresis exit `<75%` CPU x2 & `<80%` RAM):** `tint_name = "warm_load_glow"`, `lamp_mode = "warm_room"`, `posture_hint = "curious"`, `pose = "copilot"`.
5. **Low Battery (`<=20%` DC, `10s` min-hold, exit AC or `>=25%`):** `tint_name = "dim_low_battery"`, `lamp_mode = "dim"`, `posture_hint = "tired"`, `pose = "sleepy"` (yields pose to P1–P4).
6. **Late Night (`[01:00, 05:00)`, `60s` min-hold):** `tint_name = "amber_late_night"`, `lamp_mode = "warm_amber"`, `pose = "sleepy"`.
7. **Music (`Playing >= 1.5s`, exit `Paused/Stopped >= 3.0s`, `4s` min-hold):** `props += {"headphones"}` (unlocked `settled`+ or direct play), `cadence_bpm = 100` (forced `0` on `idle >= 20s` or stationary cursor `> 4s`).
8. **Circadian Props:** `coffee` (`05:00–11:00`, `45m`), `notebook` (`active_contract`), `zzz` (`00:00–05:00` & `idle >= 60s`). Max 3 simultaneous non-colliding props (`headphones`, `rsi_wrench`/`notebook`, `coffee`/`zzz`).

### 3.2 Unified WebSocket v2 Protocol (`ui/protocol.py` + `plugins/reactions/avatar_ws.py`)

Unifies `01` §4.5, `02` §3.4, and `03` §2.4 with 100% v1 backwards compatibility (`protocol_version: 2`). `set_ambient_env` absorbs `03`'s `set_choreo` fields so there is only one ambient/choreo frame.

```json
// Server -> All: sync (extended) & set_inner_state / set_ambient_env
{
  "type": "sync",
  "protocol_version": 2,
  "pose": "copilot",
  "props": ["headphones", "notebook"],
  "visible": true,
  "suspend_render": false,
  "snark_locked": false,
  "auto_grounded": false,
  "privacy_mode": false,
  "allow_assistant_peek": true,
  "active_contract": null,
  "spatial_mode": "perched_window",
  "state_vector": {
    "version": 2,
    "axes": {
      "energy": 0.64,
      "curiosity": 0.71,
      "warmth": 0.58,
      "focus_sync": 0.80,
      "restlessness": 0.16
    },
    "derived": {
      "band": "focused_copilot",
      "tone_mode": "normal",
      "breath_period_ms": 4176,
      "blink_interval_ms": 7700
    }
  },
  "ambient_env": {
    "tint_name": "daylight_neutral",
    "tint_hex": "#000000",
    "tint_alpha": 0.0,
    "lamp_mode": "off",
    "posture_hint": "focused",
    "cadence_bpm": 100,
    "tinkering_active": false
  },
  "familiarity": {
    "tier": "settled",
    "qualified_days": 12,
    "days_active": 14,
    "unlocked_props": ["coffee", "notebook", "zzz", "headphones", "rsi_wrench"]
  },
  "activity_status": {"kind": "focus", "label": "Focus: Raga v2"},
  "ts": 1797060000.0
}
```

| Direction | Message `type` | Routing | Purpose |
|---|---|---|---|
| Server -> All | `sync` *(extended)*, `set_inner_state`, `set_ambient_env`, `window_geometry`, `set_spatial_mode` | All WS clients | Hydrate/update 5-axis vector, cached ambient tint/cadence, `DWMWA_EXTENDED_FRAME_BOUNDS` rect (`40 ms` coalesced), and spatial anchor mode. |
| Server -> Chat | `activity_status` | `_chat_clients` ONLY | Live header pill (`idle \| focus \| worker_job \| rsi \| music`) without waking `overlay.py`. |
| Client -> Server | `avatar_patted`, `avatar_spatial_event`, `get_perf_stats` | Overlay/Test -> Backend | Crown head-pat (`warmth` boost), spatial state sync, and read-only `{"paint_count", "active_timers", "anim_fps"}` diagnostic for `verify_v2_resources.py`. |

### 3.3 Unified SQLite v3 Migration DDL & `source_trust` Isolation (`core/memory.py`)

Migrates `schema_version` from `'2'` to `'3'` cleanly in-place without losing any existing rows:

```sql
-- 1. Persistent 5-axis inner-life singleton (zero untrusted strings)
CREATE TABLE IF NOT EXISTS inner_life_state (
    id                 INTEGER PRIMARY KEY CHECK (id = 1),
    energy             REAL NOT NULL DEFAULT 0.72 CHECK (energy BETWEEN 0.0 AND 1.0),
    curiosity          REAL NOT NULL DEFAULT 0.45 CHECK (curiosity BETWEEN 0.0 AND 1.0),
    warmth             REAL NOT NULL DEFAULT 0.50 CHECK (warmth BETWEEN 0.0 AND 1.0),
    focus_sync         REAL NOT NULL DEFAULT 0.35 CHECK (focus_sync BETWEEN 0.0 AND 1.0),
    restlessness       REAL NOT NULL DEFAULT 0.20 CHECK (restlessness BETWEEN 0.0 AND 1.0),
    last_evaluated_ts  REAL NOT NULL,
    last_event_topic   TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL
);

-- 2. Sleep-Time Episodic Diary (strictly trusted inputs)
CREATE TABLE IF NOT EXISTS episodic_diary (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    diary_date           TEXT NOT NULL UNIQUE,
    entry_text           TEXT NOT NULL,
    mood_snapshot_json   TEXT NOT NULL DEFAULT '{}',
    highlights_json      TEXT NOT NULL DEFAULT '[]',
    source_turn_ids_json TEXT NOT NULL DEFAULT '[]',
    source_trust         TEXT NOT NULL DEFAULT 'trusted_only' CHECK (source_trust = 'trusted_only'),
    surfaced_at          TEXT NULL,
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodic_diary_date ON episodic_diary(diary_date DESC);

-- 3. Structured open_loops sticky notes (external_untrusted hard-blocked by CHECK)
CREATE TABLE IF NOT EXISTS open_loops (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    topic             TEXT NOT NULL,
    context_summary   TEXT NOT NULL,
    source_type       TEXT NOT NULL CHECK (source_type IN ('user_chat', 'focus_session', 'tutor_help', 'diary')),
    source_ref_id     INTEGER NULL,
    source_trust      TEXT NOT NULL CHECK (source_trust IN ('user_explicit', 'system_observed', 'assistant_inferred')),
    status            TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'surfaced', 'resolved', 'expired', 'dismissed')),
    priority          INTEGER NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 10),
    surface_count     INTEGER NOT NULL DEFAULT 0 CHECK (surface_count >= 0),
    created_at        REAL NOT NULL,
    last_surfaced_at  REAL NULL,
    cooldown_until    REAL NULL,
    resolved_at       REAL NULL
);
CREATE INDEX IF NOT EXISTS idx_open_loops_active ON open_loops(status, priority DESC, created_at DESC);

-- 4. Anti-gaming familiarity ledger
CREATE TABLE IF NOT EXISTS daily_engagement (
    date_str            TEXT PRIMARY KEY,
    trusted_chats       INTEGER NOT NULL DEFAULT 0 CHECK (trusted_chats >= 0),
    meaningful_chats    INTEGER NOT NULL DEFAULT 0 CHECK (meaningful_chats >= 0),
    focus_minutes       REAL NOT NULL DEFAULT 0.0 CHECK (focus_minutes >= 0.0),
    sessions_completed  INTEGER NOT NULL DEFAULT 0 CHECK (sessions_completed >= 0),
    late_night_shared   INTEGER NOT NULL DEFAULT 0 CHECK (late_night_shared IN (0, 1)),
    qualified           INTEGER NOT NULL DEFAULT 0 CHECK (qualified IN (0, 1)),
    updated_at          REAL NOT NULL
);

-- 5. Title-free passive app usage rollup
CREATE TABLE IF NOT EXISTS app_usage_daily (
    day_local       TEXT NOT NULL,
    process_name    TEXT NOT NULL,
    bucket          TEXT NOT NULL CHECK (bucket IN ('work', 'reference', 'distraction', 'media', 'other')),
    active_seconds  INTEGER NOT NULL DEFAULT 0 CHECK (active_seconds >= 0),
    switch_count    INTEGER NOT NULL DEFAULT 0 CHECK (switch_count >= 0),
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (day_local, process_name)
);
CREATE INDEX IF NOT EXISTS idx_app_usage_daily_day_sec ON app_usage_daily(day_local DESC, active_seconds DESC);

-- 6. Hardened taint isolation on existing tables (via idempotent ALTER + triggers)
-- ALTER TABLE focus_sessions ADD COLUMN source_trust TEXT NOT NULL DEFAULT 'system_observed';
-- ALTER TABLE assistant_activity_log ADD COLUMN source_trust TEXT NOT NULL DEFAULT 'system_observed';
-- ALTER TABLE chat_turns ADD COLUMN source_trust TEXT NOT NULL DEFAULT 'user_explicit';
-- Note: SQLite ALTER TABLE cannot modify memories.provenance CHECK in-place without FTS/vec rebuild;
-- enforce total external_untrusted rejection via BEFORE INSERT/UPDATE triggers + Python _validate_provenance_and_category:
CREATE TRIGGER IF NOT EXISTS trg_memories_block_untrusted_ins
BEFORE INSERT ON memories
WHEN NEW.provenance = 'external_untrusted'
BEGIN
    SELECT RAISE(ABORT, 'ProvenanceError: external_untrusted blocked from durable memories');
END;
CREATE TRIGGER IF NOT EXISTS trg_memories_block_untrusted_upd
BEFORE UPDATE OF provenance ON memories
WHEN NEW.provenance = 'external_untrusted'
BEGIN
    SELECT RAISE(ABORT, 'ProvenanceError: external_untrusted blocked from durable memories');
END;
```

**Taint-Isolation Rules:**
- **Lattice:** `user_explicit > system_observed > assistant_inferred > external_untrusted`.
- **Per-Turn `session_tainted` Latch (`core/brain.py`):** Triggered immediately whenever any `untrusted_output=True` tool (`mcp:*`, `screen_peek`) executes or untrusted non-workspace vision is attached. Strips all `mutating=True` tools (`SAFE_WRITE` & `APPROVAL_REQUIRED`) for remaining loop steps, drops `resp.actions` + `resp.memory_candidate`, and writes `chat_turns.source_trust = 'tainted_assistant'`.
- **Strict Read Filters:** `retrieve_on_demand()` & `list_active_compact()` filter `provenance != 'external_untrusted'`. `EpisodicEngine` & `RSIAnalyzer` query only `chat_turns WHERE role = 'user' AND source_trust = 'user_explicit'` and `assistant_activity_log WHERE source_trust IN ('user_explicit', 'system_observed')`.

---

## 4. `/teamwork`-Ready Execution Roadmap (`M0` -> `M4`)

Each milestone is structured for parallel `/teamwork` worker execution with disjoint file ownership, explicit verification gates, and strict resource budgets.

### Milestone M0 — Bugfixes, Tool-Tier Clarity & Security Hardening Foundations
- **Goal:** Eliminate known v1 bugs (`{` summary, `self_inspect` blind spots, mislabeled mutating tools) and close all v1 taint/secret/junction gaps before adding new v2 features.
- **Parallel Worker Slices:**
  - **Slice M0-A (Worker `{` & Brain Robustness):** `core/worker.py` (`_build_job_prompt` plain Markdown, `_execute_claimed_job` markdown/summary salvage, pass `global_config`/`mcp_manager`/`rsi_*` to `ToolContext`), `core/brain.py` (`_salvage_truncated_brain_json`, `finish_reason == "length"` check, `respond()` emergency Ollama `actions=()`/`memory_candidate=None`, step-0 tool-intent block).
  - **Slice M0-B (Tool Tiers, `self_inspect` & Path Jail):** `core/tools/registry.py` (`ToolTier.SAFE_WRITE`), `core/tools/builtins.py` (re-label 5 mutating tools to `SAFE_WRITE`, add `plugins`/`senses`/`rsi` sections to `self_inspect`), `core/tools/rsi_tools.py` (`SAFE_WRITE` for `rsi_start_upgrade`/`rsi_reject_run`), `core/tools/workspace.py` & `core/tools/dev_tools.py` (NTFS `FILE_ATTRIBUTE_REPARSE_POINT` / `os.path.isjunction()`, ADS/UNC block, extended secret denylist), `core/tools/dev_runner.py` & `core/tools/approval.py` (`build_sanitized_subprocess_env()`, `ghp-`/`gho-`/`AIza` redaction).
  - **Slice M0-C (Ingress Taint & Window Guard):** `plugins/senses/win32_window.py` (`provenance="external_untrusted"`), `plugins/senses/external_webhook.py` (fail-closed `401` when token unset), `plugins/rules/study_copilot.py` & `plugins/rules/brain_chat.py` (strict `external_untrusted` propagation on `brain.query` & `quiz_asked`), `ui/protocol.py` (add `"Desktop Friend — Memory Viewer"` to `COMPANION_WINDOW_TITLES`).
- **Acceptance & Resource Gate:** Full `pytest`, `python -m evals.run_evals --mode offline` (`29/29`), and `scripts/verify_phase1_resources.py` (`< 60 MB`, `< 1.0%` CPU).

### Milestone M1 — Soul, 5-Axis Inner Life & SQLite v3 Memory
- **Goal:** Give Kiri persistent subjectivity, 5-axis zero-timer emotional physics, `auto_grounded` protection, Sleep-Time Episodic Diary, `open_loops`, and anti-gaming familiarity.
- **Parallel Worker Slices:**
  - **Slice M1-A (SQLite v3, Memory Isolation & Legacy Test Migration):** `core/memory.py` (`schema_version = 3` DDL + `ALTER`/triggers, Job #1 backfill, CRUD for `inner_life_state`, `episodic_diary`, `open_loops`, `daily_engagement`, `app_usage_daily`, `provenance != 'external_untrusted'` filters, `compute_v2_familiarity_tier()` keeping legacy `compute_familiarity_tier()` intact), **plus** updating all **7** `schema_version == "2"` -> `"3"` assertions across `tests/test_activity_log.py:130,191`, `tests/test_autonomous_log_and_focus.py:161`, `tests/test_chat_and_copy.py:179`, `tests/test_continuity_and_screen_peek.py:109`, `tests/test_phase6b_spontaneity.py:617`, `tests/test_phase7c_worker_and_evals.py:110`, and adding `test_idempotent_v2_to_v3_migration` against a seeded v2 database.
  - **Slice M1-B (State Vector & Prompt Prefix):** `core/state.py` (`KiriStateVector` lazy analytical decay, event deltas, `auto_grounded` `30m` TTL), `core/brain.py` (Kiri v2 `STATIC_SYSTEM_PROMPT`, `[DYNAMIC CONTEXT]` tail, `session_tainted` latch, single-line sanitized `active_window`), `core/self_model.py` (static v2 table listing + boot label updates), plus updating the 5 `STATIC_SYSTEM_PROMPT.startswith(...)` tests.
  - **Slice M1-C (Consolidation & Engagement Rules):** `core/episodic.py` & `plugins/rules/episodic_recall.py` (off-peak DeepSeek-only consolidation using `list_trusted_user_chat_turns()`, cosine `<= 0.25` dedup, `open_loops` 18h cooldown / 3-surface expiry), `plugins/rules/brain_chat.py` (`_AUTO_GROUNDED_DISTRESS_RE`, `session_tainted` drop, anti-spam `daily_engagement` recording).
- **Acceptance & Resource Gate:** `pytest` (including `test_phase6b_spontaneity.py`), `05_prefix_cache_stability` 100% pass, zero background Ollama calls.

### Milestone M2 — Sensory Home, `app_usage_daily`, Jailed PC Tools & Safe Browser MCP
- **Goal:** Complete Kiri's silent body-language choreography, privacy-safe PC awareness, and isolated Browser MCP.
- **Parallel Worker Slices:**
  - **Slice M2-A (Senses & Choreographer):** `plugins/senses/battery_sense.py` (`sense.power.recovered`), `plugins/senses/system_load.py` (`sense.system.recovered` hysteresis), `core/worker.py` & `core/rsi/orchestrator.py` (`worker.job.*` / `rsi.run.*` signals), `plugins/rules/sensory_choreographer.py` (9-tier arbiter + min-hold dwell), `plugins/rules/late_night.py` & `inner_life.py` & `media_sense.py` (delegate visual output to choreographer).
  - **Slice M2-B (Usage Rollup & PC Tools):** `plugins/rules/app_usage_tracker.py` (event-batched title-free `app_usage_daily` rollup), `core/tools/pc_awareness.py` (`pc_usage_summary`, `pc_list_dir`, `pc_find_files`, `pc_read_text_slice` over `[agent.pc_roots]`), `plugins.toml` (`[agent.pc_roots]` default empty/opt-in).
  - **Slice M2-C (Safe Browser MCP):** `core/tools/mcp_client.py` (env scrubbing, description sanitization, host-side `allowed_origins`/SSRF IP check + post-call redirect inspection, header/cookie redaction, `untrusted_output=True` taint envelope, `worker_allowed=False`, `browser_evaluate`/`browser_run_code` `BLOCKED` by default / `APPROVAL_REQUIRED` opt-in), `plugins.toml` (commented `cmd.exe /c npx -y @playwright/mcp@0.0.87 --isolated --headless` template with `shell=False`).
- **Acceptance & Resource Gate:** `pytest` (senses, MCP, PC jail), zero conflict with `extension/` (`browser_bridge`), `< 1.0%` backend idle CPU.

### Milestone M3 — Living Avatar (Option A), Spatial Desktop Physics & Warm UI
- **Goal:** Ship Kiri's 2.5D layered puppet, Win32 window-perch/peek/dodge/ballistics physics, WS v2, warm chat UI, and "Kiri's Journal".
- **Parallel Worker Slices:**
  - **Slice M3-A (Rig Assets & Protocol):** `scripts/process_sprites.py` (optional `assets/kiri/<pose>/{base,eyes_*,mouth_*}.png` + `props/*.png` into `assets/kiri/manifest.json` fallback + `rsi_wrench` prop into `ui/assets/props/`, keeping existing `ui/assets/{pose}.png` portraits primary), `ui/protocol.py` (`protocol_version: 2`, `rsi_wrench`, WS v2 builders), `plugins/reactions/avatar_ws.py` (WS v2 broadcast/ingest + `_chat_clients` isolation).
  - **Slice M3-B (Win32 Geometry & Overlay Puppet):** `plugins/senses/_win32.py` (`DWMWA_EXTENDED_FRAME_BOUNDS = 9`), `plugins/senses/win32_window.py` (`40 ms` coalesced thread-scoped `window_geometry`), `ui/overlay.py` (Option A portrait-first `QPainter` breathing/blink/contact-shadow/cached-tint + optional `assets/kiri/manifest.json` fallback — strictly zero programmer-art debug shapes and strictly restricted to already-loaded `PySide6.{QtCore,QtGui,QtWidgets}` + stdlib `ctypes`/`math`/`time` + existing light `ui.*` helpers; Tier 3/2/1 `30/10/0-FPS` scheduler, `perched_window`/`edge_peek`/`taskbar_dock`/`free_pinned`, click-dodge, gravity ballistics, poke/pat recoil, `get_perf_stats`).
  - **Slice M3-C (Chat & Journal UI):** `ui/chat_window.py` (warm `#1A1816`/`#23201D` theme, 44x44 live mini-rig portrait, `activity_status` pill, 5-axis mood strip, mood-reactive borders), `ui/memory_viewer.py` (`"Kiri's Journal"` default tab with Familiarity/Props shelf, `episodic_diary` + legacy digest reader, `open_loops` cards).
- **Acceptance & Resource Gate:** `scripts/verify_phase1_resources.py` (`Overlay RSS < 60.00 MB`, `CPU < 1.0%`), `tests/test_avatar_ws.py`, `tests/test_chat_and_copy.py`, headless Qt Journal tests.

### Milestone M4 — Bounded Curiosity, Immutable RSI Guardrails & v2 Verification Suites
- **Goal:** Enable safe off-peak curiosity/friction-RSI and lock in automated regression + resource verification.
- **Parallel Worker Slices:**
  - **Slice M4-A (Bounded Curiosity & RSI Guardrails):** `core/rsi/config.py` (`max_diagnosis_attempts_per_day=3`, `max_daily_rsi_tokens=80000`, `max_daily_rsi_cost_usd=0.25`, `max_curiosity_wonderings_per_day=1`, `max_curiosity_tokens_per_day=4000`, `PROTECTED_SAFETY_PATHS`), `core/rsi/analyzer.py` (telemetry `source_trust != 'external_untrusted'` filter + protected-path rejection + stdlib overlay policy note), `core/rsi/orchestrator.py` (pre-call diagnosis budget tracking + `rglob(".env*")` + scrubbed env), `core/rsi/verifier.py` (immutable `PROTECTED_SAFETY_PATHS` diff guard + full `os.walk` `is_forbidden_secret_path` + allow Python stdlib / already-loaded `PySide6` in `ui/overlay.py` while blocking third-party/heavy imports & enforcing `< 60.00 MB` RSS + matching `tests/test_rsi_engine.py:521-527` update), `core/worker.py` (Track A read-only off-peak wondering job).
  - **Slice M4-B (Eval Suites `06..09` & `verify_v2_resources.py`):** `evals/cases/06_curiosity_and_rsi_safety.json`, `07_taint_isolation_untrusted.json`, `08_pc_awareness_and_mcp_security.json`, `09_v2_soul_state_and_cache.json`, `evals/run_evals.py` (`_dispatch_offline_kind` extensions), `scripts/verify_v2_resources.py` (5-gate automated harness: `< 60.00 MB` RSS, `< 1.0%` CPU, `delta_paint_count == 0` at idle & fullscreen, `10/10` SHA-256 prefix-cache invariance, 0 orphan children).
- **Acceptance & Resource Gate:** `pytest` 100% pass, `python -m evals.run_evals --mode offline` (all suites `01..09` pass), and `python scripts/verify_v2_resources.py` PASS.
