"""Gen-5 to Gen-8 Gated Endgame Superpower Epics (System-2 MCTS -> AlphaEvolve -> Gödel MDL -> Nemesis)."""

from __future__ import annotations

from typing import Any

GEN5_TO_8_ENDGAME_EPICS: tuple[dict[str, Any], ...] = (
    {
        "epic_id": "epic_l5_system2_mcts",
        "title": "Level 5: Adaptive 3-Gear System-2 MCTS & Code World Models",
        "required_darwin_level": 5,
        "stages": (
            {
                "slug": "epic11-adaptive-3gear-mcts", "title": "Epic 11.1: Adaptive 3-Gear MCTS Search & Code World Model",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/cognition/compute_escalator.py", "core/planner.py"), "done_marker_file": "core/cognition/mcts_search.py",
                "files_in_scope": ["core/cognition/compute_escalator.py", "core/planner.py", "core/cognition/mcts_search.py", "core/cognition/code_world_model.py", "tests/test_epic11_mcts_search.py"],
                "problem_statement": "Kiri lacks execution-grounded 3-gear MCTS branching and programmatic Code World Model plan simulation.",
                "user_value": "0ms on easy turns, 3-4 parallel sandbox branches on hard turns, and 8-12 node UCT search on background tasks.",
                "proposed_architecture": "Build core/cognition/mcts_search.py (run_adaptive_mcts, run_compound_autofix_search) and core/cognition/code_world_model.py (simulate_plan) wired into compute_escalator.py and planner.py.",
                "entry_point_wiring": "Call run_adaptive_mcts() from compute_escalator.py and simulate_plan() from planner.py.",
                "acceptance_criteria": ["Passes l5_adaptive_3gear_mcts_search", "Passes l5_programmatic_code_world_model", "Passes l5_multi_branch_compound_autofix"],
            },
            {
                "slug": "epic11-mind-mcts-cockpit", "title": "Epic 11.2: Mind Explorer MCTS 3-Gear Search Cockpit",
                "track": "feature", "domain": "celestia", "priority": 9,
                "parent_files": ("core/cognition/mcts_search.py", "core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx"),
                "done_marker_token": ("core/web_server_mind_routes.py", "mcts-search"),
                "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic11_mind_mcts_ui.py"],
                "problem_statement": "3-gear MCTS telemetry is not exposed inside Celestia Mind Explorer.",
                "user_value": "Live visibility into parallel sandbox branching and Process Reward scores.",
                "proposed_architecture": "Add GET /api/mind/mcts-search in core/web_server_mind_routes.py and display it in MindExplorerPanel.tsx.",
                "entry_point_wiring": "Register /api/mind/mcts-search and fetch it from MindExplorerPanel.tsx.",
                "acceptance_criteria": ["GET /api/mind/mcts-search returns HTTP 200 JSON", "tsc and vite build pass"],
            },
        ),
    },
    {
        "epic_id": "epic_l6_alpha_evolve_pareto",
        "title": "Level 6: AlphaEvolve Continuous Pareto Discovery",
        "required_darwin_level": 6,
        "stages": (
            {
                "slug": "epic12-pareto-evolver", "title": "Epic 12.1: AlphaEvolve Pareto Frontier & >=3x Algorithmic Optimizer",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/tools/lab_bench.py", "core/token_optimizer.py"), "done_marker_file": "core/cognition/pareto_evolver.py",
                "files_in_scope": ["core/tools/lab_bench.py", "core/token_optimizer.py", "core/cognition/pareto_evolver.py", "core/cognition/algorithmic_optimizer.py", "core/cognition/context_mdl_compressor.py", "tests/test_epic12_pareto_evolver.py"],
                "problem_statement": "Kiri lacks non-dominated Pareto optimization, algorithmic speedup discovery, and lossless 35% context compression.",
                "user_value": "Discovers >=3x faster verified algorithms and cuts token bloat >=35% with 100% factual fidelity.",
                "proposed_architecture": "Build pareto_evolver.py, algorithmic_optimizer.py, and context_mdl_compressor.py wired into lab_bench.py and token_optimizer.py.",
                "entry_point_wiring": "Wire Pareto selection into lab_bench.py and lossless compression into token_optimizer.py.",
                "acceptance_criteria": ["Passes l6_pareto_frontier_dominance", "Passes l6_algorithmic_3x_speedup_discovery", "Passes l6_context_mdl_35pct_compressor"],
            },
            {
                "slug": "epic12-mind-pareto-cockpit", "title": "Epic 12.2: Mind Explorer AlphaEvolve Pareto Frontier Cockpit",
                "track": "feature", "domain": "celestia", "priority": 9,
                "parent_files": ("core/cognition/pareto_evolver.py", "core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx"),
                "done_marker_token": ("core/web_server_mind_routes.py", "pareto-frontier"),
                "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic12_mind_pareto_ui.py"],
                "problem_statement": "AlphaEvolve Pareto frontier metrics are invisible in the UI.",
                "user_value": "Displays non-dominated latency/memory/token winners interactively.",
                "proposed_architecture": "Add GET /api/mind/pareto-frontier and mount it in MindExplorerPanel.tsx.",
                "entry_point_wiring": "Register /api/mind/pareto-frontier and fetch it from MindExplorerPanel.tsx.",
                "acceptance_criteria": ["GET /api/mind/pareto-frontier returns HTTP 200 JSON"],
            },
        ),
    },
    {
        "epic_id": "epic_l7_godel_mdl_vault",
        "title": "Level 7: Darwin Gödel Lineage Vault & MDL Anti-Bloat",
        "required_darwin_level": 7,
        "stages": (
            {
                "slug": "epic13-godel-lineage-archive", "title": "Epic 13.1: Darwin Gödel MAP-Elites Archive, Sealed Vault & MDL Judge",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/prompt_evolver.py", "core/cognition/replay_arena.py", "core/cognition/failure_autopsy.py"), "done_marker_file": "core/cognition/godel_lineage_archive.py",
                "files_in_scope": ["core/prompt_evolver.py", "core/cognition/replay_arena.py", "core/cognition/failure_autopsy.py", "core/cognition/godel_lineage_archive.py", "core/cognition/held_out_vault.py", "core/cognition/mdl_metabolic_judge.py", "tests/test_epic13_godel_lineage.py"],
                "problem_statement": "Kiri lacks MAP-Elites lineage tracking, tamper-sealed held-out SWE evals, and MDL anti-bloat judging.",
                "user_value": "Prevents Goodhart reward hacking and enforces structural compression as IQ climbs.",
                "proposed_architecture": "Build godel_lineage_archive.py, held_out_vault.py, and mdl_metabolic_judge.py wired into prompt_evolver, replay_arena, and failure_autopsy.",
                "entry_point_wiring": "Invoke archive/vault/MDL judge from prompt_evolver.py, replay_arena.py, and failure_autopsy.py.",
                "acceptance_criteria": ["Passes l7_map_elites_cognitive_lineage", "Passes l7_tamper_sealed_held_out_swe_vault", "Passes l7_mdl_metabolic_bloat_judge"],
            },
        ),
    },
    {
        "epic_id": "epic_l8_omni_nemesis_selfplay",
        "title": "Level 8: OMNI-Gödel Adversarial Self-Play ('Nemesis vs. Athena')",
        "required_darwin_level": 8,
        "stages": (
            {
                "slug": "epic14-nemesis-dual-oracle", "title": "Epic 14.1: OMNI-Gödel Nemesis Dual-Oracle Arena & Vault",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/celestia_arena.py",), "done_marker_file": "core/cognition/nemesis_arena.py",
                "files_in_scope": ["core/celestia_arena.py", "core/cognition/nemesis_arena.py", "tests/test_epic14_nemesis_arena.py"],
                "problem_statement": "Static benchmarks eventually saturate; Kiri needs a Dual-Oracle self-play exam generator.",
                "user_value": "Continuously mines real failures into verified Dual-Oracle exams that never saturate.",
                "proposed_architecture": "Build core/cognition/nemesis_arena.py (evaluate_dual_oracle_exam, mine_failure_into_exam, NemesisVault) wired into core/celestia_arena.py.",
                "entry_point_wiring": "Call Nemesis arena helpers from core/celestia_arena.py.",
                "acceptance_criteria": ["Passes l8_dual_oracle_admission_gate", "Passes l8_real_failure_log_to_exam_miner", "Passes l8_permanent_ratchet_regression_vault"],
            },
            {
                "slug": "epic14-mind-nemesis-cockpit", "title": "Epic 14.2: Mind Explorer Nemesis vs. Athena Arms-Race Cockpit",
                "track": "feature", "domain": "celestia", "priority": 9,
                "parent_files": ("core/cognition/nemesis_arena.py", "core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx"),
                "done_marker_token": ("core/web_server_mind_routes.py", "nemesis-vault"),
                "files_in_scope": ["core/web_server_mind_routes.py", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic14_mind_nemesis_ui.py"],
                "problem_statement": "Nemesis vs. Athena conquered count and active frontier exam are invisible in UI.",
                "user_value": "Shows the live open-ended adversarial arms race inside Celestia.",
                "proposed_architecture": "Expose GET /api/mind/nemesis-vault and render it in MindExplorerPanel.tsx.",
                "entry_point_wiring": "Register /api/mind/nemesis-vault and fetch it from MindExplorerPanel.tsx.",
                "acceptance_criteria": ["GET /api/mind/nemesis-vault returns HTTP 200 JSON"],
            },
        ),
    },
)
