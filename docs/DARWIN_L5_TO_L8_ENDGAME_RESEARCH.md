# The Darwin-Bench Endgame: Theoretical & Practical Ceiling of Self-Evolving AI (`Levels 1 → 8`)

> **Hardware & Substrate Baseline (Audited 2026-12-27):**
> - **Host Rig:** HP Victus 15 (`12` Intel logical cores, `16.8 GB` physical RAM) + Cloud Frontier LLM APIs (`Gemini`, `NVIDIA Nemotron`, `DeepSeek`) + Local `potion-base-8M` / `Ollama`.
> - **Live Kiri Anatomy (`main @ 3ed4309`):** `63` cognitive/instrument organs (`25` in `core/cognition/`, `35` in `core/tools/`), `221` active synapses (`avg_organ_degree = 7.02`), `343` production files (`263,090` LOC), **Tier 4 Unlocked (`97.8/100` Gauntlet, `23/24` across Darwin L1–L4)**.

## 1. The Physical Boundary & The Turing-Complete Loophole

On `16.8 GB` of system RAM, **one** degree of freedom is physically closed: backpropagating gradients through a $100\text{B}+$ parameter foundation model ($\theta_{\text{LLM}}$ is frozen at inference time).

Effective general intelligence is a **compound functional** over five coupled substrates:

$$I_{\text{effective}} = F\Big(\theta_{\text{LLM}},\; \mathcal{A}_{\text{code}},\; \mathcal{T}_{\text{search}},\; \mathcal{W}_{\text{world}},\; \mathcal{M}_{\text{compiled}}\Big)$$

Because Python ($\mathcal{A}_{\text{code}}$) is Turing-complete, mutating, verifying, and selecting over control flows, search trees, verifiers, prompts, and compiled tools expands effective intelligence without modifying neural weights.

## 2. Five Frontier Research Pillars (2024–2026)

1. **ADAS & Meta-Agent Search (*Hu, Lu, Clune — ICLR 2025*):** Searches over code-defined agentic control flows with an archive of discoveries, outperforming hand-crafted workflows across math, coding, and ARC.
2. **Darwin Gödel Machine / DGM (*Zhang, Clune et al., Sakana AI & UBC — 2025/2026*):** Replaces intractable formal proofs with empirical Darwinian self-rewriting over a lineage archive; jumped SWE-bench `20.0% → 50.0%` and Polyglot `14.2% → 30.7%`.
3. **AlphaEvolve (*Google DeepMind — 2025/2026*):** Pairs LLM ensembles with automated quantitative evaluators to discover faster algorithms (including breaking Strassen's 56-year-old $4 \times 4$ complex matrix multiplication bound).
4. **Execution-Grounded Test-Time Search (MCTS) & Code World Models (*2025/2026*):** Scales reasoning power with parallel test-time sandboxes, deterministic Process Rewards, and programmatic Python transition simulators.
5. **OMNI-EPIC & POET Co-Evolution (*Faldor, Zhang, Cully, Clune — ICLR 2025*):** Solves benchmark saturation by writing new executable environments and verifiers right at the agent's skill frontier.

## 3. Complete 8-Level Darwin-Bench Taxonomy

| Level | Codename | Core Requirement |
|---|---|---|
| **L1–L4** | **Anatomical & Epistemic Awakening** | Verified citations, 50-memory contradiction pruning, MDL autopsy survival, counterfactual AST blast simulator, Brier calibration, causal playbook distillation, sandbox autofix. |
| **Level 5** | **System-2 MCTS & Code World Models** | Adaptive 3-gear search (`0` branches easy, `3–4` parallel hard, `8–12` node UCT background), programmatic plan simulation, compound 2-bug autofix, Mind Explorer telemetry. |
| **Level 6** | **AlphaEvolve Pareto Discovery** | Non-dominated `(latency, memory, tokens)` frontier under `correctness == 1.0`, `>= 3.0x` algorithmic speedup, `>= 35%` lossless context compression. |
| **Level 7** | **Darwin Gödel Lineage & MDL Diet** | MAP-Elites cognitive lineage archive, SHA-256 tamper-sealed held-out SWE vault, MDL bloat judge, structural monolith reduction (`25%` auto-diet while `health_score < 60`). |
| **Level 8** | **OMNI-Gödel Self-Play ("Nemesis")** | Dual-Oracle admission gate (Reference Oracle PASS, HEAD FAIL, `< 2s`), secret-scrubbed failure-to-exam mining, permanent regression ratchet vault. |

## 4. Two Anti-Collapse Laws

1. **Dual-Oracle Anti-Goodhart Law:** Every L8 Nemesis exam must have a passing reference oracle AND fail current `HEAD` inside a `< 2.0s` leak-free sandbox.
2. **MDL Metabolic Anti-Bloat Law:** Fitness couples behavioral IQ with structural economy so `core/` compresses monoliths rather than choking on unbounded LOC growth.
