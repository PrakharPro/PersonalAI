"""Gen-4 Singularity Apex Superpower Epics feeding Athena's Hybrid Bundler & Darwin-Bench L4."""

from __future__ import annotations

from typing import Any

GEN4_SINGULARITY_EPICS: tuple[dict[str, Any], ...] = (
    {
        "epic_id": "epic_autonomous_autofix_synthesizer",
        "title": "Autonomous Failing-Test Autofix Synthesizer",
        "stages": (
            {
                "slug": "epic7-autofix-synthesizer",
                "title": "Epic 7.1: Autonomous Failing-Test Autofix Synthesizer",
                "track": "cognitive_intelligence",
                "domain": "kiri_core",
                "priority": 10,
                "parent_files": ("core/cognition/bughunt_investigator.py",),
                "done_marker_file": "core/cognition/autofix_synthesizer.py",
                "files_in_scope": [
                    "core/cognition/bughunt_investigator.py",
                    "core/cognition/autofix_synthesizer.py",
                    "tests/test_epic7_autofix_synthesizer.py",
                ],
                "problem_statement": (
                    "bughunt_investigator localizes failing files, yet Kiri cannot autonomously synthesize and "
                    "sandbox-verify a minimal patch that flips a failing test suite from FAIL to PASS."
                ),
                "user_value": (
                    "Turns root-cause localization into self-verified minimal patches backed by BeliefGraph "
                    "evidence and zero-hallucination ClaimVerifier summaries."
                ),
                "proposed_architecture": (
                    "Create core/cognition/autofix_synthesizer.py (<=320 LOC) exporting "
                    "synthesize_and_verify_fix(repo_root, traceback_text, test_cmd=None, belief_graph=None). "
                    "Reuse bughunt_investigator.investigate_failure() to rank suspects, copy the repo into a temp "
                    "sandbox, apply targeted guard/fix candidates (ZeroDivisionError/ValueError/KeyError/None checks), "
                    "run the failing test command inside the sandbox, record support/refute rows in BeliefGraph, "
                    "leave decoy files untouched, and return a ClaimVerifier-audited summary."
                ),
                "entry_point_wiring": (
                    "Import and call synthesize_and_verify_fix() from core/cognition/bughunt_investigator.py "
                    "(or core/celestia_reasoner.py) when autofix synthesis is requested."
                ),
                "acceptance_criteria": [
                    "Flips sandboxed test_ratio.py from FAIL to PASS while leaving decoy files untouched",
                    "Records BeliefGraph evidence and produces 0 falsified ClaimVerifier references",
                ],
            },
        ),
    },
    {
        "epic_id": "epic_counterfactual_blast_simulator",
        "title": "Counterfactual Blast-Radius Simulator & Mind L4 Cockpit",
        "stages": (
            {
                "slug": "epic8-counterfactual-blast-simulator",
                "title": "Epic 8.1: Counterfactual AST Blast-Radius Simulator",
                "track": "cognitive_intelligence",
                "domain": "kiri_core",
                "priority": 10,
                "parent_files": ("core/planner.py",),
                "done_marker_file": "core/cognition/counterfactual_simulator.py",
                "files_in_scope": [
                    "core/planner.py",
                    "core/cognition/counterfactual_simulator.py",
                    "tests/test_epic8_counterfactual_simulator.py",
                ],
                "problem_statement": (
                    "Kiri edits files without first simulating whether changed function signatures or removed "
                    "parameters break upstream callers across the repository."
                ),
                "user_value": (
                    "Catches breaking call-site arity/keyword mismatches before a single byte is written to disk."
                ),
                "proposed_architecture": (
                    "Create core/cognition/counterfactual_simulator.py (<=300 LOC) exporting "
                    "simulate_edit_impact(repo_root, target_file, proposed_source). Parse before/after AST "
                    "signatures, discover callers via CodeGraph + AST import/call scanning, verify positional "
                    "and keyword argument compatibility, and return {impacted_files, broken_callsites, risk_score, summary}."
                ),
                "entry_point_wiring": (
                    "Wire simulate_edit_impact() into core/planner.py pre-edit risk checks (<=35 LOC hook)."
                ),
                "acceptance_criteria": [
                    "Removing a required parameter flags all 3 real callers with 0 decoy false positives and risk_score >= 0.5",
                    "Backward-compatible default parameter change reports 0 broken callsites and risk_score < 0.35",
                ],
            },
            {
                "slug": "epic8-mind-l4-intelligence-cockpit",
                "title": "Epic 8.2: Mind Explorer L4 Calibration & Counterfactual Cockpit",
                "track": "feature",
                "domain": "celestia",
                "priority": 9,
                "parent_files": (
                    "core/cognition/counterfactual_simulator.py",
                    "core/web_server_mind_routes.py",
                    "web/src/components/celestia/modules/MindExplorerPanel.tsx",
                ),
                "done_marker_token": ("core/web_server_mind_routes.py", "epistemic-calibration"),
                "files_in_scope": [
                    "core/web_server_mind_routes.py",
                    "web/src/components/celestia/modules/MindExplorerPanel.tsx",
                    "tests/test_epic8_mind_l4_cockpit.py",
                ],
                "problem_statement": (
                    "Counterfactual blast-radius simulation and domain Brier calibration metrics are invisible "
                    "inside Celestia's MindExplorerPanel."
                ),
                "user_value": (
                    "Gives users live inspection of breaking-edit risk simulations and epistemic calibration scores."
                ),
                "proposed_architecture": (
                    "Add GET /api/mind/epistemic-calibration and POST /api/mind/counterfactual-impact in "
                    "core/web_server_mind_routes.py with safe workspace path containment, and wire compact "
                    "interactive sections inside web/src/components/celestia/modules/MindExplorerPanel.tsx."
                ),
                "entry_point_wiring": (
                    "Register /api/mind/epistemic-calibration and /api/mind/counterfactual-impact in "
                    "core/web_server_mind_routes.py and fetch them from MindExplorerPanel.tsx."
                ),
                "acceptance_criteria": [
                    "GET /api/mind/epistemic-calibration returns HTTP 200 JSON without leaking external paths",
                    "MindExplorerPanel.tsx mounts both endpoints cleanly with passing tsc and vite build",
                ],
            },
        ),
    },
    {
        "epic_id": "epic_brier_epistemic_calibrator",
        "title": "Brier-Calibrated Epistemic Confidence Router",
        "stages": (
            {
                "slug": "epic9-brier-epistemic-calibrator",
                "title": "Epic 9.1: Domain Brier-Score Epistemic Calibrator",
                "track": "cognitive_intelligence",
                "domain": "kiri_core",
                "priority": 10,
                "parent_files": ("core/cognition/compute_escalator.py",),
                "done_marker_file": "core/cognition/epistemic_calibrator.py",
                "files_in_scope": [
                    "core/cognition/compute_escalator.py",
                    "core/cognition/epistemic_calibrator.py",
                    "tests/test_epic9_epistemic_calibrator.py",
                ],
                "problem_statement": (
                    "ComputeEscalator picks reasoning gears using raw uncalibrated confidence without penalizing "
                    "systematically overconfident failure domains."
                ),
                "user_value": (
                    "Computes empirical Brier score & ECE per domain, shrinks overconfident estimates, and "
                    "automatically escalates blind-spot domains to branch_and_critic reasoning."
                ),
                "proposed_architecture": (
                    "Create core/cognition/epistemic_calibrator.py (<=280 LOC) exposing EpistemicCalibrator with "
                    "record_outcome(domain, predicted_confidence, outcome), domain_stats(domain), "
                    "calibrate(domain, raw_confidence), and summary(). Wire an optional calibrator hook into "
                    "core/cognition/compute_escalator.py select_compute_gear() / ComputeEscalator."
                ),
                "entry_point_wiring": (
                    "Call EpistemicCalibrator.calibrate() inside core/cognition/compute_escalator.py when scoring uncertainty."
                ),
                "acceptance_criteria": [
                    "Overconfident domain (0.92 pred, 20% accuracy) yields Brier > 0.50 and calibrated confidence < 0.45",
                    "ComputeEscalator escalates overconfident domain above well-calibrated domain",
                ],
            },
        ),
    },
    {
        "epic_id": "epic_causal_playbook_distiller",
        "title": "Causal Experience-to-Playbook Distiller",
        "stages": (
            {
                "slug": "epic10-causal-playbook-distiller",
                "title": "Epic 10.1: Secret-Redacted Causal Playbook Distiller",
                "track": "cognitive_intelligence",
                "domain": "kiri_core",
                "priority": 9,
                "parent_files": ("core/learning.py",),
                "done_marker_file": "core/cognition/playbook_distiller.py",
                "files_in_scope": [
                    "core/learning.py",
                    "core/cognition/playbook_distiller.py",
                    "tests/test_epic10_playbook_distiller.py",
                ],
                "problem_statement": (
                    "Repeated recovery traces stay raw logs instead of distilling into secret-scrubbed, "
                    "ROI-monitored reusable playbooks."
                ),
                "user_value": (
                    "Distills recurring failure->fix episodes into clean playbooks while ignoring 1-off noise "
                    "and evicting playbooks that cause negative replay outcomes."
                ),
                "proposed_architecture": (
                    "Create core/cognition/playbook_distiller.py (<=280 LOC) exposing PlaybookDistiller and "
                    "distill_verified_playbooks(traces, min_occurrences=2). Normalize failure signatures, redact "
                    "secrets via core.security.arena_secret_redactor.redact_text(), drop singleton noise, and "
                    "support record_replay_outcome(playbook_id, succeeded) to evict negative-ROI playbooks."
                ),
                "entry_point_wiring": (
                    "Import and call PlaybookDistiller / distill_verified_playbooks() from core/learning.py."
                ),
                "acceptance_criteria": [
                    "Clusters recurring traces into >=1 secret-free playbook while ignoring unique noise",
                    "Evicts or deactivates playbooks after repeated negative replay outcomes",
                ],
            },
        ),
    },
)
