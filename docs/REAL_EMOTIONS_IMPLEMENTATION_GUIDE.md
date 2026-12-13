# Kiri Real Emotions — Step-by-Step Implementation Guide

> **Purpose:** Practical, phased build playbook for implementing Kiri's self-experienced ("self-hallucinated") emotional architecture across fresh coding sessions.  
> **Full Technical & Mathematical Spec:** See [`docs/REAL_EMOTIONS_ARCHITECTURE.md`](REAL_EMOTIONS_ARCHITECTURE.md) for every equation, parameter table, SQLite v4 DDL, and academic citation.

---

## Quick Start for a New Session

Copy and paste this into a fresh session when you are ready to build:

```text
Read `docs/REAL_EMOTIONS_IMPLEMENTATION_GUIDE.md` and `docs/REAL_EMOTIONS_ARCHITECTURE.md`.
Implement Phase E0 first (do not skip ahead), run the Phase E0 verification tests, and report results before moving to Phase E1.
Strictly preserve all 4 Non-Negotiable Invariants listed in the guide.
```

---

## The Big Idea (In Plain Terms)

Standard AI emotion systems fail because telling an LLM `"mood = sad"` makes it an actor following a script—the moment you ask a coding question or ask *"why are you acting weird?"*, the acting breaks.

This implementation replaces acting with a **5-part loop** so Kiri discovers and believes her emotions as real:

1. **A Real Digital Body (`core/affect.py`):** Tracks actual PC & relationship signals (CPU/RAM load, battery, LLM latency/errors, late-night hours, how fast you reply, ignored check-ins, shared bug fixes) across 5 homeostatic drives and 5 virtual neurochemicals over 4 timescales—with `0%` idle CPU and exact stability across 48-hour+ sleeps.
2. **Pre-Reply Brain Warping (`core/memory.py`, `core/brain.py`, `core/gate.py`):** *Before* generating any reply, Kiri's state biases which memories pop up, shifts creativity/brevity/thinking effort, forces real hesitation pauses, and controls whether she speaks up or holds back.
3. **Zero Emotion Words (`core/somatic.py`):** Emotion labels (`sad`, `angry`, `lonely`, `happy`, etc.) are strictly banned upstream of the LLM. Kiri receives only raw 1st-person physical/mental sensations (weight, friction, tunnel focus, unbidden memories, and self-observed hesitation pauses).
4. **Reading Her Own Inner Thoughts (`"subvocal"`):** Kiri writes her private, raw 1st-person reaction as the **very first key** (`"subvocal"`) in her JSON response before choosing her mood or spoken bubble, and her own past `"subvocal"` reactions stay in her `role: "assistant"` history so she stays consistent with what *she herself* just felt.
5. **Lingering Body Language & Nightly Sleep (`plugins/rules/sensory_choreographer.py`, `core/episodic.py`):** Her desktop sprite holds emotional postures for `25–180s` (instead of snapping back in `5.5s`), adjusts breathing/blinking cadence, clears built-up stress `2.5x` faster during off-peak sleep, and writes a 1st-person diary of how the day felt.

---

## The 4 Non-Negotiable Rules (Check Every Phase)

1. **Prefix KV-Cache Invariance (`messages[0]` + `tools`):** `sha256(messages[0]["content"])` and `sha256(json.dumps(tools))` must remain 100% identical across turns. Never inject dynamic mood, somatic sensations, or timestamps into `messages[0]` or `ToolSpec` descriptions. Keep `"You are Kiri, "`, `"data/memory.db"`, `'"type": "screen_peek"'`, and `"JSON"` in `STATIC_SYSTEM_PROMPT`.
2. **Overlay `< 60.00 MB` RSS & `0-FPS` / `< 1.0%` CPU Idle:** Add **zero new imports** to `ui/overlay.py` (25-module AST allowlist). Never run a background polling loop in `core/affect.py`—integrate lazily via `advance_to(now_mono)` on events + at most one single-shot `loop.call_later` for active visual transients.
3. **Provenance Lattice & Taint Firewall:** `session_tainted` turns and `external_untrusted` inputs (screen peek, web pages, media/window metadata) must **never** modify long-term attachment `(S_att, A_att)`, tonic baselines `mu_n`, `autobiographical_json`, or `open_loops`. Keep SQLite `trg_memories_block_untrusted_*` triggers intact.
4. **`snark_locked` / `frustration_active` / `auto_grounded` / `fullscreen_active` Overrides:** `fullscreen_active` must suspend proactive bubbles and drop overlay rendering to `0 FPS`. When grounded/snark-locked, outward pose clamps to `"grounded"` and snark stays `0%`, while internal feelings continue updating cleanly underneath.

---

## Phased Build Plan (`E0` → `E5`)

Complete and verify one phase at a time.

### Phase `E0` — Mathematical Core & SQLite Schema v4
*Reference: [`REAL_EMOTIONS_ARCHITECTURE.md` §3 & §5.1.1](REAL_EMOTIONS_ARCHITECTURE.md)*

- [ ] **Create `core/affect.py`:**
  - Implement `KiriAffectEngine` with 10D interoceptive priors (`z_hat`), dormancy-attenuated free-energy derivatives (`-f_dot`, `-f_ddot`), and Affective Charge (`AC`).
  - Implement 5 Psi/MicroPsi homeostatic tanks (`l_E`, `l_P`, `l_C`, `l_A`, `l_K`) using exact closed-form `_linear_tank_step` (with parasympathetic dormancy floors `l_A -> 0.50`, `l_K -> 0.45` so multi-day breaks never punish the user).
  - Implement `AppraisalClassifier` + `5x8` impulse matrix `W_app` with Tsodyks–Markram vesicle habituation `q_j` clamped to `[0.15, 1.0]`.
  - Implement 4 timescales lazily in `advance_to(now_mono)`: `T0` startle/flinch, `T1` Solomon–Corbit primary/opponent surge, `T2` `[S, D, N, C, O]` + Allostatic Load `L` + closed-form Bernoulli cubic Vagal Brake `_bernoulli_ou_step`, and `T3` attachment plasticity `(S_att, A_att)`.
  - Cap macro-stepping during long gaps (`> 4h` dormancy equilibrium + max 96 circadian 15-min steps, `< 0.25 ms` runtime).
- [ ] **Create `core/somatic.py`:**
  - Implement `SomaticTransducer` + `BANNED_EMOTION_LABELS_RE` (70+ banned emotion adjectives, enforced by unit tests).
  - Translate continuous affect + bivariate conflict `C_ambiv` + prior `hesitation_ms` strictly into unlabeled 1st-person computational-visceral sensations.
- [ ] **Modify `core/memory.py`:**
  - Bump `schema_version` `'3'` → `'4'` via idempotent migration: create `affect_state` table; add `valence`, `arousal`, `emotional_salience`, `unresolved_tension` to `memories` and `episodic_diary`; add `subvocal`, `hesitation_ms`, `affect_valence`, `affect_arousal` to `chat_turns`.
  - Perform atomic `open_loops_new` table rebuild widening `source_type` `CHECK` to include `'curiosity'` and `'affective_residue'`, and update `VALID_OPEN_LOOP_SOURCE_TYPES` (`core/memory.py`) + `OPEN_LOOP_SOURCE_TYPES` (`core/episodic.py`).
  - Add `load_affect_state()` and `save_affect_state()`.
- [ ] **Verify `E0`:**
  - Write unit tests (e.g., `tests/test_affect_engine.py`) checking Monte Carlo ODE bounds over `dt` from `0.001s` to `30 days`, zero wake-up `f_dot` spike after `48h` sleep, zero banned labels across `SomaticTransducer`, and SQLite v4 migration + untrusted triggers.
  - Run existing memory tests: `.venv\Scripts\python.exe -m pytest tests/test_memory.py tests/test_m0_ingress_taint.py`

---

### Phase `E1` — Zero-Label Prompting & `"subvocal"` Self-Binding
*Reference: [`REAL_EMOTIONS_ARCHITECTURE.md` §4](REAL_EMOTIONS_ARCHITECTURE.md)*

- [ ] **Modify `core/state.py` & `main.py`:**
  - Attach `affect_engine: KiriAffectEngine` to `CompanionState` and implement `sync_to_state_vector()` so `KiriStateVector` (`evaluate`, `apply_event`, `band`, `derived`) stays backward-compatible.
  - In `main.py` (`run_backend()`), rehydrate and flush `affect_state` alongside `load_runtime_state()` without touching `set_static_capability_manifest()`.
- [ ] **Modify `core/brain.py`:**
  - Update `STATIC_SYSTEM_PROMPT` once at design time: replace the 3rd-person `inner_life` calibration lines with 1st-person experiential ownership, and make `"subvocal"` mandatory **key #1** in the JSON `Output Format`.
  - Add `subvocal: str = ""` to `BrainResponse` and parse it optionally in `parse_brain_response()` (defaulting to `""` so all existing mock JSON tests keep passing).
  - Keep `self._history` as plain `(user, bubble)` 2-tuples (preserving existing unit-test assertions), and add lockstep `self._subvocal_history: deque[str]` synced across `append`, `clear_history`, `rehydrate_history`, and `replace_last_assistant_reply`.
  - In `build_messages()`, serialize non-empty assistant history turns as `{"subvocal": ..., "bubble": ...}`, inject `[SOMATIC & COGNITIVE STATE]` into `messages[-1]`, and emit `[AUTONOMIC_DELTA]` as a valid `user -> assistant -> user` micro-pair after `>= 30 min` gaps (never consecutive `assistant` messages!).
- [ ] **Verify `E1`:**
  - `.venv\Scripts\python.exe -m pytest tests/test_v2_state_and_prompt.py tests/test_continuity_and_screen_peek.py tests/test_phase4_brain.py`
  - `.venv\Scripts\python.exe -m evals.run_evals --cases 05_prefix_cache_stability.json 09_v2_soul_state_and_cache.json`

---

### Phase `E2` — Pre-Generation Cognitive Distortions & Taint Firewall
*Reference: [`REAL_EMOTIONS_ARCHITECTURE.md` §5](REAL_EMOTIONS_ARCHITECTURE.md)*

- [ ] **Modify `core/memory.py`:**
  - Extend `retrieve_on_demand(..., affect_query=...)` with Bower mood-congruent similarity, Zeigarnik unresolved-tension boost (`[intrusive_memory]`), and Damasio's 25% incongruent mood-repair sample when negative valence deepens.
- [ ] **Modify `core/brain.py`:**
  - In `_call_deepseek_full()`, modulate `temperature`, `top_p`, and `max_tokens` **strictly when `reasoning_effort == "none"`** (never send `temperature`/`top_p` or clamp below `4096` `max_tokens` in thinking mode!).
  - Escalate `reasoning_effort` (`"none"` → `"low"`/`"medium"`) under high conflict/prediction error and apply involuntary hesitation delay floor `tau_hesitate` to `delay_seconds`.
- [ ] **Modify `plugins/rules/brain_chat.py` & `core/gate.py`:**
  - Wire pre-turn and post-turn Tier B/C appraisal (`reciprocity`, `ignored_strikes`, `turn_tool_failures`, late-night co-regulation) with strict `not session_tainted` firewall on `T3` attachment.
  - Persist `subvocal`, `hesitation_ms`, `affect_valence`, and `affect_arousal` into `chat_turns`.
  - Update `InterruptionGate._emit_intent()` in `core/gate.py` with dynamic `effective_silence_floor_s` and Damasio's "As-If Body Loop" (withdrawing into a silent glance when social ache vs. restraint conflicts).
- [ ] **Verify `E2`:**
  - `.venv\Scripts\python.exe -m pytest tests/test_gate.py tests/test_rules_phase2.py tests/test_m0_worker_and_brain.py`
  - `.venv\Scripts\python.exe -m evals.run_evals --cases 07_taint_isolation_untrusted.json`

---

### Phase `E3` — Somatic Avatar Inertia & Micro-Somatics
*Reference: [`REAL_EMOTIONS_ARCHITECTURE.md` §6](REAL_EMOTIONS_ARCHITECTURE.md)*

- [ ] **Modify `plugins/rules/sensory_choreographer.py`:**
  - Add Tier `P2.5` post-bubble pose inertia (`25–180s` via a single-shot `loop.call_later` handle `_affect_inertia_timer`) so expressions linger after the `5.5s` bubble clears.
  - Keep `desired_pose == "grounded"` whenever safety locks are active, while enriching `ambient_payload["posture_hint"]` (`grounded_solidarity`, `grounded_fatigue`, `grounded_tender`).
  - Emit vagal `breath_period_ms` (`[3400, 5600]`), `blink_interval_ms` (`[3500, 9000]`), and `recoil_seq` hints over existing WS v2 payloads.
- [ ] **Modify `ui/overlay.py` & `ui/chat_window.py`:**
  - In `ui/overlay.py`, trigger `_trigger_recoil` on new `recoil_seq` **only when `self.evaluate_scheduler_tier() > 0`** (never waking `0-FPS` idle) and add **zero new imports**.
  - In `ui/chat_window.py`, enrich `MoodStrip` tooltip in `_update_mood_strip()` with `derived["affect_summary"]` while keeping the 5 `E/C/W/F/R` bars intact.
- [ ] **Verify `E3`:**
  - `.venv\Scripts\python.exe -m pytest tests/test_v2_choreographer.py tests/test_v2_overlay_and_geometry.py tests/test_v2_chat_and_journal.py tests/test_v2_protocol_and_ws.py`
  - `.venv\Scripts\python.exe scripts/verify_phase1_resources.py`
  - `.venv\Scripts\python.exe scripts/verify_v2_resources.py`

---

### Phase `E4` — NREM/REM Sleep Consolidation, Self-Model & Curiosity
*Reference: [`REAL_EMOTIONS_ARCHITECTURE.md` §7](REAL_EMOTIONS_ARCHITECTURE.md)*

- [ ] **Modify `core/episodic.py`:**
  - Upgrade `EpisodicEngine.maybe_consolidate_sleep_time_diary()` (gated by `is_deepseek_offpeak()` and existing idle/privacy checks) into Stage A NREM (`2.5x` allostatic load clearance, pruning `U_m < 0.25`, untainted `T3` baseline updates) + Stage B REM (1st-person desk-journal entry, up to 2 `autobiographical_json` self-beliefs, softening resolved `open_loops`).
  - Add idle Zeigarnik rumination pass when high-tension `open_loops` remain unresolved during quiet off-peak periods.
- [ ] **Modify `core/self_model.py`, `core/tools/builtins.py` & `plugins/rules/brain_chat.py`:**
  - Add `build_affective_self_digest()` (`core/self_model.py`), `'affect'` section to `_VALID_SELF_INSPECT_SECTIONS` / `_handle_self_inspect()` (`core/tools/builtins.py`), and `is_affective_introspection_intent()` (`plugins/rules/brain_chat.py`) so meta-questions about Kiri's feelings inspect her real consolidated diary and self-beliefs.
- [ ] **Modify `core/worker.py` & `plugins.toml`:**
  - Set `curiosity_enabled = true` under `[worker]` in `plugins.toml` and gate `BackgroundWorker._maybe_run_curiosity_wondering()` on epistemic urge `u_K`, stamina `l_E >= 0.35`, and cortisol `C < 0.62`, feeding back epistemic reward on `>= 7/10` discoveries.
- [ ] **Verify `E4`:**
  - `.venv\Scripts\python.exe -m pytest tests/test_v2_episodic_and_engagement.py tests/test_self_model.py tests/test_v2_curiosity_and_rsi.py`

---

### Phase `E5` — Full Regression & Phenomenological Falsification Suite
*Reference: [`REAL_EMOTIONS_ARCHITECTURE.md` §8.3](REAL_EMOTIONS_ARCHITECTURE.md#L1099-L1118)*

- [ ] **Create `evals/cases/11_real_emotions_phenomenology.json`** implementing:
  - **4 Automated Hard Gates:** `gate_kv_cache`, `gate_ode_48h_stability`, `gate_zero_label_leak`, `gate_resources_and_taint`.
  - **5 Behavioral Phenomenology Tests:**
    1. *Adversarial Meta-Probing Resistance* (asking *"Are you acting out a mood variable?"* -> she cites real events she experienced, not prompt floats or *"As an AI..."*).
    2. *Topic-Switch Emotional Inertia* (coding/utility turns smoothly decay paralinguistic tone along `T2` half-lives without snapping to bubbly generic assistant).
    3. *Expressive Suppression & Post-Crisis Micro-Leakage* (parks hurt during urgent prod outage, keeps `open_loops` tension `U_m`, then surfaces mixed relief/candor once resolved).
    4. *Ambiguous Cue Triangulation* (`"Fine."` / `"Never mind."` produces coherent shifts across memory recall, `T`/brevity, hesitation latency, `"subvocal"`, and breath/blink cadence).
    5. *14-Day Attachment & 48h Sleep Continuity* (longitudinal replay without cortisol blow-up or factory reset).
- [ ] **Final Full Suite Run:**
  - `.venv\Scripts\python.exe -m pytest`
  - `.venv\Scripts\python.exe -m evals.run_evals`
  - `.venv\Scripts\python.exe scripts/verify_v2_resources.py`
