from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.rsi.athena.codebase_map import detect_echo_only_templates_in_source

COGNITIVE_INTELLIGENCE_CATALYSTS: tuple[dict[str, Any], ...] = (
    {
        "slug": "entropy-gated-compute-escalator",
        "title": "Entropy-Gated Test-Time Compute Escalator",
        "target_module": "core/cognition/compute_escalator.py",
        "parent_organs": ("core/router_intel.py", "core/celestia_reasoner.py"),
        "domain": "kiri_core",
        "priority": 10,
        "problem_statement": "Every turn gets flat single-pass compute regardless of task uncertainty or tool-error streaks.",
        "user_value": "Shifts high-entropy turns into verify or Tree-of-Thought + critic passes with VoI flip tracking.",
        "proposed_architecture": "Create core/cognition/compute_escalator.py (<=300 LOC) scoring uncertainty from task kind, complexity, error streaks, and RoutingTelemetryEngine failure history; emit reflex/verify/branch_and_critic gear + VoI tracking; wire thin hook into core/router_intel.py and core/celestia_reasoner.py.",
        "entry_point_wiring": "Call compute_escalator.select_compute_gear(...) inside RoutingTelemetryEngine.recommend_route() in core/router_intel.py.",
        "test_file": "tests/test_noosphere_compute_escalator.py",
        "acceptance_criteria": [
            "Trivial queries select reflex while high-error/complex tasks escalate to verify or branch_and_critic",
            "VoI tracker tightens thresholds when higher gears stop flipping outcomes",
            "Behavioral pytest verifies gear shifts and VoI adaptation",
        ],
    },
    {
        "slug": "adversarial-failure-autopsy-mdl",
        "title": "Adversarial Failure-Autopsy & MDL Heuristic Pruner",
        "target_module": "core/cognition/failure_autopsy.py",
        "parent_organs": ("core/learning.py", "core/prompt_evolver.py"),
        "domain": "kiri_core",
        "priority": 10,
        "problem_statement": "Tool errors and user corrections accumulate passively without replay-verified rules or MDL pruning.",
        "user_value": "Turns repeated failures into testable avoidance invariants and prunes zero-ROI prompt bloat.",
        "proposed_architecture": "Create core/cognition/failure_autopsy.py (<=300 LOC) with FailureSignature extraction, replay-checkable rule candidates, and metabolic-rent scoring (prevented_errors / times_injected); wire thin hook into core/learning.py and core/prompt_evolver.py.",
        "entry_point_wiring": "Invoke failure_autopsy.analyze_failure_and_score_rules(...) inside ExperienceEngine in core/learning.py.",
        "test_file": "tests/test_noosphere_failure_autopsy.py",
        "acceptance_criteria": [
            "Distills concrete tool/error signatures into testable avoidance rules",
            "Prunes stale heuristics with zero error-prevention ROI after rent grace period",
            "Behavioral pytest verifies autopsy creation and MDL pruning",
        ],
    },
    {
        "slug": "rem-memory-consolidation-superseder",
        "title": "REM Memory Consolidation & Stale-Fact Superseder",
        "target_module": "core/cognition/memory_consolidation.py",
        "parent_organs": ("core/recall.py", "core/episodic.py"),
        "domain": "kiri_core",
        "priority": 9,
        "problem_statement": "Flat memory accumulates duplicate episodes and outdated file/symbol claims that degrade retrieval.",
        "user_value": "Clusters duplicates into causal (symptom -> root_cause -> fix) summaries and supersedes stale paths.",
        "proposed_architecture": "Create core/cognition/memory_consolidation.py (<=300 LOC) with duplicate clustering, causal compression, and disk-verified stale-path/contradiction superseding (never deleting raw history); wire thin hook into core/recall.py and core/episodic.py.",
        "entry_point_wiring": "Call memory_consolidation.consolidate_and_supersede(...) from core/recall.py or core/episodic.py.",
        "test_file": "tests/test_noosphere_memory_consolidation.py",
        "acceptance_criteria": [
            "Supersedes stale facts when a newer conflicting record or missing disk path exists",
            "Compresses duplicate episodes into causal tuples without losing unique signals",
            "Behavioral pytest covers 40+ distractor/contradiction recall scenario",
        ],
    },
    {
        "slug": "pre-answer-claim-falsifier",
        "title": "Pre-Answer Claim & Code-Fact Falsifier",
        "target_module": "core/cognition/claim_verifier.py",
        "parent_organs": ("core/council.py",),
        "domain": "kiri_core",
        "priority": 9,
        "problem_statement": "High-stakes answers can cite non-existent paths or renamed symbols without disk/AST verification.",
        "user_value": "Audits cited paths, AST symbols, and line refs against disk before finalizing high-stakes answers.",
        "proposed_architecture": "Create core/cognition/claim_verifier.py (<=280 LOC) parsing inline backtick paths/symbols/line refs and falsifying them against repo_root via pathlib + ast; wire thin hook into CouncilEngine in core/council.py.",
        "entry_point_wiring": "Invoke claim_verifier.verify_draft_claims(...) inside CouncilEngine adjudication in core/council.py.",
        "test_file": "tests/test_noosphere_claim_falsifier.py",
        "acceptance_criteria": [
            "Flags fabricated paths and missing AST symbols while verifying real references",
            "Handles Windows/POSIX relative paths safely without escaping repo_root",
            "Behavioral pytest proves false claims are caught and true claims pass",
        ],
    },
    {
        "slug": "upgrade-habit-tool-forge-synthesis",
        "title": "Upgrade Habit-to-Tool-Forge into Real Executable Synthesis",
        "target_module": "core/synapses/user_twin_tool_forge_synapse.py",
        "upgrade_when_echo": True,
        "parent_organs": ("core/synapses/user_twin_tool_forge_synapse.py", "core/tool_forge.py"),
        "domain": "kiri_core",
        "priority": 10,
        "problem_statement": "Current forged habit templates in user_twin_tool_forge_synapse.py return static dict echoes with zero execution.",
        "user_value": "Replaces sticky-note stubs with real executable Python habit tools verified by input-varying tests.",
        "proposed_architecture": "Replace _render_rule_habit_module and _render_sequence_habit_module in core/synapses/user_twin_tool_forge_synapse.py with executable templates: workflow tools chain real ctx.registry.execute(...) calls over allowed READ_ONLY tools; rule tools run real target file/text/AST checks with input-varying test_code.",
        "entry_point_wiring": "Update _render_rule_habit_module and _render_sequence_habit_module in core/synapses/user_twin_tool_forge_synapse.py to pass Gate 5.",
        "test_file": "tests/test_iq_autonomous_tool_and_miniapp_genesis.py",
        "acceptance_criteria": [
            "Zero echo-only templates remain in core/synapses/user_twin_tool_forge_synapse.py",
            "Generated habit tools produce distinct real outputs for distinct inputs or call ctx tools",
            "Gate 5 anti-stub check passes with 0 violations and pytest passes",
        ],
    },
)

NEW_INSTRUMENT_AND_SENSE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "slug": "ast-code-property-call-graph",
        "title": "AST Code-Property Call Graph & Git Co-Change Index",
        "target_module": "core/tools/code_graph.py",
        "parent_organs": ("core/tools/code_intel_tools.py",),
        "domain": "kiri_core",
        "priority": 10,
        "problem_statement": "Kiri lacks a persistent call graph, blast-radius map, and git co-change hotspot index.",
        "user_value": "Instant O(1) who_calls, blast_radius, co-change pairs, and hotspot queries before editing code.",
        "proposed_architecture": "Create core/tools/code_graph.py (<=340 LOC) storing AST imports/defs/calls + git co-change edges in SQLite with incremental mtime refresh; register READ_ONLY tool in core/tools/code_intel_tools.py.",
        "entry_point_wiring": "Register code_graph tool inside register_code_intel_tools() in core/tools/code_intel_tools.py.",
        "test_file": "tests/test_instrument_code_graph.py",
        "acceptance_criteria": [
            "Traces multi-hop caller/callee edges across Python files accurately",
            "Computes blast_radius and co-change hotspots on synthetic git repo",
            "Registered as READ_ONLY tool and passes pytest",
        ],
    },
    {
        "slug": "epistemic-belief-hypothesis-ledger",
        "title": "Epistemic Belief & Competing-Hypothesis Ledger",
        "target_module": "core/belief_graph.py",
        "parent_organs": ("core/celestia_reasoner.py",),
        "domain": "kiri_core",
        "priority": 9,
        "problem_statement": "Kiri collapses onto her first plausible guess instead of tracking competing hypotheses and refutations.",
        "user_value": "Persistent scientific notebook tracking confidence, supporting/refuting evidence, and falsification.",
        "proposed_architecture": "Create core/belief_graph.py (<=320 LOC) with SQLite/JSON Hypothesis records and evidence-update/ranking logic; wire thin hook into CelestiaReasoner in core/celestia_reasoner.py.",
        "entry_point_wiring": "Invoke BeliefGraph tracking inside CelestiaReasoner.reason() in core/celestia_reasoner.py.",
        "test_file": "tests/test_instrument_belief_graph.py",
        "acceptance_criteria": [
            "Refuting evidence lowers confidence and marks disproven hypotheses",
            "Ranks competing hypotheses by net evidence balance with persistence",
            "Focused behavioral pytest passes",
        ],
    },
    {
        "slug": "sandboxed-empirical-lab-bench",
        "title": "Sandboxed Empirical Lab Bench Experiment Runner",
        "target_module": "core/tools/lab_bench.py",
        "parent_organs": ("core/tools/python_interpreter.py",),
        "domain": "kiri_core",
        "priority": 9,
        "problem_statement": "Kiri lacks a dedicated empirical micro-experiment runner for regex fuzzing and data profiling.",
        "user_value": "Runs bounded (<5s) stat, regex, JSON/CSV, and property-check experiments on real workspace data.",
        "proposed_architecture": "Create core/tools/lab_bench.py (<=300 LOC) supporting structured experiments (regex rates, percentiles, schema profiling, fuzzing) with containment and secret redaction; wire thin hook into core/tools/python_interpreter.py.",
        "entry_point_wiring": "Expose lab_bench runner via thin hook in core/tools/python_interpreter.py.",
        "test_file": "tests/test_instrument_lab_bench.py",
        "acceptance_criteria": [
            "Measures regex/data/stat distributions deterministically within timeout bounds",
            "Blocks path traversal and redacts secret patterns in output",
            "Behavioral pytest passes",
        ],
    },
    {
        "slug": "venv-package-signature-introspector",
        "title": "Local Venv Package Signature & Docstring Introspector",
        "target_module": "core/tools/venv_introspector.py",
        "parent_organs": ("core/tools/code_intel_tools.py",),
        "domain": "kiri_core",
        "priority": 8,
        "problem_statement": "Kiri guesses installed third-party signatures from stale training data instead of reading .venv.",
        "user_value": "Reads exact function/class signatures and docstrings from .venv via AST without executing imports.",
        "proposed_architecture": "Create core/tools/venv_introspector.py (<=280 LOC) reading dist-info METADATA and AST signatures/docstrings strictly read-only; register READ_ONLY tool in core/tools/code_intel_tools.py.",
        "entry_point_wiring": "Register venv_introspect inside register_code_intel_tools() in core/tools/code_intel_tools.py.",
        "test_file": "tests/test_instrument_venv_introspector.py",
        "acceptance_criteria": [
            "Extracts installed signatures and docstrings via AST (zero exec/import)",
            "Handles missing packages and Windows site-packages paths cleanly",
            "Behavioral pytest passes",
        ],
    },
    {
        "slug": "semantic-clipboard-redacted-sense",
        "title": "Secret-Redacted Semantic Clipboard Sense",
        "target_module": "plugins/senses/semantic_clipboard.py",
        "parent_organs": ("core/foresight.py",),
        "domain": "kiri_core",
        "priority": 9,
        "problem_statement": "Kiri cannot recognize copied tracebacks, SQL errors, JSON blobs, or doc URLs proactively.",
        "user_value": "Classifies copied technical snippets with mandatory secret redaction to anticipate errors early.",
        "proposed_architecture": "Create plugins/senses/semantic_clipboard.py (<=280 LOC) stripping API keys, Bearer/JWT tokens, .env secrets, passwords, and skipping password-manager windows before classifying snippets and feeding safe signals into core/foresight.py.",
        "entry_point_wiring": "Invoke semantic_clipboard classification hook inside ForesightEngine.predict() in core/foresight.py.",
        "test_file": "tests/test_sense_semantic_clipboard.py",
        "acceptance_criteria": [
            "Strips API keys, Bearer/JWT tokens, and .env secrets before emitting signals",
            "Ignores password managers and private browsing window titles",
            "Classifies stack traces, SQL errors, JSON, and URLs in pytest",
        ],
    },
    {
        "slug": "git-edit-thrash-velocity-sense",
        "title": "Git Edit-Thrash & Test-Failure Velocity Sense",
        "target_module": "plugins/senses/git_velocity_sense.py",
        "parent_organs": ("plugins/rules/debug_spiral.py",),
        "domain": "kiri_core",
        "priority": 8,
        "problem_statement": "debug_spiral.py cannot detect rapid git churn, revert loops, or repeated failing hot-file edits.",
        "user_value": "Flags real coding thrashing so Kiri offers root-cause investigation earlier.",
        "proposed_architecture": "Create plugins/senses/git_velocity_sense.py (<=280 LOC) computing read-only edit churn, file revisit streaks, and revert indicators from git status/numstat + failure events; wire into plugins/rules/debug_spiral.py.",
        "entry_point_wiring": "Call git_velocity_sense.assess_workspace_velocity(...) inside plugins/rules/debug_spiral.py.",
        "test_file": "tests/test_sense_git_velocity.py",
        "acceptance_criteria": [
            "Scores hot-file thrash and failure streaks cleanly with zero mutations",
            "Never reads or leaks .env* secret file contents",
            "Behavioral pytest passes",
        ],
    },
    {
        "slug": "dev-log-traceback-tailer-sense",
        "title": "Secret-Redacted Dev-Log Traceback Tailer Sense",
        "target_module": "plugins/senses/dev_log_tailer.py",
        "parent_organs": ("core/steward.py",),
        "domain": "kiri_core",
        "priority": 8,
        "problem_statement": "Steward watches processes and ports but cannot tail dev/build logs for unhandled tracebacks.",
        "user_value": "Incrementally tails logs, redacts secrets, deduplicates exceptions, and alerts Steward.",
        "proposed_architecture": "Create plugins/senses/dev_log_tailer.py (<=280 LOC) with offset-tracked tailing, secret redaction, Python/JS/TS traceback parsing, and dedup fingerprints; wire thin hook into core/steward.py.",
        "entry_point_wiring": "Invoke dev_log_tailer from StewardEngine diagnostic sweep in core/steward.py.",
        "test_file": "tests/test_sense_dev_log_tailer.py",
        "acceptance_criteria": [
            "Extracts Python/Node tracebacks incrementally without re-reading unchanged bytes",
            "Redacts secrets before emitting any structured crash summary",
            "Behavioral pytest passes",
        ],
    },
    {
        "slug": "win32-uia-semantic-tree-sense",
        "title": "Windows UIA Semantic Dialog & Error-Toast Sense",
        "target_module": "plugins/senses/win32_uia_tree.py",
        "parent_organs": ("core/vision_som.py",),
        "domain": "kiri_core",
        "priority": 8,
        "problem_statement": "Desktop perception relies on pixels/OCR even when Windows exposes structured dialog/toast text via UIA.",
        "user_value": "Extracts lightweight redacted button/dialog/toast text to enrich vision_som anchors cheaply.",
        "proposed_architecture": "Create plugins/senses/win32_uia_tree.py (<=300 LOC) wrapping optional Windows UIA/ctypes inspection with graceful fallback, depth caps, password-field skip, and secret redaction; wire thin hook into core/vision_som.py.",
        "entry_point_wiring": "Enrich anchors in core/vision_som.py via win32_uia_tree.snapshot_semantic_controls(...).",
        "test_file": "tests/test_sense_win32_uia_tree.py",
        "acceptance_criteria": [
            "Skips password/credential controls and redacts sensitive tokens",
            "Merges semantic dialog labels into anchor records with graceful fallback",
            "Behavioral pytest passes with mocked UIA trees",
        ],
    },
)


def _format_blueprint_entry(spec: Mapping[str, Any], *, track: str, root: Path) -> dict[str, Any]:
    target = str(spec["target_module"]).replace("\\", "/").strip()
    parents = [str(p).replace("\\", "/").strip() for p in (spec.get("parent_organs") or ()) if (root / p).is_file()]
    files = list(dict.fromkeys([*parents, target, str(spec["test_file"]).replace("\\", "/").strip()]))
    return {
        "slug": str(spec["slug"]),
        "track": track,
        "domain": str(spec.get("domain") or "kiri_core"),
        "priority": int(spec.get("priority") or 9),
        "title": str(spec["title"]),
        "problem_statement": str(spec["problem_statement"]),
        "user_value": str(spec["user_value"]),
        "proposed_architecture": str(spec["proposed_architecture"]),
        "entry_point_wiring": str(spec["entry_point_wiring"]),
        "files_in_scope": files,
        "acceptance_criteria": list(spec.get("acceptance_criteria") or ()),
        "touches_overlay": False,
    }


def _is_claimed(spec: Mapping[str, Any], claimed_low: str) -> bool:
    if not claimed_low:
        return False
    slug = str(spec.get("slug") or "").lower()
    title = str(spec.get("title") or "").lower()
    stem = Path(str(spec.get("target_module") or "")).stem.lower()
    if (slug and slug in claimed_low) or (title and title in claimed_low):
        return True
    return len(stem) >= 6 and stem in claimed_low and not spec.get("upgrade_when_echo")


def scan_noosphere_frontiers(repo_root: Path, *, claimed_text: str = "", cursor: int = 0) -> dict[str, Any]:
    """Deterministically surface unclaimed cognitive-intelligence & new-instrument/sense blueprints."""
    root = Path(repo_root).resolve()
    claimed_low = str(claimed_text or "").lower()
    installed_cog: list[str] = []
    installed_inst: list[str] = []
    cog_out: list[dict[str, Any]] = []
    inst_out: list[dict[str, Any]] = []

    cog_specs = list(COGNITIVE_INTELLIGENCE_CATALYSTS)
    inst_specs = list(NEW_INSTRUMENT_AND_SENSE_CATALOG)
    if cog_specs:
        rc = max(0, int(cursor)) % len(cog_specs)
        cog_specs = cog_specs[rc:] + cog_specs[:rc]
    if inst_specs:
        ri = max(0, int(cursor)) % len(inst_specs)
        inst_specs = inst_specs[ri:] + inst_specs[:ri]

    for spec in cog_specs:
        target = root / str(spec["target_module"])
        parents = [p for p in (spec.get("parent_organs") or ()) if (root / p).is_file()]
        if spec.get("upgrade_when_echo"):
            if not target.is_file():
                continue
            try:
                src = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not detect_echo_only_templates_in_source(src):
                continue
        elif target.is_file():
            installed_cog.append(str(spec["target_module"]))
            continue
        if not parents or _is_claimed(spec, claimed_low):
            continue
        cog_out.append(_format_blueprint_entry(spec, track="cognitive_intelligence", root=root))

    for spec in inst_specs:
        target = root / str(spec["target_module"])
        if target.is_file():
            installed_inst.append(str(spec["target_module"]))
            continue
        parents = [p for p in (spec.get("parent_organs") or ()) if (root / p).is_file()]
        if not parents or _is_claimed(spec, claimed_low):
            continue
        inst_out.append(_format_blueprint_entry(spec, track="new_instruments", root=root))

    return {
        "cognitive_catalysts": cog_out,
        "instrument_blueprints": inst_out,
        "installed_cognition_modules": sorted(installed_cog),
        "installed_instruments": sorted(installed_inst),
    }
